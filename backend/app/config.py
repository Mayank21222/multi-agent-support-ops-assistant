"""Application configuration.

All settings are environment-driven (see ``.env.example``). Paths are resolved
relative to the backend directory so the service behaves the same from the
CLI, the API, and tests, whether it runs from the monorepo or a container.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # ``backend/.env`` for a self-contained service; the repository-root
        # ``.env`` is still read for existing local setups and wins when both
        # define the same value.
        env_file=(str(PROJECT_ROOT / ".env"), str(PROJECT_ROOT.parent / ".env")),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Multi-Agent Support & Operations Assistant"
    environment: str = "development"
    # True when running on a serverless platform (Vercel): storage is ephemeral
    # and requests have a hard duration limit, so long evaluations are refused.
    serverless: bool = False

    # --- LLM ---------------------------------------------------------------
    llm_provider: Literal["auto", "ollama", "gemini", "rulebased"] = "auto"
    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"
    ollama_timeout_seconds: float = Field(default=90.0, gt=0)

    # Optional free-tier Google Gemini. Empty key disables the provider.
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_base_url: str = "https://generativelanguage.googleapis.com"
    gemini_timeout_seconds: float = Field(default=90.0, gt=0)
    # Minimum spacing between Gemini calls. Keep 0 for interactive use; set
    # about 6 for a full evaluation to stay inside free-tier RPM quotas.
    gemini_min_interval_seconds: float = Field(default=0.0, ge=0, le=60)

    # --- Policy ------------------------------------------------------------
    # Illustrative application default, not a real business policy.
    refund_auto_approval_limit_inr: float = Field(default=100.0, ge=0)
    # Extra guardrails that a real refund policy needs. Keep them generous for
    # the synthetic demo, but enforce them in trusted Python rather than prompts.
    refund_window_days: int = Field(default=365, ge=0, le=3650)
    refund_daily_limit_inr: float = Field(default=5000.0, ge=0)
    refundable_invoice_statuses: str = "paid,partially_refunded"
    approval_ttl_hours: int = Field(default=72, ge=1, le=720)

    # --- Workflow guardrails ----------------------------------------------
    max_workflow_steps: int = Field(default=8, ge=2, le=50)
    max_clarifications: int = Field(default=2, ge=0, le=5)
    max_result_retries: int = Field(default=1, ge=0, le=3)
    max_request_chars: int = Field(default=4000, ge=100, le=20000)
    # Keep checkpoints and API responses bounded. Full history remains in the
    # event table; these caps only protect the hot workflow state.
    max_audit_items: int = Field(default=200, ge=20, le=2000)

    # --- Memory ------------------------------------------------------------
    # 0 disables expiry. The demo uses no expiry so saved preferences survive.
    memory_ttl_days: int = Field(default=0, ge=0, le=3650)
    memory_max_facts_per_user: int = Field(default=500, ge=10, le=100000)

    # --- Storage -----------------------------------------------------------
    database_path: str = "var/support_ops.db"
    checkpoint_path: str = "var/checkpoints.db"
    # Optional PostgreSQL ledger for approvals and idempotency across processes
    # (for example Vercel functions). Empty keeps the zero-config SQLite mode.
    shared_database_url: str = ""
    shared_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    # A claim older than this is treated as abandoned and can be retried.
    shared_claim_stale_seconds: int = Field(default=120, ge=5, le=3600)

    # --- Queue -------------------------------------------------------------
    queue_backend: Literal["sqlite", "celery"] = "sqlite"
    queue_max_attempts: int = Field(default=3, ge=1, le=20)
    queue_backoff_base_seconds: float = Field(default=1.0, ge=0)
    queue_backoff_cap_seconds: float = Field(default=60.0, ge=0)
    queue_poll_interval_seconds: float = Field(default=0.5, gt=0)
    queue_start_worker: bool = True
    # A claimed job holds a lease. If the process dies, another worker can
    # reclaim it after the lease expires instead of leaving it "running" forever.
    queue_lease_seconds: float = Field(default=300.0, ge=10)
    queue_handler_timeout_seconds: float = Field(default=240.0, ge=1)
    queue_shutdown_timeout_seconds: float = Field(default=10.0, ge=1)
    # Restrict the API to the handlers the deployment actually registers.
    queue_allowed_job_types: str = "demo_success,demo_flaky,demo_permanent_failure"

    # --- Optional semantic memory -----------------------------------------
    enable_chroma: bool = False
    chroma_path: str = "var/chroma"
    chroma_collection: str = "support_case_facts"

    # --- Reports -----------------------------------------------------------
    reports_path: str = "reports"

    # --- Observability -----------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = True
    metrics_enabled: bool = True

    # --- Accounts / sign-in ------------------------------------------------
    # In-app accounts need no external identity provider: a local password hash
    # plus a signed session token scoped to one synthetic customer profile.
    # Set ACCOUNT_SECRET to a long random value so sessions survive a restart;
    # without it a per-process secret is used and every restart signs everyone
    # out (annoying, never unsafe).
    accounts_enabled: bool = True
    account_secret: str = ""
    account_session_hours: int = Field(default=12, ge=1, le=720)

    # --- UI / API ----------------------------------------------------------
    # Optional shared keys. Use "key" for an admin key, or "key:role" where
    # role is admin/reviewer/operator. No key at all keeps the local demo open;
    # the identity headers then provide scoping, not authentication.
    api_key: str = ""
    api_keys: str = ""
    # Signs the short-lived approval recovery token used when a serverless
    # instance loses its SQLite file. Set a long random value outside the demo;
    # when API keys are configured they are used as the fallback secret.
    approval_token_secret: str = ""
    # Comma-separated browser origins allowed to call the API. Same-origin
    # Vercel deployments need no entry; the local Vite dev server is included.
    cors_allow_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    # Identity headers are trusted for scoping in demo mode and are replaced by
    # API-key identity whenever keys are configured.
    default_user_id: str = "cust_001"
    allow_identity_headers: bool = True
    rate_limit_per_minute: int = Field(default=180, ge=0)
    max_request_bytes: int = Field(default=1_000_000, ge=10_000)

    # --- Consistency -------------------------------------------------------
    # Reconcile orphaned approvals/refunds and stale jobs at startup and on
    # demand. Safe to run repeatedly; every action is idempotent.
    reconcile_on_startup: bool = True

    # --- LLM output --------------------------------------------------------
    llm_seed: int = 0
    ollama_num_predict: int = Field(default=600, ge=64, le=8192)
    gemini_max_output_tokens: int = Field(default=1024, ge=64, le=8192)

    # ------------------------------------------------------------------
    @field_validator("ollama_base_url", "gemini_base_url")
    @classmethod
    def _trim_base_url(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("gemini_api_key")
    @classmethod
    def _trim_api_key(cls, value: str) -> str:
        return value.strip()

    def resolve_path(self, value: str | Path) -> Path:
        path = Path(value)
        return path if path.is_absolute() else (PROJECT_ROOT / path)

    @property
    def database_file(self) -> Path:
        return self.resolve_path(self.database_path)

    @property
    def checkpoint_file(self) -> Path:
        return self.resolve_path(self.checkpoint_path)

    @property
    def chroma_dir(self) -> Path:
        return self.resolve_path(self.chroma_path)

    @property
    def reports_dir(self) -> Path:
        return self.resolve_path(self.reports_path)

    @property
    def refundable_statuses(self) -> set[str]:
        return {item.strip().lower() for item in self.refundable_invoice_statuses.split(",") if item.strip()}

    @property
    def allowed_job_types(self) -> set[str]:
        return {item.strip() for item in self.queue_allowed_job_types.split(",") if item.strip()}

    def ensure_directories(self) -> None:
        for path in (self.database_file, self.checkpoint_file):
            path.parent.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        if self.enable_chroma:
            self.chroma_dir.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_directories()
    return settings
