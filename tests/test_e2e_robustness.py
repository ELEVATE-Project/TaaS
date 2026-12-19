"""
Black-box tests of the service under load and at its edges: many callers at once, the largest request the limits promise to accept, text
that is awkward but legal, and the size limit of the glossary export. Real auth and request log on Postgres; fake provider transport.
"""
from __future__ import annotations

import asyncio

import httpx

from tests.conftest import requires_pg
from tests.helpers_core import ok_body
from tests.helpers_e2e import FARMING, Env, FakeBhashini, texts_of

pytestmark = requires_pg


async def test_many_callers_at_once_get_their_own_answers_and_the_provider_limit_holds(pg):
    state = {"running": 0, "peak": 0}

    async def slow_echo(payload):
        state["running"] += 1
        state["peak"] = max(state["peak"], state["running"])
        try:
            await asyncio.sleep(0.02)
        finally:
            state["running"] -= 1
        return httpx.Response(200, content=ok_body([f"EN:{t}" for t in texts_of(payload)]))

    bhashini = FakeBhashini()
    bhashini.hooks.append(slow_echo)
    async with await Env.start(pg, bhashini=bhashini, MAX_CONCURRENT_PROVIDER_CALLS=3, BHASHINI_MAX_BATCH_SIZE=2) as env:
        await env.do(env.admin.grant, "analytics", "katha")

        async def one(number: int):
            tenant = "mitra" if number % 2 == 0 else "katha"
            texts = [f"call{number}-a", f"call{number}-b", f"call{number}-c"]
            response = await env.translate(*texts, tenant=tenant, headers={"X-Request-ID": f"trace-{number}"})
            return number, tenant, texts, response

        answers = await asyncio.gather(*(one(n) for n in range(40)))
        for _number, _tenant, texts, response in answers:
            assert response.status_code == 200, response.text
            assert [x["text"] for x in response.json()["results"]] == [f"EN:{t}" for t in texts]      # nobody gets another call's text
        assert state["peak"] <= 3 and state["peak"] >= 2                      # the limit is shared by all requests, and it was used
        rows = {row.request_id: row for row in await env.request_rows()}
        assert len(rows) == 40
        for number, tenant, _, response in answers:
            row = rows[response.json()["request_id"]]
            assert (row.tenant_id, row.caller_trace_id, row.items, row.http_status) == (tenant, f"trace-{number}", 3, 200)


async def test_the_largest_request_the_limits_promise_is_accepted(pg):
    """MAX_ITEMS_PER_REQUEST x MAX_TEXT_CHARS of Indic text must fit MAX_REQUEST_BYTES (the comment of the setting says about 3 MB)."""
    bhashini = FakeBhashini()
    async with await Env.start(pg, bhashini=bhashini) as env:
        settings = env.settings
        text = ("ಕ" * (settings.MAX_TEXT_CHARS - 1)) + "."
        assert len(text) == settings.MAX_TEXT_CHARS
        items = [{"id": f"submission-{n:04d}:{n % 7}", "text": text} for n in range(settings.MAX_ITEMS_PER_REQUEST)]
        r = await env.translate(items=items)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert data["usage"] == {"items": 200, "chars": 200 * 5000, "failed": 0}
        assert [x["id"] for x in data["results"]] == [i["id"] for i in items]
        assert bhashini.calls == 20                                             # chunks of BHASHINI_MAX_BATCH_SIZE (10)
        one_over = await env.translate(items=items + [{"id": "extra", "text": "x"}])
        assert one_over.status_code == 422 and "too many items" in one_over.json()["detail"]


async def test_awkward_but_legal_text_goes_through_unchanged(pg):
    multi = "line one\nline two\twith a tab\r\nand a windows break"
    emoji = "ಕೃಷಿ 🌾 ವ್ಯವಸಾಯ\u200d ok"
    outputs = {multi: "A\nB", emoji: "farm 🌾"}
    bhashini = FakeBhashini(outputs)
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.translate(multi, emoji)
        assert [x["text"] for x in r.json()["results"]] == ["A\nB", "farm 🌾"]
        assert bhashini.all_texts() == [multi, emoji]                       # the provider saw the texts exactly as sent
        assert r.json()["usage"]["chars"] == len(multi) + len(emoji)
        # an id with unicode, a colon and a slash is echoed as sent
        odd = await env.translate(items=[{"id": "ಸಂಖ್ಯೆ/12:3", "text": "x"}])
        assert odd.json()["results"][0]["id"] == "ಸಂಖ್ಯೆ/12:3"
        # the provider's surrounding whitespace is trimmed, a whitespace-only text is refused before the provider
        assert (await env.translate(items=[{"id": "w", "text": " \n\t "}])).status_code == 422


async def test_glossary_entries_are_compared_after_unicode_normalisation(pg):
    async with await Env.start(pg) as env:
        decomposed = "\u0995\u09c7\u09be"                    # Bengali KA + E + AA, which is the same letter as the composed KA + O
        composed = "\u0995\u09cb"
        created = await env.post("/v1/glossary/entries", {"english_term": "x", "language": "bn", "native_term": decomposed})
        assert created.status_code == 201 and created.json()["native_term"] == composed      # stored in NFC
        again = await env.post("/v1/glossary/entries", {"english_term": "X", "language": "bn", "native_term": composed})
        assert again.status_code == 409
        # and a source text typed either way matches the entry
        await env.set_status(created.json()["id"], "ready")
        env.bhashini.outputs.update({decomposed: "other", composed: "other"})
        for source in (decomposed, composed):
            r = await env.translate(source, source="bn", glossary="flag")
            assert r.json()["results"][0]["status"] == "needs_review", source


async def test_the_export_refuses_more_rows_than_the_setting_allows_and_a_narrower_filter_still_works(pg):
    async with await Env.start(pg, GLOSSARY_EXPORT_MAX_ROWS=2) as env:
        for number, term in enumerate(("one", "two", "three")):
            await env.create_entry(term, f"ಪದ{number}", ready=(number < 2))
        everything = await env.get("/v1/glossary/export", params={"format": "json", "status": "all"})
        assert everything.status_code == 422 and "more than 2 rows" in everything.json()["detail"]
        for fmt in ("csv", "xlsx"):
            assert (await env.get("/v1/glossary/export", params={"format": fmt, "status": "all"})).status_code == 422
        assert (await env.get("/v1/glossary/export", params={"format": "json"})).json()["count"] == 2
        assert (await env.get("/v1/glossary/export", params={"format": "json", "status": "draft"})).json()["count"] == 1


async def test_word_lists_at_their_limits(pg):
    async with await Env.start(pg, GLOSSARY_MAX_TERM_CHARS=30) as env:
        twenty = [f"word {n}" for n in range(20)]
        created = await env.post("/v1/glossary/entries", {"english_term": "farming", "language": "kn", "native_term": FARMING,
                                                          "also_ok": twenty, "wrong_english": [f"bad {n}" for n in range(20)]})
        assert created.status_code == 201 and len(created.json()["also_ok"]) == 20
        exact = await env.post("/v1/glossary/entries", {"english_term": "e" * 30, "language": "kn", "native_term": "ಒಂದು"})
        assert exact.status_code == 201
        over = await env.post("/v1/glossary/entries", {"english_term": "e" * 31, "language": "kn", "native_term": "ಎರಡು"})
        assert over.status_code == 422
