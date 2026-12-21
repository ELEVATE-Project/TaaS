"""Settings validation: every rule of config.py, one bad value at a time, and the message must name the variable and never a secret."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from translation_service.config import Settings, split_list

BASE = dict(DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/db", BHASHINI_TOKEN="synthetic-token")


def build(**overrides) -> Settings:
    return Settings(_env_file=None, **{**BASE, **overrides})


def refused(**overrides) -> str:
    """The text of the ValidationError that these settings raise (the test fails when they are accepted)."""
    with pytest.raises(ValidationError) as caught:
        build(**overrides)
    return str(caught.value)


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "key.json"
    path.write_text("{}", encoding="utf-8")
    return str(path)


def google_settings(key_file: str, **overrides) -> dict:
    return {"ALLOWED_PROVIDERS": "bhashini,google", "GOOGLE_PROJECT_ID": "project-1",
            "GOOGLE_APPLICATION_CREDENTIALS": key_file, **overrides}


def test_the_baseline_is_valid():
    assert build().allowed_providers == ("bhashini",)


# ---------------------------------------------------------------- numbers
POSITIVE_INTS = [
    "MAX_ITEMS_PER_REQUEST", "MAX_TEXT_CHARS", "MAX_REQUEST_BYTES", "MAX_CONCURRENT_PROVIDER_CALLS", "BHASHINI_MAX_BATCH_SIZE",
    "GOOGLE_MAX_BATCH_SIZE", "DATABASE_POOL_MIN_SIZE", "DATABASE_POOL_MAX_SIZE", "REQUEST_LOG_RETENTION_DAYS", "GLOSSARY_MAX_TERM_CHARS",
    "GLOSSARY_EXPORT_MAX_ROWS", "COMPARE_MAX_ITEMS", "COMPARE_MAX_TARGETS",
]


@pytest.mark.parametrize("name", POSITIVE_INTS)
@pytest.mark.parametrize("value", [0, -1])
def test_a_positive_int_setting_below_one_is_refused_by_name(name, value):
    assert name in refused(**{name: value})


@pytest.mark.parametrize("name", POSITIVE_INTS)
def test_a_positive_int_setting_of_one_is_accepted(name):
    overrides = {name: 1}
    if name == "DATABASE_POOL_MAX_SIZE":
        overrides["DATABASE_POOL_MIN_SIZE"] = 1
    assert getattr(build(**overrides), name) == 1


@pytest.mark.parametrize("name", ["BHASHINI_MAX_RETRIES", "GOOGLE_MAX_RETRIES", "RATE_LIMIT_PER_MINUTE", "GLOSSARY_CACHE_SECONDS"])
def test_a_non_negative_int_setting_below_zero_is_refused_by_name(name):
    assert name in refused(**{name: -1})


@pytest.mark.parametrize("name", ["BHASHINI_MAX_RETRIES", "GOOGLE_MAX_RETRIES", "RATE_LIMIT_PER_MINUTE", "GLOSSARY_CACHE_SECONDS"])
def test_a_non_negative_int_setting_accepts_zero(name):
    assert getattr(build(**{name: 0}), name) == 0


@pytest.mark.parametrize("name", ["REQUEST_TIMEOUT_SECONDS", "BHASHINI_TIMEOUT_SECONDS"])
@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_a_timeout_that_is_not_a_positive_finite_number_is_refused_by_name(name, value):
    assert name in refused(**{name: value})


def test_the_google_timeout_must_also_be_positive_and_finite():
    for value in (0, float("inf")):
        assert "GOOGLE_TIMEOUT_SECONDS" in refused(GOOGLE_TIMEOUT_SECONDS=value)


@pytest.mark.parametrize("value", [-1, float("inf")])
def test_the_retry_backoff_must_be_finite_and_not_negative(value):
    assert "PROVIDER_RETRY_BACKOFF_SECONDS" in refused(PROVIDER_RETRY_BACKOFF_SECONDS=value)


def test_a_retry_backoff_of_zero_is_valid():
    assert build(PROVIDER_RETRY_BACKOFF_SECONDS=0).PROVIDER_RETRY_BACKOFF_SECONDS == 0


def test_the_pool_minimum_may_not_exceed_the_maximum_and_may_equal_it():
    message = refused(DATABASE_POOL_MIN_SIZE=3, DATABASE_POOL_MAX_SIZE=2)
    assert "DATABASE_POOL_MIN_SIZE" in message and "DATABASE_POOL_MAX_SIZE" in message
    assert build(DATABASE_POOL_MIN_SIZE=2, DATABASE_POOL_MAX_SIZE=2).DATABASE_POOL_MIN_SIZE == 2


# ---------------------------------------------------------------- timeouts against the request deadline
def test_a_bhashini_timeout_above_the_request_timeout_is_refused():
    message = refused(BHASHINI_TIMEOUT_SECONDS=130, REQUEST_TIMEOUT_SECONDS=120)
    assert "BHASHINI_TIMEOUT_SECONDS" in message and "REQUEST_TIMEOUT_SECONDS" in message


def test_a_google_timeout_above_the_request_timeout_is_refused(key_file):
    message = refused(**google_settings(key_file, GOOGLE_TIMEOUT_SECONDS=130, REQUEST_TIMEOUT_SECONDS=120))
    assert "GOOGLE_TIMEOUT_SECONDS" in message


def test_a_provider_timeout_equal_to_the_request_timeout_is_accepted(key_file):
    settings = build(**google_settings(key_file, BHASHINI_TIMEOUT_SECONDS=120, GOOGLE_TIMEOUT_SECONDS=120, REQUEST_TIMEOUT_SECONDS=120))
    assert (settings.BHASHINI_TIMEOUT_SECONDS, settings.GOOGLE_TIMEOUT_SECONDS) == (120, 120)


# ---------------------------------------------------------------- environment, database, logging
def test_log_payloads_is_refused_in_production_and_allowed_elsewhere():
    assert "LOG_PAYLOADS" in refused(ENV="prod", LOG_PAYLOADS=True)
    assert build(ENV="dev", LOG_PAYLOADS=True).LOG_PAYLOADS is True
    assert build(ENV="prod", LOG_PAYLOADS=False).ENV == "prod"


@pytest.mark.parametrize("name, value", [("ENV", "staging"), ("LOG_LEVEL", "TRACE"), ("LOG_FORMAT", "xml")])
def test_a_value_outside_its_choices_is_refused_by_name(name, value):
    assert name in refused(**{name: value})


@pytest.mark.parametrize("url", ["postgresql://x", "postgres://x", "mysql://x", "sqlite://", "asyncpg://x"])
def test_the_database_url_must_use_the_asyncpg_driver(url):
    assert "DATABASE_URL" in refused(DATABASE_URL=url)


def test_an_empty_database_url_is_refused():
    assert "DATABASE_URL" in refused(DATABASE_URL="")


def test_the_database_url_is_required():
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, BHASHINI_TOKEN="x")
    assert "DATABASE_URL" in str(caught.value)


# ---------------------------------------------------------------- bhashini
def test_a_blank_bhashini_token_is_refused_while_bhashini_is_allowed():
    for token in ("", "  ", "\t "):
        assert "BHASHINI_TOKEN" in refused(BHASHINI_TOKEN=token)


def test_a_token_with_surrounding_spaces_is_accepted_and_the_token_is_not_needed_without_bhashini(key_file):
    assert build(BHASHINI_TOKEN="  tok  ").BHASHINI_TOKEN.get_secret_value().strip() == "tok"
    settings = build(**google_settings(key_file, ALLOWED_PROVIDERS="google", BHASHINI_TOKEN=""))
    assert settings.allowed_providers == ("google",)


@pytest.mark.parametrize("url", ["http://x", "ftp://x/y", "https://", "dhruva.example/pipeline", "", "   "])
def test_the_bhashini_url_must_be_an_https_url_with_a_host(url):
    assert "BHASHINI_URL" in refused(BHASHINI_URL=url)


def test_an_uppercase_https_scheme_is_accepted():
    assert build(BHASHINI_URL="HTTPS://example.org/pipeline").BHASHINI_URL == "HTTPS://example.org/pipeline"


def test_the_bhashini_url_is_not_checked_when_bhashini_is_not_allowed(key_file):
    assert build(**google_settings(key_file, ALLOWED_PROVIDERS="google", BHASHINI_URL="http://x")).allowed_providers == ("google",)


def test_both_bhashini_model_lists_empty_is_refused_but_one_is_enough():
    message = refused(BHASHINI_TRANSLATION_MODELS="", BHASHINI_TRANSLITERATION_MODELS=" , ")
    assert "BHASHINI_TRANSLATION_MODELS" in message and "BHASHINI_TRANSLITERATION_MODELS" in message
    assert build(BHASHINI_TRANSLATION_MODELS="", BHASHINI_TRANSLITERATION_MODELS="m1").bhashini_translation_models == ()
    assert build(BHASHINI_TRANSLATION_MODELS="m1", BHASHINI_TRANSLITERATION_MODELS="").bhashini_transliteration_models == ()


# ---------------------------------------------------------------- provider list
@pytest.mark.parametrize("value", ["bhashini,foo", "foo", "Bhashini", "bhashini;google"])
def test_an_unknown_provider_is_refused_by_name(value):
    message = refused(ALLOWED_PROVIDERS=value)
    assert "ALLOWED_PROVIDERS" in message and "unknown" in message


@pytest.mark.parametrize("value", ["", ",", " , ,"])
def test_an_empty_provider_list_is_refused(value):
    assert "ALLOWED_PROVIDERS" in refused(ALLOWED_PROVIDERS=value)


# ---------------------------------------------------------------- google
def test_google_needs_a_project_id(key_file):
    for project in ("", "  "):
        assert "GOOGLE_PROJECT_ID" in refused(**google_settings(key_file, GOOGLE_PROJECT_ID=project))


def test_google_needs_a_location(key_file):
    for location in ("", "   "):
        assert "GOOGLE_LOCATION" in refused(**google_settings(key_file, GOOGLE_LOCATION=location))


def test_google_needs_a_credentials_path(key_file):
    for path in ("", "  "):
        assert "GOOGLE_APPLICATION_CREDENTIALS" in refused(**google_settings(key_file, GOOGLE_APPLICATION_CREDENTIALS=path))


def test_the_credentials_path_must_be_a_file_not_a_missing_path_or_a_directory(tmp_path, key_file):
    for path in (tmp_path / "nope.json", tmp_path):
        assert "GOOGLE_APPLICATION_CREDENTIALS" in refused(**google_settings(key_file, GOOGLE_APPLICATION_CREDENTIALS=str(path)))


def test_the_credentials_message_never_contains_the_path(tmp_path, key_file):
    missing = str(tmp_path / "private-folder-name" / "key.json")
    assert "private-folder-name" not in refused(**google_settings(key_file, GOOGLE_APPLICATION_CREDENTIALS=missing))


def test_both_google_model_lists_empty_is_refused(key_file):
    message = refused(**google_settings(key_file, GOOGLE_TRANSLATION_MODELS="", GOOGLE_TRANSLITERATION_MODELS=""))
    assert "GOOGLE_TRANSLATION_MODELS" in message


def test_a_complete_google_configuration_is_accepted(key_file):
    settings = build(**google_settings(key_file))
    assert settings.allowed_providers == ("bhashini", "google")


def test_google_is_not_checked_when_google_is_not_allowed():
    assert build(GOOGLE_PROJECT_ID="", GOOGLE_LOCATION="", GOOGLE_APPLICATION_CREDENTIALS="/nowhere").allowed_providers == ("bhashini",)


# ---------------------------------------------------------------- defaults
@pytest.mark.parametrize("task", ["TRANSLATION", "TRANSLITERATION", "DETECTION"])
def test_a_default_provider_without_a_model_is_refused_and_so_is_a_model_without_a_provider(task):
    assert f"DEFAULT_{task}_PROVIDER" in refused(**{f"DEFAULT_{task}_PROVIDER": "bhashini"})
    assert f"DEFAULT_{task}_MODEL" in refused(**{f"DEFAULT_{task}_MODEL": "m1"})


def test_a_default_model_must_be_in_the_allow_list_of_that_task():
    assert "DEFAULT_TRANSLATION_MODEL" in refused(DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL="not-a-model")
    assert "DEFAULT_TRANSLITERATION_MODEL" in refused(
        DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL="not-a-model")


def test_a_translation_model_is_not_a_valid_transliteration_default():
    assert "DEFAULT_TRANSLITERATION_MODEL" in refused(
        DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL="bhashini/bodhan/Indic-trans-v4")


@pytest.mark.parametrize("task", ["TRANSLATION", "TRANSLITERATION"])
def test_a_default_provider_must_be_an_allowed_provider(task, key_file):
    overrides = {f"DEFAULT_{task}_PROVIDER": "google", f"DEFAULT_{task}_MODEL": "general/nmt"}
    assert f"DEFAULT_{task}_PROVIDER" in refused(**overrides)
    # the same defaults are fine once google is allowed
    build(**google_settings(key_file, GOOGLE_TRANSLITERATION_MODELS="general/nmt", **overrides))


def test_valid_defaults_are_returned_by_default_for():
    settings = build(DEFAULT_TRANSLATION_PROVIDER=" bhashini ", DEFAULT_TRANSLATION_MODEL=" bhashini/bodhan/Indic-trans-v4 ")
    assert settings.default_for("translation") == ("bhashini", "bhashini/bodhan/Indic-trans-v4")
    assert settings.default_for("transliteration") is None


# ---------------------------------------------------------------- detection settings
def test_the_detection_models_have_documented_defaults_with_the_recommended_one_first_the_iiit_h_model():
    settings = build()
    assert settings.bhashini_detection_models == (
        "bhashini/iiiith/indic-lang-detection-all", "bhashini/indic-lang-detection-all", "bhashini/indic/tld")
    assert settings.google_detection_models == ("language-detection/default",)
    assert settings.default_for("detection") is None


def test_the_detection_models_are_read_from_the_environment_style_settings_and_parsed_like_the_other_lists():
    settings = build(BHASHINI_DETECTION_MODELS=" a/one, b/two ,a/one,,", GOOGLE_DETECTION_MODELS="g/one , g/two")
    assert settings.bhashini_detection_models == ("a/one", "b/two")
    assert settings.google_detection_models == ("g/one", "g/two")
    assert build(BHASHINI_DETECTION_MODELS="").bhashini_detection_models == ()      # an empty list switches detection off


def test_models_for_knows_the_detection_task_of_each_provider():
    settings = build(BHASHINI_DETECTION_MODELS="a/one", GOOGLE_DETECTION_MODELS="g/one")
    assert settings.models_for("bhashini", "detection") == ("a/one",)
    assert settings.models_for("google", "detection") == ("g/one",)
    assert settings.models_for("bhashini", "translation") == settings.bhashini_translation_models
    assert settings.models_for("unknown", "detection") == ()
    assert settings.models_for("bhashini", "nonsense") == ()


def test_the_detection_default_is_returned_trimmed_and_does_not_touch_the_other_defaults():
    settings = build(DEFAULT_DETECTION_PROVIDER=" bhashini ", DEFAULT_DETECTION_MODEL=" bhashini/indic-lang-detection-all ")
    assert settings.default_for("detection") == ("bhashini", "bhashini/indic-lang-detection-all")
    assert settings.default_for("translation") is None and settings.default_for("transliteration") is None


def test_a_detection_default_must_be_a_detection_model_of_the_provider():
    assert "DEFAULT_DETECTION_MODEL" in refused(DEFAULT_DETECTION_PROVIDER="bhashini", DEFAULT_DETECTION_MODEL="not-a-model")
    # a translation model is not a detection model
    assert "DEFAULT_DETECTION_MODEL" in refused(
        DEFAULT_DETECTION_PROVIDER="bhashini", DEFAULT_DETECTION_MODEL="bhashini/bodhan/Indic-trans-v4")
    # the list can be narrowed, and then the old default is refused
    assert "DEFAULT_DETECTION_MODEL" in refused(
        BHASHINI_DETECTION_MODELS="bhashini/indic/tld", DEFAULT_DETECTION_PROVIDER="bhashini",
        DEFAULT_DETECTION_MODEL="bhashini/indic-lang-detection-all")
    build(BHASHINI_DETECTION_MODELS="bhashini/indic/tld", DEFAULT_DETECTION_PROVIDER="bhashini",
          DEFAULT_DETECTION_MODEL="bhashini/indic/tld")


def test_a_detection_default_must_name_an_allowed_provider_and_is_fine_once_it_is_allowed(key_file):
    overrides = {"DEFAULT_DETECTION_PROVIDER": "google", "DEFAULT_DETECTION_MODEL": "language-detection/default"}
    message = refused(**overrides)
    assert "DEFAULT_DETECTION_PROVIDER" in message and "ALLOWED_PROVIDERS" in message
    assert build(**google_settings(key_file, **overrides)).default_for("detection") == ("google", "language-detection/default")


def test_the_google_detection_default_must_be_in_the_google_detection_list(key_file):
    message = refused(**google_settings(key_file, DEFAULT_DETECTION_PROVIDER="google", DEFAULT_DETECTION_MODEL="language-detection/v2"))
    assert "DEFAULT_DETECTION_MODEL" in message
    build(**google_settings(key_file, GOOGLE_DETECTION_MODELS="language-detection/v2", DEFAULT_DETECTION_PROVIDER="google",
                            DEFAULT_DETECTION_MODEL="language-detection/v2"))


def test_empty_detection_model_lists_do_not_stop_a_deployment_that_has_translation_models(key_file):
    assert build(BHASHINI_DETECTION_MODELS="").allowed_providers == ("bhashini",)
    assert build(**google_settings(key_file, GOOGLE_DETECTION_MODELS="")).allowed_providers == ("bhashini", "google")


# ---------------------------------------------------------------- helpers and secrets
def test_split_list_trims_drops_empties_removes_duplicates_and_keeps_order():
    assert split_list("a,b,a, ,c") == ("a", "b", "c")
    assert split_list("") == () and split_list(" , ,") == ()


def test_variable_names_are_case_sensitive(monkeypatch):
    for name in ("DATABASE_URL", "database_url"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("database_url", BASE["DATABASE_URL"])
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, BHASHINI_TOKEN="x")
    assert "DATABASE_URL" in str(caught.value)


def test_the_environment_is_read_by_the_exact_name(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", BASE["DATABASE_URL"])
    monkeypatch.setenv("BHASHINI_TOKEN", "from-env")
    assert Settings(_env_file=None).BHASHINI_TOKEN.get_secret_value() == "from-env"


@pytest.mark.parametrize("overrides", [
    {"MAX_TEXT_CHARS": 0},
    {"ENV": "prod", "LOG_PAYLOADS": True},
    {"BHASHINI_URL": "http://x"},
    {"ALLOWED_PROVIDERS": "bhashini,foo"},
    {"DATABASE_POOL_MIN_SIZE": 5, "DATABASE_POOL_MAX_SIZE": 2},
])
def test_a_failing_configuration_never_prints_the_token(overrides):
    marker = "secret-token-value"
    message = refused(BHASHINI_TOKEN=marker, **overrides)
    assert marker not in message


def test_the_token_is_not_in_the_repr_of_valid_settings():
    assert "secret-token-value" not in repr(build(BHASHINI_TOKEN="secret-token-value"))


@pytest.mark.parametrize("task", ["TRANSLATION", "TRANSLITERATION", "DETECTION"])
def test_a_default_that_is_refused_does_not_echo_its_value(task):
    """The message names the variable and the reason; the supplied provider or model never appears in it."""
    message = refused(**{f"DEFAULT_{task}_PROVIDER": "bhashini", f"DEFAULT_{task}_MODEL": "secret-looking-model-name"})
    assert f"DEFAULT_{task}_MODEL" in message and "secret-looking-model-name" not in message
    message = refused(**{f"DEFAULT_{task}_PROVIDER": "not-enabled-provider-name", f"DEFAULT_{task}_MODEL": "m"})
    assert f"DEFAULT_{task}_PROVIDER" in message and "not-enabled-provider-name" not in message
