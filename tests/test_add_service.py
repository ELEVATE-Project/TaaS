"""scripts/add_service.py: the command functions against a scratch database, then the command line around them."""
from __future__ import annotations

import asyncio
import re

import httpx
import pytest
from sqlalchemy import func, select

from tests.helpers_auth import add_service, add_tenant, load_add_service, make_auth_app
from translation_service.auth import TOKEN_PREFIX, hash_token
from translation_service.db.models import CallingService, CallingServiceTenant, Tenant

script = load_add_service()
ScriptError = script.ScriptError
TOKEN_PATTERN = re.compile(r"svc_[A-Za-z0-9_-]{43}")


async def status_of(db, token: str, tenant: str) -> int:
    """The HTTP status that the real auth dependency gives this token for this tenant."""
    transport = httpx.ASGITransport(app=make_auth_app(db.sessionmaker))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/whoami", headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant})
    return response.status_code


async def count(session, model) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def granted_tenants(session, service_name: str) -> list[str]:
    rows = await session.execute(
        select(CallingServiceTenant.tenant_id).join(CallingService, CallingService.id == CallingServiceTenant.service_id)
        .where(CallingService.name == service_name).order_by(CallingServiceTenant.tenant_id))
    return list(rows.scalars())


# ------------------------------------------------------------------ validation (no database)
@pytest.mark.parametrize("value", ["mitra", "a", "dots-2", "tenant_1", "0", "a" * 50, "a-b_c-9"])
def test_valid_tenant_ids_are_accepted(value):
    assert script.clean_tenant_id(value) == value


@pytest.mark.parametrize("value", ["", "Mitra", "MITRA", "a b", "a.b", "a/b", " mitra", "mitra ", "mitra\n", "a" * 51, "ಕನ್ನಡ", "a;b", "é"])
def test_invalid_tenant_ids_are_refused_with_the_rule_in_the_message(value):
    with pytest.raises(ScriptError, match="invalid tenant id"):
        script.clean_tenant_id(value)


def test_names_are_trimmed():
    assert script.clean_name("  Analytics Service ", "service") == "Analytics Service"


@pytest.mark.parametrize("value", ["", "   ", "\t"])
def test_a_blank_name_is_refused(value):
    with pytest.raises(ScriptError, match="must not be blank"):
        script.clean_name(value, "service")


def test_a_name_over_100_characters_is_refused_and_100_is_fine():
    assert len(script.clean_name("n" * 100, "service")) == 100
    with pytest.raises(ScriptError, match="at most 100"):
        script.clean_name("n" * 101, "service")


def test_a_name_with_control_characters_is_refused():
    with pytest.raises(ScriptError, match="control characters"):
        script.clean_name("two\nlines", "tenant")


@pytest.mark.parametrize("value", ["ಕ್ಷೇತ್ರ\u200d ಸೇವೆ", "क्ष\u200cत्र", "ab\u200dcd", "Plain Name 2"])
def test_the_two_joiners_of_indic_spelling_are_allowed(value):
    assert script.clean_name(value, "tenant") == value


@pytest.mark.parametrize("value", ["a\u200bb", "a\u2060b", "a\ufeffb", "a\u202eb", "a\x00b", "a\u0085b", "a\u00adb"])
def test_other_invisible_control_and_format_characters_are_still_refused(value):
    with pytest.raises(ScriptError, match="control characters"):
        script.clean_name(value, "tenant")


def test_a_name_of_only_joiners_is_blank():
    with pytest.raises(ScriptError, match="must not be blank"):
        script.clean_name("\u200d\u200c", "service")


# ------------------------------------------------------------------ create-tenant
async def test_create_tenant_stores_the_tenant_active(pg):
    async with pg.sessionmaker() as session:
        await script.create_tenant(session, "mitra", "  Mitra  ")
    async with pg.sessionmaker() as session:
        tenant = await session.get(Tenant, "mitra")
    assert (tenant.name, tenant.is_active) == ("Mitra", True)


async def test_creating_a_tenant_twice_is_an_error_and_keeps_the_first(pg):
    async with pg.sessionmaker() as session:
        await script.create_tenant(session, "mitra", "Mitra")
        with pytest.raises(ScriptError, match="already exists"):
            await script.create_tenant(session, "mitra", "Other name")
    async with pg.sessionmaker() as session:
        assert (await session.get(Tenant, "mitra")).name == "Mitra"


@pytest.mark.parametrize(("tenant_id", "name"), [("Bad Id", "Name"), ("ok", "  ")])
async def test_create_tenant_with_bad_input_creates_nothing(pg, tenant_id, name):
    async with pg.sessionmaker() as session:
        with pytest.raises(ScriptError):
            await script.create_tenant(session, tenant_id, name)
        assert await count(session, Tenant) == 0


# ------------------------------------------------------------------ create-service
async def test_create_service_grants_every_tenant_and_returns_a_working_token(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        service_id, token = await script.create_service(session, "analytics", ["mitra", "katha"])
    assert TOKEN_PATTERN.fullmatch(token) is not None
    async with pg.sessionmaker() as session:
        service = await session.get(CallingService, service_id)
        assert (service.name, service.is_active) == ("analytics", True)
        assert await granted_tenants(session, "analytics") == ["katha", "mitra"]
    assert await status_of(pg, token, "mitra") == 200
    assert await status_of(pg, token, "katha") == 200


async def test_only_the_hash_of_the_token_is_stored(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        service_id, token = await script.create_service(session, "analytics", ["mitra"])
    async with pg.sessionmaker() as session:
        service = await session.get(CallingService, service_id)
    assert service.bearer_token_hash == hash_token(token)
    assert token not in repr(vars(service))


async def test_a_tenant_named_twice_is_granted_once(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await script.create_service(session, "analytics", ["mitra", "mitra"])
    async with pg.sessionmaker() as session:
        assert await granted_tenants(session, "analytics") == ["mitra"]


async def test_creating_a_service_twice_is_an_error_and_keeps_the_first_token_working(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await script.create_service(session, "analytics", ["mitra"])
        with pytest.raises(ScriptError, match="already exists"):
            await script.create_service(session, "analytics", ["mitra"])
        assert await count(session, CallingService) == 1
    assert await status_of(pg, token, "mitra") == 200


async def test_a_service_needs_at_least_one_tenant(pg):
    async with pg.sessionmaker() as session:
        with pytest.raises(ScriptError, match="at least one --tenant"):
            await script.create_service(session, "analytics", [])
        assert await count(session, CallingService) == 0


async def test_an_unknown_tenant_creates_no_service_at_all(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        with pytest.raises(ScriptError, match="unknown tenant 'nowhere'"):
            await script.create_service(session, "analytics", ["mitra", "nowhere"])
        assert await count(session, CallingService) == 0
        assert await count(session, CallingServiceTenant) == 0


async def test_an_inactive_tenant_cannot_be_granted_at_creation(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "closed", active=False)
        with pytest.raises(ScriptError, match="inactive"):
            await script.create_service(session, "analytics", ["closed"])
        assert await count(session, CallingService) == 0


async def test_an_invalid_tenant_id_and_a_blank_service_name_are_refused(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        with pytest.raises(ScriptError, match="invalid tenant id"):
            await script.create_service(session, "analytics", ["Mitra"])
        with pytest.raises(ScriptError, match="must not be blank"):
            await script.create_service(session, "  ", ["mitra"])
        assert await count(session, CallingService) == 0


# ------------------------------------------------------------------ grant and revoke
async def test_grant_lets_the_service_act_for_the_tenant(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        _, token = await script.create_service(session, "analytics", ["mitra"])
    assert await status_of(pg, token, "katha") == 403
    async with pg.sessionmaker() as session:
        await script.grant(session, "analytics", "katha")
    assert await status_of(pg, token, "katha") == 200


async def test_granting_twice_is_an_error(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await script.create_service(session, "analytics", ["mitra"])
        with pytest.raises(ScriptError, match="already granted"):
            await script.grant(session, "analytics", "mitra")


@pytest.mark.parametrize(("service", "tenant", "message"), [
    ("ghost", "mitra", "unknown service 'ghost'"),
    ("analytics", "nowhere", "unknown tenant 'nowhere'"),
    ("analytics", "closed", "inactive"),
    ("analytics", "Bad Id", "invalid tenant id"),
])
async def test_grant_refuses_unknown_inactive_and_invalid_names(pg, service, tenant, message):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "closed", active=False)
        await script.create_service(session, "analytics", ["mitra"])
        with pytest.raises(ScriptError, match=message):
            await script.grant(session, service, tenant)
        assert await granted_tenants(session, "analytics") == ["mitra"]


async def test_revoke_takes_the_tenant_away_at_once(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        _, token = await script.create_service(session, "analytics", ["mitra", "katha"])
    async with pg.sessionmaker() as session:
        await script.revoke(session, "analytics", "katha")
        assert await granted_tenants(session, "analytics") == ["mitra"]
    assert await status_of(pg, token, "katha") == 403
    assert await status_of(pg, token, "mitra") == 200


async def test_revoking_what_is_not_granted_is_an_error(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        await script.create_service(session, "analytics", ["mitra"])
        with pytest.raises(ScriptError, match="not granted"):
            await script.revoke(session, "analytics", "katha")
        with pytest.raises(ScriptError, match="unknown tenant"):
            await script.revoke(session, "analytics", "nowhere")
        with pytest.raises(ScriptError, match="unknown service"):
            await script.revoke(session, "ghost", "mitra")


async def test_revoke_works_for_an_inactive_tenant(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await script.create_service(session, "analytics", ["mitra"])
        await script.deactivate_tenant(session, "mitra")
        await script.revoke(session, "analytics", "mitra")
        assert await granted_tenants(session, "analytics") == []


# ------------------------------------------------------------------ rotate-token
async def test_a_rotated_token_works_and_the_old_one_stops_at_once(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        service_id, old_token = await script.create_service(session, "analytics", ["mitra"])
    assert await status_of(pg, old_token, "mitra") == 200
    async with pg.sessionmaker() as session:
        new_token = await script.rotate_token(session, "analytics")
    assert TOKEN_PATTERN.fullmatch(new_token) is not None
    assert new_token != old_token
    assert await status_of(pg, old_token, "mitra") == 401
    assert await status_of(pg, new_token, "mitra") == 200
    async with pg.sessionmaker() as session:
        assert (await session.get(CallingService, service_id)).bearer_token_hash == hash_token(new_token)


async def test_rotation_keeps_the_grants_and_the_service_id(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        service_id, _ = await script.create_service(session, "analytics", ["mitra", "katha"])
        await script.rotate_token(session, "analytics")
        assert await granted_tenants(session, "analytics") == ["katha", "mitra"]
        assert (await session.execute(select(CallingService.id))).scalar_one() == service_id


async def test_rotating_an_unknown_or_inactive_service_is_an_error(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await script.create_service(session, "analytics", ["mitra"])
        await script.deactivate_service(session, "analytics")
        with pytest.raises(ScriptError, match="unknown service"):
            await script.rotate_token(session, "ghost")
        with pytest.raises(ScriptError, match="inactive"):
            await script.rotate_token(session, "analytics")


# ------------------------------------------------------------------ deactivate
async def test_a_deactivated_service_token_is_refused_like_an_unknown_one(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await script.create_service(session, "analytics", ["mitra"])
        await script.deactivate_service(session, "analytics")
        with pytest.raises(ScriptError, match="already inactive"):
            await script.deactivate_service(session, "analytics")
        with pytest.raises(ScriptError, match="unknown service"):
            await script.deactivate_service(session, "ghost")
    assert await status_of(pg, token, "mitra") == 401


async def test_a_deactivated_tenant_is_refused_for_every_service(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        _, first = await script.create_service(session, "first", ["mitra", "katha"])
        _, second = await script.create_service(session, "second", ["mitra"])
        await script.deactivate_tenant(session, "mitra")
        with pytest.raises(ScriptError, match="already inactive"):
            await script.deactivate_tenant(session, "mitra")
        with pytest.raises(ScriptError, match="unknown tenant"):
            await script.deactivate_tenant(session, "nowhere")
    assert await status_of(pg, first, "mitra") == 403
    assert await status_of(pg, second, "mitra") == 403
    assert await status_of(pg, first, "katha") == 200


async def test_deactivating_keeps_the_rows(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await script.create_service(session, "analytics", ["mitra"])
        await script.deactivate_service(session, "analytics")
        await script.deactivate_tenant(session, "mitra")
        assert await count(session, CallingService) == 1
        assert await count(session, Tenant) == 1
        assert await count(session, CallingServiceTenant) == 1


# ------------------------------------------------------------------ activate
async def test_activating_a_service_makes_its_old_token_work_again(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await script.create_service(session, "analytics", ["mitra"])
        await script.deactivate_service(session, "analytics")
    assert await status_of(pg, token, "mitra") == 401
    async with pg.sessionmaker() as session:
        await script.activate_service(session, "analytics")
    assert await status_of(pg, token, "mitra") == 200


async def test_activating_a_service_that_is_active_or_unknown_is_an_error(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await script.create_service(session, "analytics", ["mitra"])
        with pytest.raises(ScriptError, match="already active"):
            await script.activate_service(session, "analytics")
        with pytest.raises(ScriptError, match="unknown service 'ghost'"):
            await script.activate_service(session, "ghost")


async def test_activating_a_tenant_lets_its_services_act_for_it_again(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await script.create_service(session, "analytics", ["mitra"])
        await script.deactivate_tenant(session, "mitra")
    assert await status_of(pg, token, "mitra") == 403
    async with pg.sessionmaker() as session:
        await script.activate_tenant(session, "mitra")
    assert await status_of(pg, token, "mitra") == 200


async def test_activating_a_tenant_that_is_active_unknown_or_invalid_is_an_error(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        with pytest.raises(ScriptError, match="already active"):
            await script.activate_tenant(session, "mitra")
        with pytest.raises(ScriptError, match="unknown tenant 'nowhere'"):
            await script.activate_tenant(session, "nowhere")
        with pytest.raises(ScriptError, match="invalid tenant id"):
            await script.activate_tenant(session, "Bad Id")


def test_the_module_help_lists_the_activate_commands():
    assert "activate-service --name" in script.__doc__
    assert "activate-tenant --id" in script.__doc__
    assert "activate-service" in script.build_parser().format_help()
    assert "activate-tenant" in script.build_parser().format_help()


# ------------------------------------------------------------------ duplicate race
async def test_a_duplicate_service_name_found_only_at_write_time_gives_the_clear_error(pg, monkeypatch):
    """Two runs of the script can both pass the existence check; the database then refuses the second (unique name)."""
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_service(session, "analytics", ["mitra"])

    async with pg.sessionmaker() as session:
        real_execute = session.execute

        async def blind_existence_check(statement, *args, **kwargs):
            result = await real_execute(statement, *args, **kwargs)
            if "calling_services.name" in str(statement):
                return type("Blind", (), {"scalar_one_or_none": staticmethod(lambda: None)})()
            return result

        monkeypatch.setattr(session, "execute", blind_existence_check)
        with pytest.raises(ScriptError, match="service 'analytics' already exists"):
            await script.create_service(session, "analytics", ["mitra"])
    async with pg.sessionmaker() as session:
        assert await count(session, CallingService) == 1
        assert await count(session, CallingServiceTenant) == 1


# ------------------------------------------------------------------ list
async def test_list_shows_services_tenants_and_flags(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        await add_tenant(session, "unused")
        await script.create_service(session, "analytics", ["mitra", "katha"])
        await script.create_service(session, "other", ["mitra"])
        await script.deactivate_service(session, "other")
        await script.deactivate_tenant(session, "katha")
        services, tenants = await script.list_all(session)
    lines = script.format_listing(services, tenants)
    assert [(s.name, s.is_active, [(t.id, t.is_active) for t in s.tenants]) for s in services] == [
        ("analytics", True, [("katha", False), ("mitra", True)]),
        ("other", False, [("mitra", True)]),
    ]
    assert [(t.id, t.is_active) for t in tenants] == [("katha", False), ("mitra", True), ("unused", True)]
    text = "\n".join(lines)
    assert "analytics [active]" in text
    assert "other [inactive]" in text
    assert "tenant katha [inactive]" in text
    assert "  unused [active] Tenant unused" in text


async def test_list_never_shows_tokens_or_hashes(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await script.create_service(session, "analytics", ["mitra"])
        rotated = await script.rotate_token(session, "analytics")
        services, tenants = await script.list_all(session)
        stored = (await session.execute(select(CallingService.bearer_token_hash))).scalar_one()
    text = "\n".join(script.format_listing(services, tenants))
    for secret in (token, rotated, hash_token(token), hash_token(rotated), stored, TOKEN_PREFIX):
        assert secret not in text
    assert all(not hasattr(view, "bearer_token_hash") for view in services)


async def test_list_of_an_empty_database(pg):
    async with pg.sessionmaker() as session:
        services, tenants = await script.list_all(session)
    assert script.format_listing(services, tenants) == ["services: none", "tenants: none"]


async def test_a_service_without_grants_is_listed_as_such(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_service(session, "bare", [])
        services, tenants = await script.list_all(session)
    assert "    (no tenants granted)" in script.format_listing(services, tenants)


# ------------------------------------------------------------------ the command line
def parse(*argv: str):
    return script.build_parser().parse_args(list(argv))


async def run_command(pg, *argv: str) -> list[str]:
    async with pg.sessionmaker() as session:
        return await script.execute(parse(*argv), session)


async def test_the_commands_run_end_to_end_through_the_parser(pg):
    assert await run_command(pg, "create-tenant", "--id", "mitra", "--name", "Mitra") == ["created tenant mitra"]
    created = await run_command(pg, "create-service", "--name", "analytics", "--tenant", "mitra")
    token = next(line.split(": ", 1)[1] for line in created if line.startswith("token: "))
    assert TOKEN_PATTERN.fullmatch(token) is not None
    assert any(line.startswith("WARNING:") and "only once" in line and "cannot be shown again" in line for line in created)
    assert await status_of(pg, token, "mitra") == 200
    await run_command(pg, "create-tenant", "--id", "katha", "--name", "Katha")
    assert await run_command(pg, "grant", "--service", "analytics", "--tenant", "katha") == ["granted tenant katha to service analytics"]
    assert await run_command(pg, "revoke", "--service", "analytics", "--tenant", "katha") == ["revoked tenant katha from service analytics"]
    rotated = await run_command(pg, "rotate-token", "--service", "analytics")
    assert not any(token in line for line in rotated)
    listing = await run_command(pg, "list")
    assert not any(token in line for line in listing)
    assert await run_command(pg, "deactivate-tenant", "--id", "katha") == ["deactivated tenant katha"]
    assert await run_command(pg, "deactivate-service", "--name", "analytics") == ["deactivated service analytics"]


async def test_the_token_is_printed_once_and_the_warning_comes_with_it(pg):
    await run_command(pg, "create-tenant", "--id", "mitra", "--name", "Mitra")
    created = await run_command(pg, "create-service", "--name", "analytics", "--tenant", "mitra")
    assert sum(TOKEN_PATTERN.search(line) is not None for line in created) == 1
    later = await run_command(pg, "list")
    assert all(TOKEN_PATTERN.search(line) is None for line in later)


@pytest.mark.parametrize("argv", [
    [], ["unknown-command"], ["create-tenant", "--id", "x"], ["create-service", "--tenant", "x"], ["grant", "--service", "s"],
    ["rotate-token"], ["deactivate-tenant"],
])
def test_missing_arguments_and_commands_are_refused_by_the_parser(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        script.main(argv)
    assert stop.value.code == 2
    assert "usage:" in capsys.readouterr().err


async def test_main_without_database_url_exits_2_and_says_why(monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert await asyncio.to_thread(script.main, ["list"]) == 2
    captured = capsys.readouterr()
    assert "DATABASE_URL is not set" in captured.err
    assert captured.out == ""


async def test_main_exits_1_with_a_clear_message_on_bad_input(pg, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", pg.url)
    assert await asyncio.to_thread(script.main, ["create-tenant", "--id", "Bad Id", "--name", "x"]) == 1
    assert await asyncio.to_thread(script.main, ["grant", "--service", "ghost", "--tenant", "mitra"]) == 1
    captured = capsys.readouterr()
    assert "error: invalid tenant id 'Bad Id'" in captured.err
    assert "error: unknown service 'ghost'" in captured.err
    assert captured.out == ""


async def test_main_creates_prints_and_a_repeat_fails_with_exit_1(pg, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", pg.url)
    assert await asyncio.to_thread(script.main, ["create-tenant", "--id", "mitra", "--name", "Mitra"]) == 0
    assert await asyncio.to_thread(script.main, ["create-tenant", "--id", "mitra", "--name", "Mitra"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "created tenant mitra\n"
    assert "error: tenant 'mitra' already exists" in captured.err
    assert await asyncio.to_thread(script.main, ["create-service", "--name", "analytics", "--tenant", "mitra"]) == 0
    out = capsys.readouterr().out
    assert TOKEN_PATTERN.search(out) is not None
    assert "WARNING" in out


async def test_main_with_an_unreachable_database_exits_1_and_does_not_echo_the_url(monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://someone:hunter2secret@127.0.0.1:1/nodb")
    assert await asyncio.to_thread(script.main, ["list"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("error: the database could not be reached")
    assert "hunter2secret" not in error
    assert "127.0.0.1" not in error
