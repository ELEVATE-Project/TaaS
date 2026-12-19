"""
The glossary entries: create, read, change, delete, status changes, export and confirm. Every method is scoped to one tenant: an entry of
another tenant is "not found", never "forbidden", so its existence is not revealed.

The service commits its own changes and then calls `on_change(tenant_id)`, which is how the applier in the same process drops its cache
(other processes catch up when the cache time ends).
"""
from __future__ import annotations

import datetime as dt
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import any_, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from translation_service.db.models import GLOSSARY_STATUSES, GlossaryEntry
from translation_service.glossary.export import export_id_for, pivot_rows
from translation_service.glossary.languages import ENTRY_LANGUAGES
from translation_service.glossary.rules import (
    InvalidEntry,
    check_lists_do_not_overlap,
    clean_english_term,
    clean_language,
    clean_native_term,
    clean_query,
    clean_word_list,
    has_unstorable_character,
)

# Term fields can change only while a person has not reviewed the entry (or after it was rejected): an edit after review would
# silently invalidate the review.
TERM_EDITABLE_STATUSES = ("draft", "rejected")
DELETABLE_STATUSES = ("draft", "rejected")
# `sent` is not a target of any change here: only the export confirmation moves an entry there. `accepted` is final.
ALLOWED_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "draft": frozenset({"ready", "rejected"}),
    "ready": frozenset({"draft", "rejected"}),
    "sent": frozenset({"accepted", "rejected"}),
    "rejected": frozenset({"draft"}),
    "accepted": frozenset(),
}
TERM_FIELDS = ("english_term", "language", "native_term", "also_ok", "wrong_english")
CHANGEABLE_FIELDS = (*TERM_FIELDS, "note", "status")
# What `status=` of the export means. `all` leaves out rejected entries: nobody sends a rejected term to Bhashini.
EXPORT_STATUSES: Mapping[str, tuple[str, ...]] = {
    "draft": ("draft",), "ready": ("ready",), "sent": ("sent",), "accepted": ("accepted",),
    "all": ("draft", "ready", "sent", "accepted"),
}
CREATE_STATUSES = ("draft", "ready")          # `ready` is for the seed script; the API always creates drafts
MAX_NOTE_CHARS = 1000


class GlossaryError(Exception):
    """Base of the errors the API turns into HTTP answers. Messages never hold term values."""


class EntryNotFound(GlossaryError):
    pass


class EntryConflict(GlossaryError):
    pass


class DuplicateEntry(EntryConflict):
    def __init__(self, existing_id: uuid.UUID):
        super().__init__(f"An entry with the same english_term, language and native_term already exists (id {existing_id}).")
        self.existing_id = existing_id


class ExportNotFound(GlossaryError):
    pass


class ExportTooLarge(GlossaryError):
    pass


@dataclass(frozen=True)
class ExportResult:
    export_id: uuid.UUID
    rows: list[list[str]]


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_note(value: str | None) -> str | None:
    if value is None:
        return None
    note = value.strip()
    if len(note) == 0:
        return None
    if len(note) > MAX_NOTE_CHARS:
        raise InvalidEntry(f"note must be at most {MAX_NOTE_CHARS} characters")
    if any(unicodedata.category(char) == "Cc" and char not in "\n\t" for char in note):
        raise InvalidEntry("note must not contain control characters")
    if has_unstorable_character(note):
        raise InvalidEntry("note must not contain surrogate or noncharacter code points")
    return note


class GlossaryService:
    def __init__(self, session: AsyncSession, tenant_id: str, *, max_term_chars: int, export_max_rows: int,
                 on_change: Callable[[str], None] | None = None):
        self._session = session
        self._tenant_id = tenant_id
        self._max_term_chars = max_term_chars
        self._export_max_rows = export_max_rows
        self._on_change = on_change

    # ------------------------------------------------------------------ helpers
    def _scoped(self, entry_id: uuid.UUID):
        return select(GlossaryEntry).where(GlossaryEntry.tenant_id == self._tenant_id, GlossaryEntry.id == entry_id)

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change(self._tenant_id)

    async def _existing_duplicate(self, entry_id: uuid.UUID, language: str, english_term: str, native_term: str) -> uuid.UUID | None:
        found = await self._session.execute(
            select(GlossaryEntry.id).where(
                GlossaryEntry.tenant_id == self._tenant_id,
                GlossaryEntry.language == language,
                func.lower(GlossaryEntry.english_term) == func.lower(english_term),
                GlossaryEntry.native_term == native_term,
                GlossaryEntry.id != entry_id,
            ))
        return found.scalar_one_or_none()

    async def _flush_unique(self, entry: GlossaryEntry) -> None:
        """Write the entry; a violation of the unique index becomes a DuplicateEntry that names the other entry."""
        # read before the write: after a rollback the entry is expired, and an async session cannot reload it on access
        key = (entry.id, entry.language, entry.english_term, entry.native_term)
        try:
            self._session.add(entry)
            await self._session.flush()
        except IntegrityError:
            await self._session.rollback()
            existing = await self._existing_duplicate(*key)
            if existing is None:
                raise
            raise DuplicateEntry(existing) from None

    # ------------------------------------------------------------------ create, read
    async def create(self, *, english_term: str, language: str, native_term: str, also_ok: Sequence[str] = (),
                     wrong_english: Sequence[str] = (), note: str | None = None, status: str = "draft") -> GlossaryEntry:
        if status not in CREATE_STATUSES:
            raise ValueError(f"an entry can be created as {' or '.join(CREATE_STATUSES)}, not {status!r}")
        english = clean_english_term(english_term, self._max_term_chars)
        code = clean_language(language)
        native = clean_native_term(native_term, self._max_term_chars)
        ok = clean_word_list(also_ok, "also_ok", self._max_term_chars, english)
        wrong = clean_word_list(wrong_english, "wrong_english", self._max_term_chars, english)
        check_lists_do_not_overlap(ok, wrong)
        now = _now()
        entry = GlossaryEntry(
            id=uuid.uuid4(), tenant_id=self._tenant_id, english_term=english, language=code, native_term=native,
            also_ok=ok, wrong_english=wrong, note=_clean_note(note), status=status, created_at=now, updated_at=now)
        await self._flush_unique(entry)
        await self._session.commit()
        self._changed()
        return entry

    async def get(self, entry_id: uuid.UUID) -> GlossaryEntry:
        entry = (await self._session.execute(self._scoped(entry_id))).scalar_one_or_none()
        if entry is None:
            raise EntryNotFound("Glossary entry not found.")
        return entry

    async def list(self, *, status: str | None = None, language: str | None = None, q: str | None = None,
                   limit: int = 50, offset: int = 0) -> tuple[list[GlossaryEntry], int]:
        """A page of entries and the total that match. The order (English term, language, native term, id) never changes between calls."""
        conditions = [GlossaryEntry.tenant_id == self._tenant_id]
        if status is not None:
            if status not in GLOSSARY_STATUSES:
                raise InvalidEntry("status is not a glossary status")
            conditions.append(GlossaryEntry.status == status)
        if language is not None:
            conditions.append(GlossaryEntry.language == clean_language(language))
        query = clean_query(q) if q is not None else None
        if query is not None:
            pattern = "%" + _escape_like(unicodedata.normalize("NFC", query)) + "%"
            conditions.append(or_(GlossaryEntry.english_term.ilike(pattern, escape="\\"),
                                  GlossaryEntry.native_term.ilike(pattern, escape="\\")))
        total = (await self._session.execute(select(func.count()).select_from(GlossaryEntry).where(*conditions))).scalar_one()
        page = await self._session.execute(
            select(GlossaryEntry).where(*conditions)
            .order_by(func.lower(GlossaryEntry.english_term), GlossaryEntry.language, GlossaryEntry.native_term, GlossaryEntry.id)
            .limit(limit).offset(offset))
        return list(page.scalars().all()), total

    # ------------------------------------------------------------------ change
    async def update(self, entry_id: uuid.UUID, changes: Mapping[str, Any]) -> GlossaryEntry:
        """
        Apply the fields given in `changes` (only the keys present are touched; `note` may be None to clear it).

        The row is locked while it is checked so two simultaneous changes cannot both pass the status rules.
        """
        unknown = [key for key in changes if key not in CHANGEABLE_FIELDS]
        if len(unknown) > 0:
            raise InvalidEntry("unknown field: " + ", ".join(sorted(unknown)))
        if len(changes) == 0:
            raise InvalidEntry("nothing to change: send at least one field")
        for key in changes:
            if key != "note" and changes[key] is None:
                raise InvalidEntry(f"{key} must not be null")

        entry = (await self._session.execute(self._scoped(entry_id).with_for_update())).scalar_one_or_none()
        if entry is None:
            raise EntryNotFound("Glossary entry not found.")

        terms = self._cleaned_terms(entry, changes)
        term_changes = {key: value for key, value in terms.items() if getattr(entry, key) != value}
        if len(term_changes) > 0 and entry.status not in TERM_EDITABLE_STATUSES:
            raise EntryConflict(
                f"The terms of an entry can only be changed while it is draft or rejected (it is {entry.status}); "
                "move it back to draft first.")

        changed: dict[str, Any] = dict(term_changes)
        if "note" in changes:
            note = _clean_note(changes["note"])
            if note != entry.note:
                changed["note"] = note
        if "status" in changes and changes["status"] != entry.status:
            changed["status"] = self._checked_transition(entry.status, changes["status"])
        if len(changed) == 0:
            return entry

        if entry.status == "sent" and changed.get("status", "sent") not in ("sent", "accepted"):
            entry.sent_at = None                    # it left `sent` for good: a later `sent` is a new sending with its own time
        for key, value in changed.items():
            setattr(entry, key, value)
        if any(key != "note" for key in changed):
            entry.export_id = None                  # whatever was exported no longer describes this entry: it must not be confirmable
        entry.updated_at = _now()
        await self._flush_unique(entry)
        await self._session.commit()
        self._changed()
        return entry

    def _cleaned_terms(self, entry: GlossaryEntry, changes: Mapping[str, Any]) -> dict[str, Any]:
        """The term fields after the change, each validated; the lists are checked against the final English term."""
        english = clean_english_term(changes["english_term"], self._max_term_chars) if "english_term" in changes else entry.english_term
        language = clean_language(changes["language"]) if "language" in changes else entry.language
        native = clean_native_term(changes["native_term"], self._max_term_chars) if "native_term" in changes else entry.native_term
        also_ok = list(changes["also_ok"]) if "also_ok" in changes else list(entry.also_ok)
        wrong = list(changes["wrong_english"]) if "wrong_english" in changes else list(entry.wrong_english)
        if any(key in changes for key in ("english_term", "also_ok", "wrong_english")):
            also_ok = clean_word_list(also_ok, "also_ok", self._max_term_chars, english)
            wrong = clean_word_list(wrong, "wrong_english", self._max_term_chars, english)
            check_lists_do_not_overlap(also_ok, wrong)
        return {"english_term": english, "language": language, "native_term": native, "also_ok": also_ok, "wrong_english": wrong}

    @staticmethod
    def _checked_transition(current: str, target: str) -> str:
        if target not in GLOSSARY_STATUSES:
            raise InvalidEntry("status is not a glossary status")
        if target == "sent":
            raise EntryConflict("An entry becomes 'sent' only when its export is confirmed.")
        if target not in ALLOWED_TRANSITIONS[current]:
            raise EntryConflict(f"An entry that is {current} cannot become {target}.")
        return target

    async def delete(self, entry_id: uuid.UUID) -> None:
        entry = (await self._session.execute(self._scoped(entry_id).with_for_update())).scalar_one_or_none()
        if entry is None:
            raise EntryNotFound("Glossary entry not found.")
        if entry.status not in DELETABLE_STATUSES:
            raise EntryConflict(f"Only a draft or rejected entry can be deleted (it is {entry.status}).")
        await self._session.delete(entry)
        await self._session.commit()
        self._changed()

    # ------------------------------------------------------------------ export
    async def export(self, status: str) -> ExportResult:
        """
        The pivoted rows of the entries with this status (`ready`, `draft`, `sent`, `accepted` or `all`), and an export id written on those
        entries (replacing any older one). The id depends only on the content (see `export_id_for`): exporting unchanged entries again gives
        the same id. Their status does not change: `confirm` does that once the caller has the file.

        The entries are locked first, in id order (the same order every multi-row writer uses, so two of them can never wait for each
        other), and the rows and the id are computed from what was read under the lock. A change committed while this waited is therefore
        in the file, and one that comes after this commits clears the id again. Nothing can stamp an id on content it did not describe.
        """
        statuses = EXPORT_STATUSES.get(status)
        if statuses is None:
            raise InvalidEntry("status must be one of " + ", ".join(EXPORT_STATUSES))
        # A row holds at most one entry per language, so more entries than this can only make more rows than allowed.
        fetch_limit = self._export_max_rows * len(ENTRY_LANGUAGES) + 1
        entries = (await self._session.execute(
            select(GlossaryEntry).where(GlossaryEntry.tenant_id == self._tenant_id, GlossaryEntry.status.in_(statuses))
            .order_by(GlossaryEntry.id).limit(fetch_limit)
            .with_for_update().execution_options(populate_existing=True))).scalars().all()
        rows = pivot_rows(entries)
        if len(rows) > self._export_max_rows:
            await self._session.rollback()
            raise ExportTooLarge(f"The export would have more than {self._export_max_rows} rows: ask for a narrower status filter.")
        export_id = export_id_for(self._tenant_id, status, entries)
        if len(entries) > 0:
            locked_ids = _uuid_array([entry.id for entry in entries])
            await self._session.execute(
                update(GlossaryEntry).where(GlossaryEntry.tenant_id == self._tenant_id, GlossaryEntry.id == any_(locked_ids))
                .values(export_id=export_id))
        await self._session.commit()
        return ExportResult(export_id=export_id, rows=rows)

    async def confirm(self, export_id: uuid.UUID) -> int:
        """
        Move the entries that carry this export id and are still `ready` to `sent`, in one statement. Returns how many moved, so confirming
        the same export twice answers 0 the second time. An export id that no entry of this tenant carries is not found: an entry that was
        changed or exported with different content after this export no longer carries it, so only the latest content can be confirmed.

        The entries are locked in id order first (see `export`), and the status is read under the lock, so a change that is committing
        at the same moment is either before this (the entry is skipped) or after it.
        """
        carrying = (await self._session.execute(
            select(GlossaryEntry.id, GlossaryEntry.status)
            .where(GlossaryEntry.tenant_id == self._tenant_id, GlossaryEntry.export_id == export_id)
            .order_by(GlossaryEntry.id).with_for_update())).all()
        if len(carrying) == 0:
            await self._session.rollback()
            raise ExportNotFound("Export not found.")
        ready = [row.id for row in carrying if row.status == "ready"]
        count = 0
        if len(ready) > 0:
            now = _now()
            moved = await self._session.execute(
                update(GlossaryEntry)
                .where(GlossaryEntry.tenant_id == self._tenant_id, GlossaryEntry.id == any_(_uuid_array(ready)))
                .values(status="sent", sent_at=now, updated_at=now).returning(GlossaryEntry.id))
            count = len(moved.all())
        await self._session.commit()
        if count > 0:
            self._changed()
        return count


def _uuid_array(ids: Sequence[uuid.UUID]):
    """One array parameter for `id = ANY(...)`: an IN list sends one parameter per id and the driver refuses more than 32767."""
    return literal(list(ids), type_=ARRAY(PG_UUID(as_uuid=True)))
