"""The .env.example file must list every setting of config.py with its default, so the two cannot drift apart."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic_core import PydanticUndefined

from translation_service.config import Settings

ROOT = Path(__file__).resolve().parent.parent
ENV_EXAMPLE = ROOT / ".env.example"
COMPOSE = ROOT / "docker-compose.yml"
NO_DEFAULT_IN_EXAMPLE = {"DATABASE_URL", "BHASHINI_TOKEN"}     # required or secret: the example holds a placeholder or nothing


def parse_env_example() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if match is not None:
            assert match.group(1) not in values, f"{match.group(1)} appears twice in .env.example"
            values[match.group(1)] = match.group(2)
    return values


def as_text(default: object) -> str:
    if isinstance(default, bool):
        return "true" if default else "false"
    return str(default)


def test_the_example_lists_exactly_the_variables_of_settings():
    assert set(parse_env_example()) == set(Settings.model_fields)


def test_the_example_keeps_the_order_of_settings():
    assert list(parse_env_example()) == list(Settings.model_fields)


@pytest.mark.parametrize("name", [n for n in Settings.model_fields if n not in NO_DEFAULT_IN_EXAMPLE])
def test_the_example_value_is_the_default_of_settings(name):
    default = Settings.model_fields[name].default
    assert default is not PydanticUndefined
    assert parse_env_example()[name] == as_text(default)


def test_every_variable_has_a_comment_line_right_above_it():
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if re.match(r"^[A-Z][A-Z0-9_]*=", line):
            assert lines[index - 1].startswith("# "), f"no comment above {line.split('=')[0]}"


def test_the_secrets_are_marked_and_have_no_real_value():
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    values = parse_env_example()
    assert values["BHASHINI_TOKEN"] == ""
    assert re.search(r"# \[secret\][^\n]*\nBHASHINI_TOKEN=", text)
    assert re.search(r"# \[secret\][^\n]*\nDATABASE_URL=", text)
    assert re.search(r"# \[secret file\][^\n]*\nGOOGLE_APPLICATION_CREDENTIALS=", text)


def test_the_example_with_the_token_filled_in_is_a_valid_configuration():
    values = parse_env_example()
    values["BHASHINI_TOKEN"] = "synthetic-token"
    settings = Settings(_env_file=None, **values)
    assert settings.allowed_providers == ("bhashini",)
    assert settings.REQUEST_LOG_DB is True


def test_the_compose_file_passes_every_setting_to_the_app():
    text = COMPOSE.read_text(encoding="utf-8")
    missing = [name for name in Settings.model_fields if re.search(rf"^\s+{name}:", text, flags=re.MULTILINE) is None]
    assert missing == []


def test_the_configuration_page_documents_every_setting():
    text = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    missing = [name for name in Settings.model_fields if f"`{name}`" not in text]
    assert missing == []


# ---------------------------------------------------------------- delivery files that are checked by reading them
def test_the_app_refuses_to_start_in_compose_without_a_bhashini_token():
    text = COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^\s+BHASHINI_TOKEN: \$\{BHASHINI_TOKEN:\?[^}]+\}$", text, flags=re.MULTILINE) is not None


def test_the_migrate_and_admin_services_get_the_database_url_and_nothing_else():
    text = COMPOSE.read_text(encoding="utf-8")
    for service in ("migrate", "admin"):
        block = re.search(rf"^  {service}:\n(.*?)(?=^  \w|^\w|\Z)", text, flags=re.MULTILINE | re.DOTALL)
        assert block is not None, service
        environment = re.search(r"environment:\n((?:      .*\n)+)", block.group(1))
        assert environment is not None and re.findall(r"^\s+(\w+):", environment.group(1), flags=re.MULTILINE) == ["DATABASE_URL"], service


def test_the_admin_service_is_a_tools_profile_that_runs_add_service():
    text = COMPOSE.read_text(encoding="utf-8")
    block = re.search(r"^  admin:\n(.*?)(?=^\w|\Z)", text, flags=re.MULTILINE | re.DOTALL)
    assert block is not None
    assert "profiles: [tools]" in block.group(1)
    assert 'entrypoint: ["python", "scripts/add_service.py"]' in block.group(1)


def test_the_app_gets_longer_to_stop_than_a_request_may_run():
    compose = COMPOSE.read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "stop_grace_period: 130s" in compose
    assert '"--timeout-graceful-shutdown", "125"' in dockerfile
    assert Settings.model_fields["REQUEST_TIMEOUT_SECONDS"].default < 125 < 130


def test_every_pip_cache_in_ci_names_its_dependency_files():
    lines = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8").splitlines()
    caches = [index for index, line in enumerate(lines) if line.strip() == "cache: pip"]
    assert len(caches) == 3
    for index in caches:
        assert lines[index + 1].strip() == "cache-dependency-path: |"
        assert (lines[index + 2].strip(), lines[index + 3].strip()) == ("pyproject.toml", "constraints.txt")


@pytest.mark.parametrize("name", ["BHASHINI_DETECTION_MODELS", "GOOGLE_DETECTION_MODELS"])
def test_compose_passes_an_explicitly_empty_detection_list_through(name):
    """`${NAME-default}` (no colon) applies the default only when the variable is unset, so an operator who sets it to nothing really
    switches detection off; `${NAME:-default}` would put the built-in models back."""
    text = COMPOSE.read_text(encoding="utf-8")
    line = re.search(rf"^\s+{name}: (.*)$", text, flags=re.MULTILINE)
    assert line is not None
    assert line.group(1).startswith("${" + name + "-"), line.group(1)
