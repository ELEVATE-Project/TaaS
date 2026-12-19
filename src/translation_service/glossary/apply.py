"""
How glossary entries act on a translation output (plan section 6.4). OWNER: glossary module.

The route builds one GlossaryInput per item that translated fine and calls `applier.apply(...)` once; the answer says, per item, the final
text, the status and what was done. With mode 'off' nothing is read and nothing changes.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from translation_service.config import Settings
from translation_service.db.models import GLOSSARY_APPLIED_STATUSES, GlossaryEntry
from translation_service.glossary.matching import GlossaryRule, apply_rules, build_rule, order_rules
from translation_service.schemas import GlossaryAction


@dataclass(frozen=True)
class GlossaryInput:
    id: str
    source_text: str
    output_text: str


@dataclass(frozen=True)
class GlossaryResult:
    id: str
    text: str
    status: Literal["ok", "needs_review"] = "ok"
    corrected: bool = False
    actions: list[GlossaryAction] = field(default_factory=list)


@dataclass(frozen=True)
class GlossaryOutcome:
    results: dict[str, GlossaryResult]
    version: str | None = None


class GlossaryApplier(Protocol):
    async def apply(self, *, tenant_id: str, mode: str, source_language: str,
                    items: Sequence[GlossaryInput]) -> GlossaryOutcome: ...


class NoopGlossaryApplier:
    """Scaffold: returns every output unchanged."""

    async def apply(self, *, tenant_id: str, mode: str, source_language: str,
                    items: Sequence[GlossaryInput]) -> GlossaryOutcome:
        return GlossaryOutcome(results={i.id: GlossaryResult(id=i.id, text=i.output_text) for i in items})


# Matching is CPU bound (about 1.7 s for 2000 entries x 200 items of 2500 characters), and on the event loop it would stop every other
# request. Above this many (items x entries) comparisons it runs in a thread; below it, a thread hop costs more than the work.
INLINE_WORK_LIMIT = 1000


@dataclass(frozen=True)
class _TenantRules:
    loaded_at: float
    rules_by_language: dict[str, list[GlossaryRule]]       # each list ordered longest native term first
    version_by_language: dict[str, str]


class DbGlossaryApplier:
    """
    The glossary applier backed by the database. The matching itself is in `matching` (pure); this class only loads the entries and keeps
    them for `GLOSSARY_CACHE_SECONDS` per tenant.

    `invalidate(tenant_id)` drops a tenant's cache; the glossary service calls it after every change made in this process. Other processes
    notice a change when their cache time ends. A load that was running during an invalidation is used for its own call but not kept,
    so a change is never hidden by an older read that finished later.
    """

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings, clock: Callable[[], float] = time.monotonic,
                 inline_work_limit: int = INLINE_WORK_LIMIT):
        self._sessionmaker = sessionmaker
        self._inline_work_limit = inline_work_limit
        self._ttl = settings.GLOSSARY_CACHE_SECONDS
        self._clock = clock
        self._cache: dict[str, _TenantRules] = {}
        self._generation: dict[str, int] = {}

    def invalidate(self, tenant_id: str) -> None:
        self._cache.pop(tenant_id, None)
        self._generation[tenant_id] = self._generation.get(tenant_id, 0) + 1

    async def apply(self, *, tenant_id: str, mode: str, source_language: str,
                    items: Sequence[GlossaryInput]) -> GlossaryOutcome:
        if mode == "off":
            return _unchanged(items)
        if mode not in ("flag", "replace"):
            raise ValueError(f"unknown glossary mode {mode!r}")
        if len(items) == 0:
            return GlossaryOutcome(results={})
        tenant_rules = await self._rules_of(tenant_id)
        rules = tenant_rules.rules_by_language.get(source_language)
        if rules is None:
            return _unchanged(items)
        if len(items) * len(rules) > self._inline_work_limit:
            results = await asyncio.to_thread(_apply_to_items, rules, items, mode)
        else:
            results = _apply_to_items(rules, items, mode)
        return GlossaryOutcome(results=results, version=tenant_rules.version_by_language[source_language])

    async def _rules_of(self, tenant_id: str) -> _TenantRules:
        cached = self._cache.get(tenant_id)
        if cached is not None and self._ttl > 0 and self._clock() - cached.loaded_at < self._ttl:
            return cached
        generation = self._generation.get(tenant_id, 0)
        loaded = await self._load(tenant_id)
        if self._ttl > 0 and self._generation.get(tenant_id, 0) == generation:
            self._cache[tenant_id] = loaded
        return loaded

    async def _load(self, tenant_id: str) -> _TenantRules:
        async with self._sessionmaker() as session:
            entries = (await session.execute(
                select(GlossaryEntry).where(GlossaryEntry.tenant_id == tenant_id, GlossaryEntry.status.in_(GLOSSARY_APPLIED_STATUSES))
            )).scalars().all()
        by_language: dict[str, list[GlossaryEntry]] = defaultdict(list)
        for entry in entries:
            by_language[entry.language].append(entry)
        return _TenantRules(
            loaded_at=self._clock(),
            rules_by_language={
                language: order_rules(build_rule(str(e.id), e.english_term, e.native_term, e.also_ok, e.wrong_english) for e in group)
                for language, group in by_language.items()},
            version_by_language={language: _version_of(group) for language, group in by_language.items()},
        )


def _apply_to_items(rules: Sequence[GlossaryRule], items: Sequence[GlossaryInput], mode: str) -> dict[str, GlossaryResult]:
    """Pure CPU work (regular expressions over every item and entry), so it can run in a thread."""
    results = {}
    for item in items:
        outcome = apply_rules(rules, source_text=item.source_text, output_text=item.output_text, mode=mode)
        results[item.id] = GlossaryResult(id=item.id, text=outcome.text, status=outcome.status, corrected=outcome.corrected,
                                          actions=outcome.actions)
    return results


def _version_of(entries: Sequence[GlossaryEntry]) -> str:
    """
    '<latest updated_at, ISO 8601 UTC>-<8 hex of a hash of the id:updated_at pairs>'. The latest update alone would not change when an
    entry leaves the set (rejected, deleted), so the hash makes the version unique per set of entries in use.
    """
    stamps = sorted(f"{entry.id}:{_iso_utc(entry.updated_at)}" for entry in entries)
    digest = hashlib.sha256("\n".join(stamps).encode("utf-8")).hexdigest()[:8]
    return f"{_iso_utc(max(entry.updated_at for entry in entries))}-{digest}"


def _iso_utc(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).isoformat()


def _unchanged(items: Sequence[GlossaryInput]) -> GlossaryOutcome:
    return GlossaryOutcome(results={i.id: GlossaryResult(id=i.id, text=i.output_text) for i in items})
