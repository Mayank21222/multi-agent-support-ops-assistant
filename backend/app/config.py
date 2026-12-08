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

    # --- Workflow guardrails ----------------------------------------------
    max_workflow_steps: int = Field(default=8, ge=2, le=50)
    max_clarifications: int = Field(default=1, ge=0, le=5)
    max_request_chars: int = Field(default=4000, ge=100, le=20000)

    # --- Storage -----------------------------------------------------------
    database_path: str = "var/support_ops.db"
    checkpoint_path: str = "var/checkpoints.db"
    checkpoint_backend: Literal["sqlite", "postgres"] = "sqlite"
    postgres_checkpoint_url: str = "postgresql://support:support@localhost:5432/support"

    # --- Queue -------------------------------------------------------------
    queue_backend: Literal["sqlite", "celery"] = "sqlite"
    queue_max_attempts: int = Field(default=3, ge=1, le=20)
    queue_backoff_base_seconds: float = Field(default=1.0, ge=0)
    queue_backoff_cap_seconds: float = Field(default=60.0, ge=0)
    queue_poll_interval_seconds: float = Field(default=0.5, gt=0)
    queue_start_worker: bool = True

    # --- Optional semantic memory -----------------------------------------
    enable_chroma: bool = False
    chroma_path: str = "var/chroma"
    chroma_collection: str = "support_case_facts"

    # --- Reports -----------------------------------------------------------
    reports_path: str = "reports"

    # --- Observability -----------------------------------------------------
    log_level: str = "INFO"
    log_json: bool = True

    # --- UI / API ----------------------------------------------------------
    api_base_url: str = "http://localhost:8000"
    api_key: str = ""
    api_keys: str = ""
    # Comma-separated browser origins allowed to call the API. The console is a
    # static SPA, so it is normally served from a different origin than the API
    # (Vercel static host, local Vite dev server, or a split deployment).
    cors_allow_origins: str = "*"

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
