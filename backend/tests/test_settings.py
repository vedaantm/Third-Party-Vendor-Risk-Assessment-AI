"""
app/settings.py: fail-fast configuration, environment-over-.env precedence,
secret handling, and the guarantee that tests never read your real .env.
"""

import pytest
from conftest import TEST_ENV
from pydantic import SecretStr

from app import settings as settings_module
from app.settings import Settings, SettingsError, get_settings, settings

FIELDS = set(Settings.model_fields)
ENV_NAMES = {f.upper() for f in FIELDS}
LEGACY_ENV_NAMES = {"AGENT_FALLBACK_MODEL"}  # still read; TEST_ENV's new names outrank it


@pytest.fixture
def clean_env(monkeypatch):
    """No Settings variables in the environment."""
    for name in ENV_NAMES | LEGACY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def make_env_file(tmp_path, **values):
    path = tmp_path / ".env"
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    return path


# ── Fail fast ─────────────────────────────────────────────

def test_missing_required_values_fail_with_a_message_naming_them(clean_env, monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)   # ignore backend/.env
    with pytest.raises(SettingsError) as err:
        get_settings.__wrapped__()
    message = str(err.value)
    assert "GROQ_API_KEY is required but not set" in message
    assert "DATABASE_URL is required but not set" in message
    assert ".env.example" in message


def test_one_missing_value_is_reported_alone(clean_env, monkeypatch):
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("GROQ_API_KEY", "k")
    with pytest.raises(SettingsError) as err:
        get_settings.__wrapped__()
    assert "DATABASE_URL" in str(err.value)
    assert "GROQ_API_KEY" not in str(err.value)


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_groq_key_fails_at_startup(clean_env, monkeypatch, blank):
    """.env.example ships GROQ_API_KEY= blank: refuse it, don't fail every evaluation."""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setenv("GROQ_API_KEY", blank)
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    with pytest.raises(SettingsError, match="GROQ_API_KEY must not be blank"):
        get_settings.__wrapped__()


# ── Sources and precedence ────────────────────────────────

def test_real_environment_beats_env_file(clean_env, monkeypatch, tmp_path):
    env_file = make_env_file(tmp_path, GROQ_API_KEY="from-file", DATABASE_URL="sqlite://file")
    monkeypatch.setenv("GROQ_API_KEY", "from-environment")
    s = Settings(_env_file=env_file)
    assert s.groq_api_key.get_secret_value() == "from-environment"
    assert s.database_url.get_secret_value() == "sqlite://file"   # falls back to the file


def test_env_file_is_used_when_environment_is_empty(clean_env, tmp_path):
    env_file = make_env_file(tmp_path, GROQ_API_KEY="g", DATABASE_URL="d", REDIS_URL="redis://cache:6379",
                             CORS_ALLOW_ORIGINS="https://a.example,https://b.example")
    s = Settings(_env_file=env_file)
    assert s.redis_url == "redis://cache:6379"
    assert s.cors_allow_origins == "https://a.example,https://b.example"


def test_defaults_and_unrelated_keys_are_ignored(clean_env, tmp_path):
    env_file = make_env_file(tmp_path, GROQ_API_KEY="g", DATABASE_URL="d", PYTHONPATH=".", SOMETHING_ELSE="x")
    s = Settings(_env_file=env_file)
    assert s.redis_url == "redis://localhost:6379"
    assert s.chroma_path == "./chroma_db"
    assert s.cors_allow_origins is None
    assert s.cert_cache_valid_after is None
    assert s.csa_star_api_key is None
    assert s.document_storage_dir == "./document_storage"
    assert s.max_upload_bytes == 25 * 1024 * 1024
    assert s.invite_ttl_hours == 7 * 24
    assert s.parse_timeout_seconds == 300
    assert str(s.default_org_id) == "00000000-0000-0000-0000-000000000001"


# ── Vendor document onboarding settings ───────────────────

def test_onboarding_settings_are_read_from_the_env_file(clean_env, tmp_path):
    env_file = make_env_file(tmp_path, GROQ_API_KEY="g", DATABASE_URL="d", DOCUMENT_STORAGE_DIR="/srv/docs",
                             MAX_UPLOAD_BYTES="1000", INVITE_TTL_HOURS="2",
                             DEFAULT_ORG_ID="11111111-2222-3333-4444-555555555555")
    s = Settings(_env_file=env_file)
    assert s.document_storage_dir == "/srv/docs"
    assert (s.max_upload_bytes, s.invite_ttl_hours) == (1000, 2)
    assert str(s.default_org_id) == "11111111-2222-3333-4444-555555555555"


@pytest.mark.parametrize("name, value", [
    ("MAX_UPLOAD_BYTES", "0"),
    ("INVITE_TTL_HOURS", "-1"),
    ("DEFAULT_ORG_ID", "not-a-uuid"),
])
def test_onboarding_settings_reject_invalid_values(clean_env, tmp_path, name, value):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        Settings(_env_file=make_env_file(tmp_path, GROQ_API_KEY="g", DATABASE_URL="d", **{name: value}))


def test_env_file_is_located_relative_to_the_code_not_the_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert Settings.model_config["env_file"] == settings_module.BACKEND_DIR / ".env"
    assert settings_module.BACKEND_DIR.name == "backend"


# ── Secrets ───────────────────────────────────────────────

def test_secrets_never_appear_in_repr_or_str(clean_env):
    s = Settings(_env_file=None, groq_api_key="gsk_live_secret", database_url="postgresql://u:pw@h/db",
                 csa_star_api_key="csa-secret")
    for text in (repr(s), str(s), str(s.model_dump())):
        assert "gsk_live_secret" not in text
        assert "pw@h" not in text
        assert "csa-secret" not in text
    assert s.groq_api_key.get_secret_value() == "gsk_live_secret"


def test_groq_client_receives_the_key_from_settings(monkeypatch):
    from app.llm.config import get_llm
    monkeypatch.setattr(settings, "groq_api_key", SecretStr("gsk_from_settings"))
    llm = get_llm(max_tokens=10)
    assert llm.groq_api_key.get_secret_value() == "gsk_from_settings"


# ── Tests never see your real .env ────────────────────────

def test_conftest_overrides_every_setting():
    # A new Settings field must be added to conftest.TEST_ENV, or its value
    # would silently come from backend/.env during tests.
    assert set(TEST_ENV) == ENV_NAMES


def test_test_process_uses_test_values_only():
    assert settings.database_url.get_secret_value() == TEST_ENV["DATABASE_URL"]
    assert settings.groq_api_key.get_secret_value() == TEST_ENV["GROQ_API_KEY"]
    assert settings.chroma_path == TEST_ENV["CHROMA_PATH"]
    assert settings.redis_url == TEST_ENV["REDIS_URL"]
    assert settings.document_storage_dir == TEST_ENV["DOCUMENT_STORAGE_DIR"]
    assert str(settings.default_org_id) == TEST_ENV["DEFAULT_ORG_ID"]



# ── DATABASE_SSL and build_engine ─────────────────────────

def test_database_ssl_defaults_to_require_and_accepts_disable(clean_env, tmp_path):
    base = {"GROQ_API_KEY": "g", "DATABASE_URL": "d"}
    assert Settings(_env_file=make_env_file(tmp_path, **base)).database_ssl == "require"
    assert Settings(_env_file=make_env_file(tmp_path, **base, DATABASE_SSL="disable")).database_ssl == "disable"


def test_database_ssl_rejects_other_values(clean_env, tmp_path):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        Settings(_env_file=make_env_file(tmp_path, GROQ_API_KEY="g", DATABASE_URL="d", DATABASE_SSL="yes"))


@pytest.fixture
def engine_calls(monkeypatch):
    from app.db import database
    calls = []
    monkeypatch.setattr(database, "create_async_engine", lambda url, **kw: calls.append((url, kw)) or object())
    return database, calls


PG = "postgresql+asyncpg://u:p@db.example:6543/postgres"


@pytest.mark.parametrize("setting, override, expect_ssl", [
    ("require", None, True),        # Supabase: the default
    ("disable", None, False),       # local docker-compose Postgres
    ("require", "disable", False),  # explicit override, e.g. alembic -x ssl=disable
    ("disable", "require", True),
])
def test_build_engine_ssl(engine_calls, monkeypatch, setting, override, expect_ssl):
    database, calls = engine_calls
    monkeypatch.setattr(settings, "database_ssl", setting)
    database.build_engine(PG + "?ssl=require", ssl=override)
    url, kwargs = calls[0]
    assert url == PG                                   # ?ssl=require is stripped either way
    assert kwargs["connect_args"]["statement_cache_size"] == 0
    assert (kwargs["connect_args"].get("ssl") == "require") is expect_ssl


def test_build_engine_leaves_non_postgres_urls_alone(engine_calls):
    database, calls = engine_calls
    database.build_engine("sqlite+aiosqlite:///x.db")
    assert "connect_args" not in calls[0][1]


# ── Fallback chains (ADR 0019, 0021) ──────────────────────

@pytest.mark.parametrize("value, expected", [
    (None, ("openai/gpt-oss-20b",)),   # unset: the default
    ("", ()),                          # blank: no fallback
    ("  ", ()),
    ("openai/gpt-oss-20b, qwen/qwen3.8-27b", ("openai/gpt-oss-20b", "qwen/qwen3.8-27b")),
    ("a,,b, a ,", ("a", "b")),         # order kept; blanks and repeats dropped
])
def test_agent_fallback_chain(clean_env, tmp_path, value, expected):
    values = {"GROQ_API_KEY": "g", "DATABASE_URL": "d"}
    if value is not None:
        values["AGENT_FALLBACK_MODELS"] = value
    assert Settings(_env_file=make_env_file(tmp_path, **values)).agent_fallback_chain == expected


@pytest.mark.parametrize("values, expected", [
    ({"AGENT_FALLBACK_MODEL": ""}, ()),                   # turned off before ADR 0021: stays off
    ({"AGENT_FALLBACK_MODEL": "x"}, ("x",)),
    ({"AGENT_FALLBACK_MODEL": "x", "AGENT_FALLBACK_MODELS": "y"}, ("y",)),  # new name wins
])
def test_legacy_agent_fallback_model_is_still_read(clean_env, tmp_path, values, expected):
    env = make_env_file(tmp_path, GROQ_API_KEY="g", DATABASE_URL="d", **values)
    assert Settings(_env_file=env).agent_fallback_chain == expected


@pytest.mark.parametrize("value, expected", [
    (None, ("qwen/qwen3.8-27b",)),     # unset: the default
    ("", ()),
    ("qwen/qwen3.8-27b, openai/gpt-oss-120b", ("qwen/qwen3.8-27b", "openai/gpt-oss-120b")),
])
def test_cert_judge_fallback_chain(clean_env, tmp_path, value, expected):
    values = {"GROQ_API_KEY": "g", "DATABASE_URL": "d"}
    if value is not None:
        values["CERT_JUDGE_FALLBACK_MODELS"] = value
    assert Settings(_env_file=make_env_file(tmp_path, **values)).cert_judge_fallback_chain == expected


def test_every_shipped_chain_model_has_a_profile(clean_env):
    """A chain model without a profile could be sent values it rejects (ADR 0021)."""
    from app.llm.config import MODEL_PROFILES, PRIMARY_MODEL
    from app.services.certs.judge import JUDGE_MODEL

    shipped = Settings(_env_file=None, groq_api_key="g", database_url="d")
    chain = {PRIMARY_MODEL, JUDGE_MODEL, *shipped.agent_fallback_chain,
             *shipped.cert_judge_fallback_chain}
    assert chain <= set(MODEL_PROFILES)


@pytest.mark.parametrize("value, expected", [
    (None, None), ("", None), ("  ", None), ("http://searxng:8080", "http://searxng:8080"),
])
def test_searxng_url_blank_means_unset(clean_env, tmp_path, value, expected):
    values = {"GROQ_API_KEY": "g", "DATABASE_URL": "d"}
    if value is not None:
        values["SEARXNG_URL"] = value
    assert Settings(_env_file=make_env_file(tmp_path, **values)).searxng_url == expected


# ── MIGRATION_DATABASE_URL (ADR 0012) ─────────────────────

@pytest.mark.parametrize("value, expected", [
    ("", None),   # .env.example ships it blank
    ("  ", None),
    ("postgresql+asyncpg://o:p@h/d", "postgresql+asyncpg://o:p@h/d"),
])
def test_migration_database_url_blank_means_unset(clean_env, tmp_path, value, expected):
    env_file = make_env_file(tmp_path, GROQ_API_KEY="g", DATABASE_URL="d", MIGRATION_DATABASE_URL=value)
    url = Settings(_env_file=env_file).migration_database_url
    assert (url.get_secret_value() if url else None) == expected
