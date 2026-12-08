"""
backend/app/api/admin.py

Admin endpoints.

Endpoints
---------
POST /admin/evaluate-run              — score a completed generation run
GET  /admin/system-stats              — aggregate counts for all users
GET  /admin/generation-config         — retrieve persisted generation config
PUT  /admin/generation-config         — update generation mode / models / guest caps
GET  /admin/guest-metrics             — guest funnel counts (14 days) + caps/kill switch
GET  /admin/logs/download             — download zipped log files for a date range
GET  /admin/run-data/download         — download zipped run packs (debug+artifacts) for a date range
GET  /admin/run-data/download/{run_id} — download a zip pack (debug+artifacts) for a specific run

Phase 8 status: FUNCTIONAL (admin-only via require_admin dependency)
---------------------------------------------------------------------
All endpoints require the authenticated user to have role='admin'.
"""

import io
import json
import re
import unicodedata
import zipfile
from datetime import date, timedelta
from pathlib import Path

import logging

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, UploadFile
from fastapi.responses import Response

from backend.app.config import get_settings
from backend.app.dependencies import AdminDep, ClassifyFileDep, DbDep
from backend.app.db.repositories.billing_repository import BillingRepository
from backend.app.schemas.billing import GrantCreditsRequest, RegisterCheckoutSessionRequest
from backend.app.db.repositories.admin_config_repository import AdminConfigRepository
from backend.app.db.repositories.benchmark_run_repository import BenchmarkRunRepository
from backend.app.db.repositories.benchmark_run_position_repository import BenchmarkRunPositionRepository
from backend.app.db.repositories.candidate_profile_repository import CandidateProfileRepository
from backend.app.db.repositories.evaluation_run_repository import EvaluationRunRepository
from backend.app.db.repositories.generation_run_repository import GenerationRunRepository
from backend.app.db.repositories.structured_resume_repository import StructuredResumeRepository
from backend.app.db.repositories.tailored_document_repository import TailoredDocumentRepository
from backend.app.schemas.admin import (
    AVAILABLE_MODELS,
    MODEL_CONFIG_FIELDS,
    AdminActionResponse,
    BenchmarkRunDetail,
    BenchmarkRunSummary,
    BenchmarkSkippedPosition,
    BenchmarkPositionSummary,
    BenchmarkStartRequest,
    GenerationConfigRequest,
    GenerationConfigResponse,
    GuestConfigValues,
    GuestFunnelDay,
    GuestFunnelTotals,
    GuestMetricsResponse,
    SignupCreditPolicyRequest,
    SignupCreditPolicyResponse,
    SystemStats,
)
from backend.app.schemas.evaluation import EvaluationRequest, EvaluationResponse
from backend.app.services.benchmark_service import BenchmarkService
from backend.app.services.candidate_profile_normalizer import normalize_candidate_profile
from backend.app.services.evaluation_service import EvaluationService
from backend.app.services.stats_service import StatsService
from backend.app.services.storage_service import StorageService


def _storage_service() -> StorageService:
    from backend.app.clients.storage_client import make_storage_client_from_settings
    return StorageService(make_storage_client_from_settings())

# Path to the fixed benchmark positions file.
# benchmark/positions.txt is copied into the Docker image at /app/benchmark/positions.txt.
# parents[3] = repo root locally and /app in the container (backend/app/api/admin.py → 3 levels up).
_POSITIONS_FILE = str(Path(__file__).parents[3] / "benchmark" / "positions.txt")

router = APIRouter()
logger = logging.getLogger(__name__)


def _eval_service(db) -> EvaluationService:
    return EvaluationService(
        eval_repo=EvaluationRunRepository(db),
        run_repo=GenerationRunRepository(db),
        doc_repo=TailoredDocumentRepository(db),
    )


def _slugify(text: str) -> str:
    """Replace whitespace with underscores and strip non-alphanumeric/non-underscore chars."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"\s+", "_", text.strip())
    return re.sub(r"[^\w]", "", text) or "Unknown"


def _build_run_filename(run, db) -> str:
    """
    Build a rich download filename for a generation-run debug JSON.

    Format: FirstName_LastName-Company-Position-RunID-yyyyMMdd-HHmmss.json
    Example: Leonid_Verman-Boam_AI-Technical_Product_Lead-68-20260318-065752.json
    """
    # Candidate name from profile JSONB
    name = "Unknown"
    profile = CandidateProfileRepository(db).get_by_user_id(run.user_id)
    if profile:
        candidate = (profile.profile_jsonb or {}).get("candidate") or {}
        raw_name = (candidate.get("name") or "").strip()
        if raw_name:
            parts = raw_name.split()
            first = _slugify(parts[0])
            last = _slugify(parts[-1]) if len(parts) >= 2 else first
            name = f"{first}_{last}"

    # Company and role from first tailored document
    company = "Unknown"
    position = "Unknown"
    if run.tailored_documents:
        doc = run.tailored_documents[0]
        if doc.company_name:
            company = _slugify(doc.company_name)
        if doc.role_title:
            position = _slugify(doc.role_title)

    timestamp = run.started_at.strftime("%Y%m%d-%H%M%S")
    return f"{name}-{company}-{position}-{run.id}-{timestamp}.json"


@router.post("/evaluate-run", response_model=EvaluationResponse, status_code=201)
def evaluate_run(request: EvaluationRequest, _admin: AdminDep, db: DbDep):
    """
    Score a completed generation run using the assess pipeline.

    The generation run must have status='succeeded'. Creates or replaces
    the EvaluationRun record and returns the scores.
    Returns 404 if the run or its tailored document is not found.
    Returns 422 if the run has not yet succeeded.
    """
    return _eval_service(db).evaluate(request.generation_run_id)


@router.get("/system-stats", response_model=SystemStats)
def system_stats(_admin: AdminDep, db: DbDep):
    """Return aggregate counts across all users for admin dashboard."""
    settings = get_settings()
    stats = StatsService(db).get_system_stats()
    return stats.model_copy(update={
        "app_version": settings.app_version,
        "build_date": settings.build_date,
    })


@router.get("/generation-config", response_model=GenerationConfigResponse)
def get_generation_config(_admin: AdminDep, db: DbDep):
    """Return the persisted admin generation configuration."""
    cfg = AdminConfigRepository(db).get()
    return GenerationConfigResponse(
        simple_model=cfg.simple_model,
        assess_model=cfg.assess_model,
        classification_model=cfg.classification_model,
        autofill_model=cfg.autofill_model,
        available_models=AVAILABLE_MODELS,
    )


@router.put("/generation-config", response_model=AdminActionResponse)
def save_generation_config(
    request: GenerationConfigRequest, _admin: AdminDep, db: DbDep
):
    """Persist admin configuration — only the provided fields are updated.

    Accepts the per-task OpenAI models plus the guest generation controls
    (kill switch and caps, issue #155).
    """
    updates = request.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=422, detail="No configuration fields provided.")
    for field in MODEL_CONFIG_FIELDS:
        if field in updates:
            updates[field] = updates[field].strip()
            if not updates[field]:
                raise HTTPException(status_code=422, detail=f"{field} must not be empty.")
    for field in (
        "guest_daily_global_cap",
        "guest_concurrent_cap",
        "guest_ip_daily_limit",
    ):
        if field in updates and updates[field] < 0:
            raise HTTPException(
                status_code=422, detail=f"{field} must be 0 or greater."
            )
    if "guest_retention_days" in updates and updates["guest_retention_days"] < 1:
        raise HTTPException(
            status_code=422, detail="guest_retention_days must be 1 or greater."
        )
    AdminConfigRepository(db).upsert(**updates)
    return AdminActionResponse(ok=True, message="Configuration saved.")


# ── Signup credit policy ───────────────────────────────────────────────────

@router.get("/signup-credit-policy", response_model=SignupCreditPolicyResponse)
def get_signup_credit_policy(_admin: AdminDep, db: DbDep):
    """Return the current initial credits amount for new signups."""
    from backend.app.services.signup_credit_service import SignupCreditService

    return SignupCreditPolicyResponse(
        initial_credits=SignupCreditService(db).get_initial_credits(),
    )


@router.put("/signup-credit-policy", response_model=AdminActionResponse)
def save_signup_credit_policy(
    request: SignupCreditPolicyRequest, _admin: AdminDep, db: DbDep
):
    """Update the initial credits granted to new users at signup."""
    from fastapi import HTTPException, status

    if request.initial_credits < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="initial_credits must be 0 or greater.",
        )
    AdminConfigRepository(db).upsert(initial_credits=request.initial_credits)
    return AdminActionResponse(
        ok=True,
        message=f"Signup initial credits set to {request.initial_credits}.",
    )


# ── Guest metrics (issue #155, Phase 5) ────────────────────────────────────

# funnel_events.event_type → response field name
_GUEST_FUNNEL_FIELDS = {
    "guest_session_created": "sessions",
    "guest_profile_created": "profiles",
    "guest_generation_started": "generations_started",
    "guest_generation_completed": "generations_completed",
    "guest_generation_failed": "generations_failed",
    "guest_claimed": "claims",
}

_GUEST_METRICS_DAYS = 14


@router.get("/guest-metrics", response_model=GuestMetricsResponse)
def guest_metrics(_admin: AdminDep, db: DbDep):
    """Guest funnel counts per day for the last 14 days (UTC) + totals +
    the current guest caps / kill-switch values."""
    from datetime import datetime, timezone

    from sqlalchemy import func, select

    from backend.app.db.models.guest import FunnelEvent

    today = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = today - timedelta(days=_GUEST_METRICS_DAYS - 1)

    rows = db.execute(
        select(
            func.date(FunnelEvent.created_at),
            FunnelEvent.event_type,
            func.count(),
        )
        .where(
            FunnelEvent.created_at >= start,
            FunnelEvent.event_type.in_(_GUEST_FUNNEL_FIELDS),
        )
        .group_by(func.date(FunnelEvent.created_at), FunnelEvent.event_type)
    ).all()

    by_day: dict[str, dict[str, int]] = {}
    for day, event_type, count in rows:
        field = _GUEST_FUNNEL_FIELDS[event_type]
        by_day.setdefault(str(day), {})[field] = count

    days: list[GuestFunnelDay] = []
    totals: dict[str, int] = {f: 0 for f in _GUEST_FUNNEL_FIELDS.values()}
    for offset in range(_GUEST_METRICS_DAYS):
        d = (start + timedelta(days=offset)).date().isoformat()
        counts = by_day.get(d, {})
        days.append(GuestFunnelDay(date=d, **counts))
        for field, count in counts.items():
            totals[field] += count

    cfg = AdminConfigRepository(db).get()
    return GuestMetricsResponse(
        days=days,
        totals=GuestFunnelTotals(**totals),
        config=GuestConfigValues(
            guest_enabled=cfg.guest_enabled,
            guest_daily_global_cap=cfg.guest_daily_global_cap,
            guest_concurrent_cap=cfg.guest_concurrent_cap,
            guest_ip_daily_limit=cfg.guest_ip_daily_limit,
            guest_retention_days=cfg.guest_retention_days,
        ),
    )


@router.post("/candidate-profiles/backfill", response_model=AdminActionResponse)
def backfill_candidate_profiles(_admin: AdminDep, db: DbDep):
    """
    Re-normalise every stored candidate profile to v2.0 structure.

    Migrates v1.x fields (authz_authn_experience, scalability_reliability_patterns)
    into the v2.0 layout and runs token-to-readable normalisation on all list fields.
    Sets prompt_synched=False on any profile whose JSONB was changed.
    """
    repo = CandidateProfileRepository(db)
    profiles = repo.list_all()
    updated = 0
    for profile in profiles:
        if not profile.profile_jsonb:
            continue
        normalised = normalize_candidate_profile(profile.profile_jsonb)
        if normalised != profile.profile_jsonb:
            repo.update(profile, profile_jsonb=normalised, prompt_synched=False)
            updated += 1
    db.commit()
    return AdminActionResponse(
        ok=True,
        message=f"Backfill complete. {updated}/{len(profiles)} profiles updated.",
    )


# ── Benchmark runs ────────────────────────────────────────────────────────


@router.post("/benchmark-runs", response_model=BenchmarkRunSummary, status_code=201)
def start_benchmark_run(
    request: BenchmarkStartRequest,
    background_tasks: BackgroundTasks,
    _admin: AdminDep,
    db: DbDep,
):
    """
    Start a new benchmark run for the given client_id.

    Validates that the client exists, no benchmark is currently active, and
    the positions file is present.  Creates a benchmark_runs record with
    status=queued, then dispatches the benchmark as a background job.
    Returns 409 if a benchmark is already active.
    Returns 404 if client_id is not found.
    Returns 503 if the positions file is missing or empty.
    """
    settings = get_settings()
    run = BenchmarkService().start(
        client_id=request.client_id,
        assess_model=request.assess_model,
        generation_mode=request.generation_mode,
        db=db,
        background_tasks=background_tasks,
        database_url=settings.database_url,
        report_base_dir=settings.benchmark_report_dir,
        positions_file=_POSITIONS_FILE,
    )
    return _benchmark_run_to_summary(run)


@router.get("/benchmark-runs", response_model=list[BenchmarkRunSummary])
def list_benchmark_runs(
    _admin: AdminDep,
    db: DbDep,
    limit: int = Query(20, ge=1, le=100),
):
    """Return recent benchmark runs, newest first."""
    runs = BenchmarkRunRepository(db).list_recent(limit=limit)
    return [_benchmark_run_to_summary(r) for r in runs]


@router.get("/benchmark-runs/{run_id}/download")
def download_benchmark_zip(run_id: int, _admin: AdminDep, db: DbDep):
    """
    Download the benchmark report directory as a ZIP archive.

    Locates the report_dir from the benchmark_runs record and zips its
    entire contents (JSON report, CSV, raw/ subfolder).
    Returns 404 if the run or its report directory is not found.
    """
    run = BenchmarkRunRepository(db).get_by_id(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Benchmark run not found")
    if not run.report_dir:
        raise HTTPException(
            status_code=404,
            detail="Report directory not available for this benchmark run",
        )
    report_dir = Path(run.report_dir)
    if not report_dir.exists():
        raise HTTPException(
            status_code=404,
            detail=f"Report directory not found on disk: {run.report_dir}",
        )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(report_dir.rglob("*")):
            if file_path.is_file():
                arcname = file_path.relative_to(report_dir.parent)
                zf.write(file_path, arcname)

    ts_label = report_dir.name
    filename = f"benchmark_{run_id}_{ts_label}.zip"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/benchmark-runs/{run_id}", response_model=BenchmarkRunDetail)
def get_benchmark_run(run_id: int, _admin: AdminDep, db: DbDep):
    """Return full benchmark run details including per-position scores."""
    run = BenchmarkRunRepository(db).get_by_id(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Benchmark run not found")
    positions = BenchmarkRunPositionRepository(db).get_by_benchmark_run_id(run_id)
    return _benchmark_run_to_detail(run, positions)


# ── Benchmark schema helpers ───────────────────────────────────────────────


def _f(v) -> float | None:
    return float(v) if v is not None else None


def _benchmark_run_to_summary(run) -> BenchmarkRunSummary:
    return BenchmarkRunSummary(
        id=run.id,
        client_id=run.client_id,
        status=run.status,
        positions_count=run.positions_count,
        completed_positions=run.completed_positions,
        integrated_score=_f(run.integrated_score),
        generation_mode=run.generation_mode,
        simple_model=run.simple_model,
        assess_model=run.assess_model,
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
    )


def _benchmark_run_to_detail(run, positions) -> BenchmarkRunDetail:
    return BenchmarkRunDetail(
        id=run.id,
        client_id=run.client_id,
        status=run.status,
        positions_count=run.positions_count,
        completed_positions=run.completed_positions,
        integrated_score=_f(run.integrated_score),
        generation_mode=run.generation_mode,
        truthfulness_score=_f(run.truthfulness_score),
        role_fit_score=_f(run.role_fit_score),
        seniority_positioning_score=_f(run.seniority_positioning_score),
        clarity_impact_score=_f(run.clarity_impact_score),
        mechanism_quality_score=_f(run.mechanism_quality_score),
        constraint_compliance_score=_f(run.constraint_compliance_score),
        cover_letter_effectiveness_score=_f(run.cover_letter_effectiveness_score),
        overall_readiness_score=_f(run.overall_readiness_score),
        simple_model=run.simple_model,
        assess_model=run.assess_model,
        error_message=run.error_message,
        report_dir=run.report_dir,
        weights_json=run.weights_json,
        created_at=run.created_at,
        started_at=run.started_at,
        completed_at=run.completed_at,
        positions=[_benchmark_position_to_schema(p) for p in positions],
        skipped=[
            BenchmarkSkippedPosition(**s)
            for s in ((run.report_json or {}).get("skipped") or [])
        ],
    )


def _benchmark_position_to_schema(p) -> BenchmarkPositionSummary:
    return BenchmarkPositionSummary(
        id=p.id,
        position_url=p.position_url,
        company=p.company,
        role_title=p.role_title,
        truthfulness_score=_f(p.truthfulness_score),
        role_fit_score=_f(p.role_fit_score),
        seniority_positioning_score=_f(p.seniority_positioning_score),
        clarity_impact_score=_f(p.clarity_impact_score),
        mechanism_quality_score=_f(p.mechanism_quality_score),
        constraint_compliance_score=_f(p.constraint_compliance_score),
        cover_letter_effectiveness_score=_f(p.cover_letter_effectiveness_score),
        overall_readiness_score=_f(p.overall_readiness_score),
        integrated_score=_f(p.integrated_score),
    )


# ── Shared download helpers ────────────────────────────────────────────────


def _validate_date_range(from_date: date, to_date: date | None) -> date:
    """Return effective to_date (defaults to today) and raise 400 if range is invalid."""
    effective_to = to_date or date.today()
    if from_date > effective_to:
        raise HTTPException(
            status_code=400,
            detail=f"from_date ({from_date}) must not be after to_date ({effective_to}).",
        )
    return effective_to


def _build_zip(files: list[tuple[str, Path]]) -> bytes:
    """Build an in-memory ZIP from a list of (archive_name, file_path) pairs."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, path in files:
            zf.write(path, arcname)
    return buf.getvalue()


def _build_zip_from_bytes(files: list[tuple[str, bytes]]) -> bytes:
    """Build an in-memory ZIP from a list of (archive_name, raw_bytes) pairs."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in files:
            zf.writestr(arcname, data)
    return buf.getvalue()


def _zip_response(zip_bytes: bytes, filename: str) -> Response:
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Log download ───────────────────────────────────────────────────────────


def _log_files_for_range(log_dir: str, from_date: date, to_date: date) -> list[tuple[str, Path]]:
    """
    Return (archive_name, path) pairs for existing log files in [from_date, to_date].

    TimedRotatingFileHandler names the current day's file 'app.log' and
    rotated past-day files 'app.log.YYYY-MM-DD'.
    """
    log_path = Path(log_dir)
    today = date.today()
    result: list[tuple[str, Path]] = []
    current = from_date
    while current <= to_date:
        if current == today:
            candidate = log_path / "app.log"
            arcname = f"app-{today.isoformat()}.log"
        else:
            candidate = log_path / f"app.log.{current.isoformat()}"
            arcname = f"app-{current.isoformat()}.log"
        if candidate.exists():
            result.append((arcname, candidate))
        current += timedelta(days=1)
    return result


@router.get("/logs/download")
def download_logs(
    _admin: AdminDep,
    from_date: date = Query(..., description="Start date (inclusive), YYYY-MM-DD"),
    to_date: date | None = Query(None, description="End date (inclusive), YYYY-MM-DD. Defaults to today."),
):
    """
    Download a ZIP archive of daily log files for the given date range.

    Requires LOG_DIR to be configured on the server.
    Returns logs-YYYY-MM-DD-to-YYYY-MM-DD.zip containing one .log file per day.
    """
    settings = get_settings()
    if not settings.log_dir:
        raise HTTPException(
            status_code=503,
            detail="File logging is not enabled on this server (LOG_DIR is not set).",
        )

    effective_to = _validate_date_range(from_date, to_date)
    files = _log_files_for_range(settings.log_dir, from_date, effective_to)

    if not files:
        raise HTTPException(
            status_code=404,
            detail=f"No log files found for {from_date} – {effective_to}.",
        )

    zip_bytes = _build_zip(files)
    filename = f"logs-{from_date.isoformat()}-to-{effective_to.isoformat()}.zip"
    return _zip_response(zip_bytes, filename)


# ── Run data download ──────────────────────────────────────────────────────

_RUN_DATA_DATE_RE = re.compile(r"(\d{4})(\d{2})(\d{2})-\d{6}\.json$")


def _doc_filename(doc, part: str, fmt: str) -> str:
    """Build artifact filename matching the user-facing download convention.

    Same logic as _artifact_filename() in documents.py.
    Format: {CandidateName}_{Resume|Cover_Letter}_{Company}.{fmt}
    """
    import re as _re
    safe_company = "".join(
        c if c.isalnum() or c in "_-" else "_" for c in (doc.company_name or "Unknown")
    )
    jsonb = doc.resume_jsonb if part == "resume" else doc.cover_letter_jsonb
    raw = _re.sub(r"[^A-Za-z0-9_-]", "_", (jsonb or {}).get("candidate_name", "")).strip("_")
    safe_name = _re.sub(r"_+", "_", raw)
    label = "Resume" if part == "resume" else "Cover_Letter"
    prefix = f"{safe_name}_{label}" if safe_name else label
    return f"{prefix}_{safe_company}.{fmt}"


def _template_filename(doc, ext: str) -> str:
    """Archive name for the original uploaded resume template (issue #159).

    Format: {CandidateName}_Resume_Template.{ext}
    """
    import re as _re
    raw = _re.sub(r"[^A-Za-z0-9_-]", "_", (doc.resume_jsonb or {}).get("candidate_name", "")).strip("_")
    safe_name = _re.sub(r"_+", "_", raw)
    prefix = f"{safe_name}_Resume_Template" if safe_name else "Resume_Template"
    return f"{prefix}.{ext}"


def _collect_run_pack(run, db, storage, prefix: str = "") -> list[tuple[str, bytes]]:
    """Return (arcname, bytes) pairs for all available files for a generation run.

    Collects: debug JSON + resume (pdf/docx/txt) + cover letter (pdf/docx/txt)
    + the original uploaded resume template (pdf or docx).
    Missing or failed files are silently skipped.
    prefix is prepended to every arcname (use "{run_id}/" for multi-run zips).
    """
    files: list[tuple[str, bytes]] = []

    # Debug JSON
    try:
        data = storage.get_debug_json_bytes(run.user_id, str(run.id))
        files.append((prefix + _build_run_filename(run, db), data))
    except Exception:
        pass

    if not run.tailored_documents:
        return files

    doc = run.tailored_documents[0]

    # Resume TXT (derived from stored jsonb — no storage fetch needed)
    resume_text = (doc.resume_jsonb or {}).get("text", "")
    if resume_text:
        files.append((prefix + _doc_filename(doc, "resume", "txt"), resume_text.encode("utf-8")))

    # Resume DOCX
    if doc.resume_docx_url:
        try:
            files.append((prefix + _doc_filename(doc, "resume", "docx"), storage.get_bytes(doc.resume_docx_url)))
        except Exception:
            pass

    # Resume PDF
    if doc.resume_pdf_url:
        try:
            files.append((prefix + _doc_filename(doc, "resume", "pdf"), storage.get_bytes(doc.resume_pdf_url)))
        except Exception:
            pass

    # Cover letter TXT
    cl_text = (doc.cover_letter_jsonb or {}).get("text", "")
    if cl_text:
        files.append((prefix + _doc_filename(doc, "cover_letter", "txt"), cl_text.encode("utf-8")))

    # Cover letter DOCX
    if doc.cover_letter_docx_url:
        try:
            files.append((prefix + _doc_filename(doc, "cover_letter", "docx"), storage.get_bytes(doc.cover_letter_docx_url)))
        except Exception:
            pass

    # Cover letter PDF
    if doc.cover_letter_pdf_url:
        try:
            files.append((prefix + _doc_filename(doc, "cover_letter", "pdf"), storage.get_bytes(doc.cover_letter_pdf_url)))
        except Exception:
            pass

    # Original resume template used for this generation (issue #159).
    # Resolved via structured_resume_id stored in resume_jsonb (same linkage
    # the download-fallback render uses in documents.py).
    resume_id = (doc.resume_jsonb or {}).get("structured_resume_id")
    if resume_id:
        try:
            resume = StructuredResumeRepository(db).get_by_id(resume_id)
            if resume is not None and resume.source_file_url:
                ext = Path(resume.source_file_url).suffix.lstrip(".").lower() or "bin"
                files.append((
                    prefix + _template_filename(doc, ext),
                    storage.get_bytes(resume.source_file_url),
                ))
        except Exception:
            pass

    return files


def _run_data_files_for_range(
    run_data_dir: str, from_date: date, to_date: date
) -> list[Path]:
    """
    Return run-data JSON files whose filename timestamp falls in [from_date, to_date].

    Filenames follow the CLI convention: {company}-{title}-{YYYYMMDD}-{HHMMSS}.json
    """
    run_data_path = Path(run_data_dir)
    if not run_data_path.exists():
        return []
    result: list[Path] = []
    for f in run_data_path.glob("*.json"):
        m = _RUN_DATA_DATE_RE.search(f.name)
        if not m:
            continue
        try:
            file_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        if from_date <= file_date <= to_date:
            result.append(f)
    return sorted(result)


def _find_run_data_file(run_data_dir: str, run_id: str) -> Path | None:
    """
    Scan run-data files to find the one whose generation_run_id matches run_id.

    Files are checked most-recently-modified first so recent runs are found quickly.
    """
    run_data_path = Path(run_data_dir)
    if not run_data_path.exists():
        return None
    files = sorted(
        run_data_path.glob("*.json"),
        key=lambda f: f.stat().st_mtime,
        reverse=True,
    )
    for f in files:
        try:
            with open(f, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if data.get("generation_run_id") == run_id:
                return f
        except Exception:
            continue
    return None


@router.get("/run-data/download")
def download_run_data(
    _admin: AdminDep,
    db: DbDep,
    from_date: date = Query(..., description="Start date (inclusive), YYYY-MM-DD"),
    to_date: date | None = Query(None, description="End date (inclusive), YYYY-MM-DD. Defaults to today."),
):
    """
    Download a ZIP archive of run packs for the given date range.

    Each run's files are placed in a subfolder named by run ID.
    Each subfolder contains up to 8 files: debug JSON + resume (pdf/docx/txt) +
    cover letter (pdf/docx/txt) + the original uploaded resume template
    (pdf or docx). Missing files are skipped silently.
    Returns run-data-YYYY-MM-DD-to-YYYY-MM-DD.zip.
    """
    effective_to = _validate_date_range(from_date, to_date)
    runs = GenerationRunRepository(db).list_by_date_range(from_date, effective_to)

    if not runs:
        raise HTTPException(
            status_code=404,
            detail=f"No succeeded runs found for {from_date} – {effective_to}.",
        )

    storage = _storage_service()
    files: list[tuple[str, bytes]] = []
    for run in runs:
        pack = _collect_run_pack(run, db, storage, prefix=f"{run.id}/")
        files.extend(pack)

    if not files:
        raise HTTPException(
            status_code=404,
            detail=f"No run data files found for {from_date} – {effective_to}.",
        )

    zip_bytes = _build_zip_from_bytes(files)
    filename = f"run-data-{from_date.isoformat()}-to-{effective_to.isoformat()}.zip"
    return _zip_response(zip_bytes, filename)


@router.get("/run-data/download/{run_id}")
def download_run_data_by_id(run_id: str, _admin: AdminDep, db: DbDep):
    """
    Download a ZIP pack for a specific generation run.

    Contains up to 8 files: debug JSON + resume (pdf/docx/txt) +
    cover letter (pdf/docx/txt) + the original uploaded resume template
    (pdf or docx). Missing files are skipped silently.
    Returns 404 if the run does not exist or none of the files could be fetched.
    """
    try:
        run_id_int = int(run_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="run_id must be an integer.")

    run = GenerationRunRepository(db).get_by_id(run_id_int)
    if run is None:
        raise HTTPException(
            status_code=404,
            detail=f"Generation run {run_id} not found.",
        )

    storage = _storage_service()
    files = _collect_run_pack(run, db, storage)

    if not files:
        raise HTTPException(
            status_code=404,
            detail=f"No files found for run {run_id}.",
        )

    zip_bytes = _build_zip_from_bytes(files)
    return _zip_response(zip_bytes, f"run-data-{run_id}.zip")


# ── Billing admin ──────────────────────────────────────────────────────────

@router.post("/billing/grant-credits", status_code=200)
def grant_credits(request: GrantCreditsRequest, _admin: AdminDep, db: DbDep):
    """
    Grant or deduct generation credits for a user.

    Admin-only. Pass a positive amount to add credits, negative to deduct
    (balance is floored at 0 — cannot go below zero).
    Creates a billing row for the user if none exists.
    """
    if request.amount == 0:
        raise HTTPException(status_code=400, detail="amount must be non-zero")
    BillingRepository(db).add_credits(request.user_id, request.amount)
    return {"user_id": request.user_id, "credits_adjusted": request.amount}


@router.post("/billing/register-checkout-session", status_code=200)
def register_checkout_session(
    request: RegisterCheckoutSessionRequest, _admin: AdminDep, db: DbDep
):
    """
    Manually record a Stripe checkout session as already processed.

    Admin-only. Use this to seed the stripe_checkout_purchases dedup table
    for checkout sessions that were processed before the idempotency migration
    was deployed (the "cold-start gap"). After seeding, replays of the given
    session will be silently ignored rather than granting credits again.

    Safe to call multiple times — duplicate session IDs are ignored.
    """
    import logging
    logger = logging.getLogger(__name__)
    repo = BillingRepository(db)
    inserted = repo.record_checkout_credit_grant(
        checkout_session_id=request.checkout_session_id,
        user_id=request.user_id,
        granted_credits=request.granted_credits,
        event_id=request.stripe_event_id,
    )
    if inserted:
        logger.info(
            "Admin seeded checkout session: checkout_session_id=%s user_id=%s credits=%d",
            request.checkout_session_id, request.user_id, request.granted_credits,
        )
        return {"registered": True, "checkout_session_id": request.checkout_session_id}
    else:
        logger.info(
            "Admin seed no-op (already exists): checkout_session_id=%s",
            request.checkout_session_id,
        )
        return {"registered": False, "checkout_session_id": request.checkout_session_id,
                "note": "session already recorded — no change made"}


# ── Classification ────────────────────────────────────────────────────────

@router.post("/classification/classify-file")
async def classify_resume_file(file: UploadFile, _access: ClassifyFileDep, db: DbDep):
    """
    Upload a DOCX or PDF resume, run LLM classification, and return the
    classification JSON directly.  Nothing is stored in the database.
    """
    from backend.app.services.document_normalization_service import normalize_input_document
    from backend.app.services.resume_classification_service import ResumeClassificationService

    data = await file.read()
    filename = file.filename or "resume.docx"

    try:
        norm = normalize_input_document(data, filename)
    except RuntimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        llm_input, classification = ResumeClassificationService(db).classify_bytes_with_input(
            norm.normalized_data, norm.template_ir
        )
    except Exception as exc:
        logger.error("Ad-hoc classification failed for %s: %s", filename, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=f"Classification failed: {exc}") from exc

    return {"classification": classification, "llm_input": llm_input}


# ── Classification debug ───────────────────────────────────────────────────

@router.get("/resumes/{resume_id}/classification")
def get_resume_classification(resume_id: int, _admin: AdminDep, db: DbDep):
    """
    Return the stored LLM classification for an uploaded resume.

    Returns the raw classification JSON (as produced by Phase 1 classification).
    404 if the resume does not exist or has not been classified yet.
    """
    from backend.app.db.repositories.structured_resume_repository import StructuredResumeRepository
    from backend.app.services.resume_classification_service import ResumeClassificationService

    resume = StructuredResumeRepository(db).get_by_id(resume_id)
    if resume is None:
        raise HTTPException(status_code=404, detail="Resume not found")

    classification = ResumeClassificationService(db).get_classification(resume_id)
    if classification is None:
        raise HTTPException(
            status_code=404,
            detail="Classification not yet available for this resume. "
                   "It may still be processing or may have failed — check backend logs.",
        )
    return classification


@router.post("/resumes/{resume_id}/classification/trigger")
def trigger_resume_classification(resume_id: int, _admin: AdminDep, db: DbDep, background_tasks: BackgroundTasks):
    """
    Manually trigger LLM classification for a resume that was not classified
    on upload (e.g. uploaded before this feature was deployed).

    Classification runs in the background; this endpoint returns immediately.
    """
    from backend.app.clients.storage_client import make_storage_client_from_settings
    from backend.app.db.repositories.structured_resume_repository import StructuredResumeRepository
    from backend.app.services.storage_service import StorageService

    resume = StructuredResumeRepository(db).get_by_id(resume_id)
    if resume is None:
        raise HTTPException(status_code=404, detail="Resume not found")

    # Download the stored file to get norm_data bytes.
    if not resume.source_file_url:
        raise HTTPException(status_code=422, detail="Resume has no stored source file — cannot classify.")

    try:
        norm_data = StorageService(make_storage_client_from_settings()).get_bytes(resume.source_file_url)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to fetch resume file: {exc}") from exc

    from backend.app.api.resume import _run_classification_background
    background_tasks.add_task(
        _run_classification_background,
        resume_id,
        norm_data,
        resume.template_ir_jsonb,
    )
    return {"status": "triggered", "resume_id": resume_id}
