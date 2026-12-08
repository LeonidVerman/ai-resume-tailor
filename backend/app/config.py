"""
backend/app/config.py

Application settings loaded from environment variables.
All settings have safe defaults so the backend starts locally without setup.
"""

import json
import re
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Root pyproject.toml: bumped by the release procedure (#110) and copied into
# the backend Docker image at /app/pyproject.toml.
_ROOT_PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _project_version(path: Path = _ROOT_PYPROJECT, default: str = "dev") -> str:
    """Return the ``version`` from the root pyproject.toml, or ``default``.

    Read from the file rather than ``importlib.metadata`` because pip
    normalises our ``0.9.0.2.BETA`` style versions to ``0.9.0.2b0``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return default
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else default


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "backend/.env"),  # root .env first; backend/.env overrides
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── App ───────────────────────────────────────────────────────────────
    app_env: str = "development"
    # Defaults to the release version; APP_VERSION in the environment overrides.
    app_version: str = _project_version()
    build_date: str = ""  # Injected at deploy time, e.g. BUILD_DATE=2026-06-27
    secret_key: str = "changeme"
    # Stored as a raw string; use .cors_origins for the parsed list.
    # Accepts either a comma-separated string or a JSON array:
    #   ALLOWED_ORIGINS=http://localhost:3000
    #   ALLOWED_ORIGINS=http://a.com,http://b.com
    #   ALLOWED_ORIGINS=["http://a.com","http://b.com"]
    allowed_origins: str = "http://localhost:3000"

    # ── Database ──────────────────────────────────────────────────────────
    database_url: str = ""

    # ── Supabase (Auth) ───────────────────────────────────────────────────
    # "dev_bypass" trusts X-User-Id header (local dev only, never production).
    # "supabase"   verifies Supabase JWT bearer token (production).
    auth_mode: str = "dev_bypass"

    supabase_url: str = ""
    supabase_anon_key: str = ""
    supabase_service_role_key: str = ""

    # ── Guest generation (issue #155) ─────────────────────────────────────
    # Cloudflare Turnstile keys; verification is performed by the backend
    # before a guest identity is created.  Empty secret disables the check
    # in development only (session endpoint rejects in other envs).
    turnstile_site_key: str = ""
    turnstile_secret: str = ""
    # HMAC key for the daily IP grouping hash (no clear IPs are stored) and
    # for signing guest device tokens.  Falls back to secret_key if empty.
    guest_hash_secret: str = ""

    # ── Production smoke test ─────────────────────────────────────────────
    # Shared secret for the automated production smoke test.  When set:
    #   - a Turnstile token equal to this value passes verification
    #     (all other guest abuse controls still apply);
    #   - DELETE /smoke/account with X-Smoke-Secret: <value> deletes the
    #     single account named by smoke_test_email, and nothing else.
    # Leave both empty to disable (the endpoint then answers 404).
    smoke_test_secret: str = ""
    smoke_test_email: str = ""

    # ── Object storage ────────────────────────────────────────────────────
    storage_type: str = "local"          # "s3" | "local"
    storage_local_path: str = "storage"  # root dir for local backend
    storage_endpoint: str = ""
    storage_access_key_id: str = ""
    storage_secret_access_key: str = ""
    storage_bucket: str = "ai-resume-tailor"
    # "auto" works for Cloudflare R2; Supabase Storage requires "us-east-1"
    storage_region: str = "auto"

    # ── OpenAI ────────────────────────────────────────────────────────────
    openai_api_key: str = ""

    # ── CLI / scripting ───────────────────────────────────────────────────
    # When set, X-Cli-Secret: <value> bypasses JWT auth on tool endpoints
    # (e.g. classify-file).  Leave empty to allow unauthenticated access in
    # development (app_env="development") only.
    classification_cli_secret: str = ""

    # ── Logging ───────────────────────────────────────────────────────────
    # When set, daily rotating log files are written to this directory.
    # Leave empty to disable file logging (stdout only).
    log_dir: str = ""

    # ── Run data ──────────────────────────────────────────────────────────
    # When set, each SaaS generation run saves a debug JSON to this directory,
    # using the same format and naming convention as the CLI (tmp/ folder).
    # Leave empty to disable.
    run_data_dir: str = ""

    # ── Benchmark ─────────────────────────────────────────────────────────
    # Base directory for Web benchmark report files.
    # Timestamped subdirectories are created inside: <benchmark_report_dir>/<YYYYMMDD_HHMMSS>/
    benchmark_report_dir: str = "reports/benchmark"

    # ── Stripe ────────────────────────────────────────────────────────────
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_id_starter: str = ""
    stripe_price_id_pro: str = ""
    stripe_price_id_credit_pack: str = ""

    # ── App base URL (used for password-reset redirect and Stripe return URLs) ─
    # Set APP_BASE_URL in production to the public frontend domain.
    app_base_url: str = "http://localhost:3000"

    @property
    def cors_origins(self) -> list[str]:
        """Parse ALLOWED_ORIGINS into a list (JSON array or comma-separated)."""
        v = self.allowed_origins.strip()
        if v.startswith("["):
            return json.loads(v)
        return [origin.strip() for origin in v.split(",") if origin.strip()]

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def is_development(self) -> bool:
        return self.app_env == "development"


@lru_cache
def get_settings() -> Settings:
    """Return the cached application settings singleton."""
    return Settings()
