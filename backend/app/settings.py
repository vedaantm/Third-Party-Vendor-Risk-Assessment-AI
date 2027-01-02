# backend/app/settings.py

"""
Application configuration — the one place the backend reads its environment.

Values come from real environment variables first, then backend/.env.
(Previously app/db/database.py loaded .env with override=True, so .env beat
the real environment; that is how a test once ended up pointing at the real
ChromaDB.) Every variable is documented in backend/.env.example.

Missing required values fail at import with a message naming each one,
rather than a KeyError deep inside the first request that needs it.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import AliasChoices, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[1]
LOCAL_MODEL = "local"  # the LLM gateway's model group for the Ollama model


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",   # relative to the code, not the cwd
        env_file_encoding="utf-8",
        extra="ignore",                  # .env may hold unrelated keys (e.g. PYTHONPATH)
        populate_by_name=True,           # fields with a legacy env name still take their own
    )

    # ── Required ──────────────────────────────────────────
    groq_api_key: SecretStr
    # The app connects as vendoriq_app, which row-level security holds to
    # one org per transaction (ADR 0012); the API refuses to start as a
    # role that would skip it.
    database_url: SecretStr = Field(description="SQLAlchemy URL, e.g. postgresql+asyncpg://…")

    # ── Optional ──────────────────────────────────────────
    # Migrations run as the tables' owner, a different role from the app's
    # (ADR 0012). Unset or blank: Alembic uses DATABASE_URL.
    migration_database_url: SecretStr | None = None
    # TLS to Postgres: Supabase requires it; the local docker-compose
    # Postgres has no certificate, so the stack sets DATABASE_SSL=disable.
    database_ssl: Literal["require", "disable"] = "require"
    # Postgres connections per process (ADR 0051): at most pool + overflow.
    # A worker raises its pool to worker_max_activities, one per running
    # step. Every process's maximum, added up, must stay under the
    # server's max_connections (docker-compose sets 200; docs/scaling.md).
    database_pool_size: int = Field(default=5, gt=0)
    database_max_overflow: int = Field(default=10, ge=0)
    # Steps one worker runs at once: five agents of one evaluation, or parts
    # of several. The rate limiter, not this, keeps model requests in bounds.
    worker_max_activities: int = Field(default=10, gt=0)
    # Logging: one JSON object per line by default; "console" is easier to
    # read during local development.
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["json", "console"] = "json"
    # Agents' scoring call uses a JSON schema (structured output); false
    # falls back to the plain-text call, for eval comparisons.
    agent_structured_output: bool = True
    # When the primary model's daily limit is used up, agents run on these
    # models instead, in order (comma-separated), and the evaluation is
    # marked for human review (ADR 0019, 0021). Blank: no fallback.
    # AGENT_FALLBACK_MODEL (one model, before ADR 0021) is still read, so a
    # deployment that blanked it to turn fallback off keeps it off.
    agent_fallback_models: str = Field(
        default="openai/gpt-oss-20b",
        validation_alias=AliasChoices("agent_fallback_models", "agent_fallback_model"),
    )
    # The same for the certification judge (ADR 0020, 0021)
    cert_judge_fallback_models: str = "qwen/qwen3.8-27b"
    redis_url: str = "redis://localhost:6379"
    # Self-hosted SearXNG for certification discovery's web search
    # (ADR 0020); docker-compose sets http://searxng:8080. Unset: the DDGS
    # library is used instead.
    searxng_url: str | None = None
    # Llama Prompt Guard 2 over outside text (ADR 0046). "on": a passage
    # scored at or above the threshold is dropped and the evaluation goes to
    # REVIEW; a model that can't load forces REVIEW too. "off" skips the
    # check (development only; every result records it).
    prompt_guard: Literal["on", "off"] = "on"
    prompt_guard_dir: str = "./models/prompt-guard-2-86m"  # make prompt-guard writes it
    prompt_guard_threshold: float = Field(default=0.5, gt=0, lt=1)
    # Presidio over uploaded documents before the model reads them (ADR 0048):
    # people's names, email addresses and phone numbers become placeholders
    pii_redaction: Literal["on", "off"] = "on"
    # Cost limits (ADR 0048): pages requested per vendor in one certification
    # discovery (9 trust-page probes + 6 linked + 6 search results today), and
    # the deadline for library calls without their own timeout (yfinance)
    max_pages_per_vendor: int = Field(default=21, ge=1)
    external_call_timeout: float = Field(default=20.0, gt=0)
    # ── Evaluation workflows (ADR 0049) ───────────────────
    # "temporal": POST /evaluate starts EvaluateVendorWorkflow on the
    # Temporal server and a worker (python -m app.workflows.worker) runs
    # it; a restart resumes it from its last finished step. "inline": the
    # same steps run in the API process (tests, and a laptop without
    # Temporal); a restart loses the job.
    workflow_engine: Literal["temporal", "inline"] = "temporal"
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    # The lanes' task queues are "<this>-interactive", "-bulk" and
    # "-monitoring" (workflows/lanes.py)
    temporal_task_queue: str = "evaluations"
    # Evaluations one org runs at once in each lane; the rest wait their
    # turn without holding a worker (ADR 0050)
    org_max_running_evaluations: int = Field(default=3, gt=0)
    # ── Model rate limiting (ADR 0049) ────────────────────
    # Every live model request waits for tokens: per model, requests and
    # tokens a minute (the token figure is replaced by the provider's own
    # x-ratelimit-limit-tokens once seen), and per org, requests a minute.
    llm_rate_limit: bool = True
    llm_requests_per_minute: int = Field(default=30, gt=0)
    llm_tokens_per_minute: int = Field(default=8000, gt=0)
    llm_org_requests_per_minute: int = Field(default=20, gt=0)
    # A request that would wait longer goes anyway; the provider's 429 and
    # Retry-After then decide (agents/retry.py)
    llm_max_wait_seconds: float = Field(default=180.0, gt=0)
    # Share of each provider bucket a bulk or monitoring request must leave
    # free, so interactive evaluations always find room (ADR 0050)
    llm_interactive_reserve: float = Field(default=0.3, ge=0, lt=1)
    # ── LLM gateway (ADR 0049) ────────────────────────────
    # The LiteLLM proxy (docker-compose service litellm). Set, every model
    # request goes to it, never to Groq directly; it holds the provider
    # key, the fallback to the local Ollama model, the Redis response cache
    # and this key's budget. Unset: requests go to Groq with GROQ_API_KEY
    # (tests, and a laptop without the gateway).
    llm_gateway_url: str | None = None
    llm_gateway_key: SecretStr | None = None
    # ── Shared intelligence cache (ADR 0050) ──────────────
    # Public vendor facts in Redis, shared by every org: financials for a
    # day; sanctions and news for an hour, since a new designation or
    # breach should reach the next evaluation quickly
    intel_cache: bool = True
    intel_cache_financials_ttl_seconds: int = Field(default=24 * 60 * 60, gt=0)
    intel_cache_compliance_ttl_seconds: int = Field(default=60 * 60, gt=0)
    # Comma-separated; parsed by main_api._cors_origins (blank → default origin)
    cors_allow_origins: str | None = None
    # ISO date/datetime; parsed by routes._parse_cert_cache_valid_after
    cert_cache_valid_after: str | None = None
    # OpenTelemetry (app/telemetry.py): off unless enabled; the endpoint is
    # an OTLP/HTTP collector, e.g. the grafana/otel-lgtm container.
    otel_enabled: bool = False
    otel_exporter_otlp_endpoint: str = "http://localhost:4318"
    otel_service_name: str = "vendoriq-backend"
    otel_environment: str = "local"

    # ── Vendor document onboarding (ADR 0005) ─────────────
    # Where uploaded files are kept (app/services/storage.py, ADR 0050):
    # "local", a folder on this machine (one API process, tests), or
    # "s3", an S3-compatible bucket every API process and worker shares
    # (docker-compose: SeaweedFS; in production any S3 service).
    document_storage: Literal["local", "s3"] = "local"
    document_storage_dir: str = "./document_storage"
    s3_endpoint_url: str | None = None  # unset: AWS S3 itself
    s3_bucket: str = "vendoriq-documents"
    s3_region: str = "us-east-1"
    s3_access_key_id: str | None = None
    s3_secret_access_key: SecretStr | None = None
    # Largest accepted upload, in bytes (default 25 MiB).
    max_upload_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    # Where the vendor's browser sends a direct (presigned) upload
    # (ADR 0052): the bucket as the browser reaches it, when that isn't
    # S3_ENDPOINT_URL (the backend container reaches SeaweedFS at
    # http://seaweedfs:8333, a browser at http://localhost:8333). Unset:
    # S3_ENDPOINT_URL. Only with DOCUMENT_STORAGE=s3.
    s3_public_endpoint_url: str | None = None
    # How long a presigned upload form stays valid, in seconds.
    direct_upload_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    # Every uploaded file is scanned for malware before it is kept
    # (app/services/malware.py, ADR 0052): "clamav" sends it to clamd;
    # "off" skips the scan (tests, and a machine with no clamd). A scan
    # that can't run refuses the upload (503), never lets it through.
    malware_scan: Literal["clamav", "off"] = "clamav"
    clamd_host: str = "localhost"
    clamd_port: int = Field(default=3310, gt=0, lt=65536)
    clamd_timeout_seconds: float = Field(default=60.0, gt=0)
    # How long a vendor invite link works when the client doesn't choose,
    # in hours (default 7 days).
    invite_ttl_hours: int = Field(default=7 * 24, gt=0)
    # A document parse (text, LLM extraction, checks) is stopped and
    # recorded as failed after this many seconds.
    parse_timeout_seconds: int = Field(default=300, gt=0)
    # Only the backfill value: the org of rows written before sign-in
    # existed, for the tenant migrations that follow. A request's org comes
    # from its verified token (app/auth.py), never from this setting or a
    # request body.
    default_org_id: UUID = UUID("00000000-0000-0000-0000-000000000001")
    # The engagement and vendor portal routes (app/api/engagements.py) are
    # registered only when this is true; off by default.
    enable_vendor_portal: bool = False

    # ── Permissions: OpenFGA (ADR 0013) ───────────────────
    # The OpenFGA HTTP API. docker-compose.yml points the backend container
    # at http://openfga:8080; from this machine it is 127.0.0.1:8082.
    openfga_api_url: str = "http://localhost:8082"
    # Found, or created, by name at startup; it holds the model.
    openfga_store_name: str = "vendoriq"
    # OpenFGA's preshared key (OPENFGA_AUTHN_PRESHARED_KEYS); unset: no auth
    openfga_api_token: SecretStr | None = None
    # A check that takes longer fails closed (503).
    openfga_timeout_seconds: float = Field(default=2.0, gt=0)

    # ── Decisions: separation of duties (ADR 0014) ────────
    # Approving or rejecting needs a sign-in (password and TOTP) at most this
    # many seconds ago: the token's auth_time. Older: 401, and the frontend
    # asks the user to sign in again.
    step_up_max_age_seconds: int = Field(default=300, gt=0)

    # Per-org limits (ADR 0017): evaluations started per hour (a token
    # bucket), and model tokens used per UTC day
    evaluations_per_hour: int = Field(default=20, gt=0)
    llm_tokens_per_day: int = Field(default=2_000_000, gt=0)

    # ── Sign-in: OpenID Connect access tokens (ADR 0008) ──
    # Defaults are the local Keycloak realm (ADR 0006). Tokens must carry
    # exactly this iss and include this aud. The JWKS URL may name another
    # host than the issuer: the backend container reaches Keycloak at
    # http://keycloak:8080 while tokens say http://localhost:8080.
    oidc_issuer: str = "http://localhost:8080/realms/vendoriq"
    oidc_audience: str = "vendoriq-api"
    oidc_jwks_url: str = (
        "http://localhost:8080/realms/vendoriq/protocol/openid-connect/certs"
    )

    # ── Vendor contacts: Keycloak's admin API (ADR 0052) ──
    # A confidential client with a service account (realm-management
    # manage-users and view-users only) makes a vendor contact's user and
    # sends the set-password email. Unset secret: inviting a contact by
    # email is off (503); invite links keep working.
    keycloak_admin_url: str = "http://localhost:8080"
    keycloak_realm: str = "vendoriq"
    keycloak_admin_client_id: str = "vendoriq-admin"
    keycloak_admin_client_secret: SecretStr | None = None
    # The client the set-password email sends the contact back to
    keycloak_contact_client_id: str = "vendoriq-web"
    keycloak_timeout_seconds: float = Field(default=5.0, gt=0)

    # "local" (the gateway's Ollama model, ADR 0049) exists only behind the
    # gateway: without one it is left out of the chains, never sent to Groq
    @property
    def agent_fallback_chain(self) -> tuple[str, ...]:
        return self._reachable(_models(self.agent_fallback_models))

    @property
    def cert_judge_fallback_chain(self) -> tuple[str, ...]:
        return self._reachable(_models(self.cert_judge_fallback_models))

    def _reachable(self, models: tuple[str, ...]) -> tuple[str, ...]:
        if self.llm_gateway_url:
            return models
        return tuple(m for m in models if m != LOCAL_MODEL)

    @field_validator("groq_api_key")
    @classmethod
    def _key_is_set(cls, value: SecretStr) -> SecretStr:
        # A blank key is sent as an empty Bearer header, and every model
        # call then fails as a connection error mid-evaluation
        if not value.get_secret_value().strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("migration_database_url", "openfga_api_token",
                     "searxng_url", "llm_gateway_url", "llm_gateway_key",
                     "s3_endpoint_url", "s3_access_key_id", "s3_secret_access_key",
                     "s3_public_endpoint_url", "keycloak_admin_client_secret",
                     mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        # .env.example ships these blank
        return None if isinstance(value, str) and not value.strip() else value


def _models(value: str) -> tuple[str, ...]:
    """ "a, b,,a" -> ("a", "b"): order kept, blanks and repeats dropped."""
    return tuple(dict.fromkeys(m.strip() for m in value.split(",") if m.strip()))


class SettingsError(RuntimeError):
    """Configuration is missing or invalid."""


def _describe(error: ValidationError) -> str:
    lines = []
    for item in error.errors():
        name = ".".join(str(p) for p in item["loc"]).upper()
        problem = ("is required but not set" if item["type"] == "missing"
                   else item["msg"].removeprefix("Value error, "))
        lines.append(f"  - {name} {problem}")
    return (
        "VendorIQ configuration is invalid:\n" + "\n".join(lines) +
        f"\nSet them in the environment or in {BACKEND_DIR / '.env'} "
        "(see backend/.env.example)."
    )


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as e:
        raise SettingsError(_describe(e)) from None


settings = get_settings()
