"""Regression tests of the defects the black-box review found: each of these failed before it was fixed."""
from __future__ import annotations

from tests.conftest import requires_pg
from tests.helpers_e2e import TRANSLATE_MODEL, Env

pytestmark = requires_pg

JSON = {"Content-Type": "application/json"}


def translate_body(item: str, extra: str = "") -> bytes:
    """A translate request written by hand, so that JSON escapes such as a lone surrogate reach the server as they are."""
    return (f'{{"provider":"bhashini","model":"{TRANSLATE_MODEL}","source_language":"kn","items":[{item}]{extra}}}').encode()


async def test_nul_in_a_request_id_is_a_404_not_a_database_outage(pg):
    async with await Env.start(pg) as env:
        r = await env.get("/v1/requests/req_%00")
        assert r.status_code in (404, 422), r.text


async def test_huge_offset_is_a_422_not_a_database_outage(pg):
    async with await Env.start(pg) as env:
        r = await env.get("/v1/glossary/entries", params={"offset": 10**30})
        assert r.status_code == 422, r.text


async def test_lone_surrogate_escapes_in_json_are_422_not_500(pg):
    async with await Env.start(pg) as env:
        bodies = {
            "text": translate_body('{"id":"a","text":"\\ud800"}'),
            "id": translate_body('{"id":"a\\ud800","text":"x"}'),
            "trace": translate_body('{"id":"a","text":"x"}', ',"trace":{"caller_trace_id":"a\\ud800"}'),
        }
        for label, body in bodies.items():
            r = await env.call("POST", "/v1/translate", content=body, headers=JSON)
            assert r.status_code == 422, (label, r.status_code, r.text)
            assert "\\ud800" not in r.text and "input" not in r.text


async def test_the_committed_openapi_document_is_current(pg):
    async with await Env.start(pg, ENV="dev") as env:
        served = (await env.get("/openapi.json", service=None, tenant=None, check=False)).json()
        assert served == env.checker.document
