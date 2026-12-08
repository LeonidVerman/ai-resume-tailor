"""
backend/app/schemas/admin.py

Admin API schemas.
"""

from datetime import datetime

from backend.app.schemas.common import APIModel

# Curated list of OpenAI models offered in the admin model selectors
# (checked 2026-11-29; prices USD per 1M input/output tokens).
AVAILABLE_MODELS: list[str] = [
    "gpt-6.2-sol",      # 2 / 10   — OpenAI's recommended everyday default
    "gpt-6.1-terra",    # 1 / 5
    "gpt-6-luna",       # 0.10 / 0.50 — cheap tier for classification/extraction
    "gpt-5.2",          # 1.75 / 14 — previous default and current benchmark judge
    "gpt-5.1",          # retires 2027-04-01
    "gpt-4.1",          # dated snapshots retire 2027-01-14
    "gpt-4o",           # dated snapshots retire 2027-01-14
    "gpt-4o-mini",      # dated snapshots retire 2027-01-14
    "gpt-4.1-mini",     # dated snapshots retire 2027-01-14
]

# admin_config columns that hold an OpenAI model name.
MODEL_CONFIG_FIELDS: tuple[str, ...] = (
    "simple_model",
    "assess_model",
    "classification_model",
    "autofill_model",
)


class SignupCreditPolicyResponse(APIModel):
    """GET /admin/signup-credit-policy response."""
    initial_credits: int


class SignupCreditPolicyRequest(APIModel):
    """PUT /admin/signup-credit-policy request body."""
    initial_credits: int


class GenerationConfigRequest(APIModel):
    """PUT /admin/generation-config request body.

    All fields are optional — only the provided ones are updated.  The
    guest_* fields (issue #155) share this endpoint so the admin config
    stays a single-row upsert.
    """
    simple_model: str | None = None
    assess_model: str | None = None
    classification_model: str | None = None
    autofill_model: str | None = None
    guest_enabled: bool | None = None
    guest_daily_global_cap: int | None = None
    guest_concurrent_cap: int | None = None
    guest_ip_daily_limit: int | None = None
    guest_retention_days: int | None = None


class GenerationConfigResponse(APIModel):
    """GET /admin/generation-config response."""
    simple_model: str
    assess_model: str
    classification_model: str
    autofill_model: str
    available_models: list[str]


class SystemStats(APIModel):
    """Response for GET /admin/system-stats."""
    total_users: int
    total_generation_runs: int
    total_succeeded_runs: int
    total_failed_runs: int
    total_tailored_documents: int
    total_evaluation_runs: int
    app_version: str = "dev"
    build_date: str = ""


class AdminActionResponse(APIModel):
    """Generic success response for admin actions."""
    ok: bool
    message: str


# ── Guest metrics (issue #155, Phase 5) ────────────────────────────────────

class GuestConfigValues(APIModel):
    """Current guest generation config (kill switch + caps)."""
    guest_enabled: bool
    guest_daily_global_cap: int
    guest_concurrent_cap: int
    guest_ip_daily_limit: int
    guest_retention_days: int


class GuestFunnelTotals(APIModel):
    """Aggregate funnel counts over the reporting window."""
    sessions: int = 0
    profiles: int = 0
    generations_started: int = 0
    generations_completed: int = 0
    generations_failed: int = 0
    claims: int = 0


class GuestFunnelDay(GuestFunnelTotals):
    """Per-day funnel counts (date is ISO YYYY-MM-DD, UTC)."""
    date: str


class GuestMetricsResponse(APIModel):
    """GET /admin/guest-metrics response."""
    days: list[GuestFunnelDay]
    totals: GuestFunnelTotals
    config: GuestConfigValues


# ── Benchmark schemas ──────────────────────────────────────────────────────

class BenchmarkStartRequest(APIModel):
    """POST /admin/benchmark-runs request body."""
    client_id: str
    assess_model: str | None = None   # defaults to admin_config.assess_model
    generation_mode: str = "conservative"


class BenchmarkRunSummary(APIModel):
    """Compact benchmark run row for the dashboard history table."""
    id: int
    client_id: str
    status: str
    positions_count: int | None
    completed_positions: int
    integrated_score: float | None
    generation_mode: str | None = None
    simple_model: str | None = None   # generation model used for the run
    assess_model: str | None = None   # judge model used for the run
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None


class BenchmarkSkippedPosition(APIModel):
    """A position the benchmark could not score (scrape/tailoring/assess failed)."""
    position_url: str
    stage: str
    error: str


class BenchmarkPositionSummary(APIModel):
    """Per-position result for the details modal."""
    id: int
    position_url: str
    company: str | None
    role_title: str | None
    truthfulness_score: float | None
    role_fit_score: float | None
    seniority_positioning_score: float | None
    clarity_impact_score: float | None
    mechanism_quality_score: float | None
    constraint_compliance_score: float | None
    cover_letter_effectiveness_score: float | None
    overall_readiness_score: float | None
    integrated_score: float | None


class BenchmarkRunDetail(BenchmarkRunSummary):
    """Full benchmark run detail including scores and config."""
    truthfulness_score: float | None
    role_fit_score: float | None
    seniority_positioning_score: float | None
    clarity_impact_score: float | None
    mechanism_quality_score: float | None
    constraint_compliance_score: float | None
    cover_letter_effectiveness_score: float | None
    overall_readiness_score: float | None
    error_message: str | None
    report_dir: str | None
    weights_json: dict | None
    positions: list[BenchmarkPositionSummary]
    skipped: list[BenchmarkSkippedPosition] = []
    # generation_mode, simple_model, assess_model inherited from BenchmarkRunSummary
