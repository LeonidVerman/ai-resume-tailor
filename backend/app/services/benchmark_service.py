"""
backend/app/services/benchmark_service.py

Web benchmark service — runs the assess pipeline against a fixed set of
positions using the current admin-configured generation mode and models,
and the dynamic candidate profile from the DB.

Key differences from CLI benchmark:
  - Uses dynamic candidate prompt from candidate_profiles (not prompts/candidate.txt)
  - Reads generation mode/models from admin_config (not CLI flags)
  - Runs as a FastAPI background task
  - Persists progress and results to DB
  - Writes reports to reports/benchmark/<timestamp>/ instead of reports/<timestamp>/
  - Thread count = min(positions_count, MAX_WORKERS_CAP)
  - Positions are stored job-description JSON files under benchmark/positions/
    (URLs are still accepted and scraped at run time)
"""

from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Max parallel workers (same cap as CLI benchmark)
_MAX_WORKERS_CAP = 20

# Score keys matching assess.py _SCORE_KEYS
_SCORE_KEYS: list[str] = [
    "truthfulness",
    "role_fit",
    "seniority_positioning",
    "clarity_impact",
    "mechanism_quality",
    "constraint_compliance",
    "cover_letter_effectiveness",
    "overall_readiness",
]

# Mapping from assess.py score key → BenchmarkRun/Position column name
_SCORE_KEY_TO_COL: dict[str, str] = {
    "truthfulness": "truthfulness_score",
    "role_fit": "role_fit_score",
    "seniority_positioning": "seniority_positioning_score",
    "clarity_impact": "clarity_impact_score",
    "mechanism_quality": "mechanism_quality_score",
    "constraint_compliance": "constraint_compliance_score",
    "cover_letter_effectiveness": "cover_letter_effectiveness_score",
    "overall_readiness": "overall_readiness_score",
}


# ---------------------------------------------------------------------------
# Web-aware tailoring (uses the tailor.core_generation.llm module so that
# _override_simple_model() in generation_service.py patches the right globals)
# ---------------------------------------------------------------------------

def _skip_entry(url: str, stage: str, exc: Exception) -> dict:
    """Marker returned by the worker when a position is skipped (#177)."""
    return {"skipped": True, "position_url": url, "stage": stage, "error": str(exc)[:500]}


def _summarize_skips(skipped: list[dict], total: int) -> str:
    """One-line summary of why positions were skipped, grouped by stage."""
    by_stage: dict[str, int] = {}
    for s in skipped:
        by_stage[s["stage"]] = by_stage.get(s["stage"], 0) + 1
    parts = [f"{n} x {stage} failed" for stage, n in sorted(by_stage.items())]
    first = skipped[0]["error"] if skipped else ""
    return f"{len(skipped)} of {total} positions skipped ({', '.join(parts)}); first error: {first}"


# ---------------------------------------------------------------------------
# Position loading: stored job-description files (preferred) or URLs
# ---------------------------------------------------------------------------

_POSITION_FILE_REQUIRED = ("company", "job_title", "description")


def _is_url(ref: str) -> bool:
    return ref.lower().startswith(("http://", "https://"))


def _resolve_position_file(ref: str, positions_dir: Path | None) -> Path:
    """Resolve a non-URL positions.txt entry relative to the positions file."""
    path = Path(ref)
    if not path.is_absolute() and positions_dir is not None:
        path = positions_dir / path
    return path


def _load_position(ref: str, positions_dir: Path | None = None):
    """Return a ``JobData`` for one positions.txt entry.

    URLs are scraped; anything else is a JSON file with ``company``,
    ``job_title`` and ``description`` (plus optional ``source_url``).
    """
    from tailor.job import JobData

    if _is_url(ref):
        from tailor.job.scrape import scrape_job_url

        return scrape_job_url(ref)

    path = _resolve_position_file(ref, positions_dir)
    data = json.loads(path.read_text(encoding="utf-8"))
    missing = [k for k in _POSITION_FILE_REQUIRED if not str(data.get(k) or "").strip()]
    if missing:
        raise ValueError(f"Position file {path} is missing fields: {', '.join(missing)}")
    return JobData(
        company=data["company"].strip(),
        job_title=data["job_title"].strip(),
        description=data["description"],
        source_url=data.get("source_url") or None,
    )


def _web_tailor_position(
    job: Any,
    resume_template: str,
    cover_template: str,
    candidate_profile_text: str | None,
    candidate_layer: str | None,
    generation_mode: str | None = None,
) -> Any:
    """Run single-pass tailoring for one position using the Web generation stack.

    Returns TailorResult.
    """
    from tailor.core_generation.llm import tailor_documents
    result, _ = tailor_documents(
        job, resume_template, cover_template,
        candidate_profile=candidate_profile_text,
        candidate_layer=candidate_layer,
        generation_mode=generation_mode,
    )
    return result


def _web_process_one_position(
    url: str,
    idx: int,
    total: int,
    resume_template: str,
    cover_template: str,
    profile_str: str,
    candidate_layer: str | None,
    assess_model: str,
    assess_temperature: float,
    raw_dir: Path,
    weights: dict[str, float],
    print_lock: threading.Lock,
    progress_callback,
    generation_mode: str | None = None,
    positions_dir: Path | None = None,
) -> dict | None:
    """Load (file) or scrape (URL) → tailor (Web profile) → assess one position.

    Returns an entry dict compatible with assess.py report format, or a
    ``_skip_entry`` marker (``{"skipped": True, ...}``) when the position
    could not be scraped, tailored or assessed.
    Calls progress_callback() after each position completes (success or skip).
    """
    from tailor.assess import (
        _position_cache_key,
        _save_raw,
        build_assessment_input,
        compute_integrated_score,
        _call_assess_llm,
        validate_assessment_response,
    )

    def _print(*args: Any) -> None:
        with print_lock:
            logger.info(*args)

    def _warn(*args: Any) -> None:
        with print_lock:
            logger.warning(*args)

    _print("[%d/%d] %s", idx, total, url)

    load_stage = "scrape" if _is_url(url) else "load"
    try:
        job = _load_position(url, positions_dir)
    except Exception as exc:
        _warn("[%d] Skipping — %s failed: %s", idx, load_stage, exc)
        progress_callback()
        return _skip_entry(url, load_stage, exc)

    _print("[%d] Company: %s | Role: %s", idx, job.company, job.job_title)

    try:
        result = _web_tailor_position(
            job, resume_template, cover_template,
            candidate_profile_text=profile_str,
            candidate_layer=candidate_layer,
            generation_mode=generation_mode,
        )
    except Exception as exc:
        _warn("[%d] Skipping — tailoring failed: %s", idx, exc)
        progress_callback()
        return _skip_entry(url, "tailoring", exc)

    cache_key = _position_cache_key(
        url,
        result.resume or "",
        result.cover_letter or "",
        assess_model,
    )

    assessment_input = build_assessment_input(
        job, result, resume_template, cover_template, profile_str
    )
    try:
        raw_assessment = _call_assess_llm(assessment_input, assess_model, assess_temperature)
    except Exception as exc:
        _warn("[%d] Skipping — assess LLM failed: %s", idx, exc)
        progress_callback()
        return _skip_entry(url, "assess", exc)

    raw_path = _save_raw(raw_dir, cache_key, raw_assessment)

    raw_scores: dict = raw_assessment.get("scores", {})
    scores_flat: dict[str, int] = {
        k: raw_scores[k]["score"]
        for k in _SCORE_KEYS
        if isinstance(raw_scores.get(k), dict) and isinstance(raw_scores[k].get("score"), int)
    }
    integrated = compute_integrated_score(scores_flat, weights)

    _print("[%d] %s / %s — integrated: %.2f", idx, job.company, job.job_title, integrated)

    progress_callback()

    return {
        "position_url": url,
        "company": job.company,
        "role_title": job.job_title,
        "scores": scores_flat,
        "overall_readiness": scores_flat.get("overall_readiness"),
        "integrated_score": integrated,
        "raw_assessment_path": raw_path,
        "flags": raw_assessment.get("flags", {}),
        "notes": raw_assessment.get("notes", {}),
        "assessment_json": raw_assessment,
    }


# ---------------------------------------------------------------------------
# Background execution
# ---------------------------------------------------------------------------

def _run_benchmark_background(
    benchmark_run_id: int,
    database_url: str,
    report_base_dir: str,
    positions_file: str,
    assess_model: str | None = None,
    generation_mode: str | None = None,
) -> None:
    """Entry point for the FastAPI background task.

    Creates its own DB session since the request session is already closed.
    """
    from backend.app.db.session import get_session_factory
    factory = get_session_factory(database_url)
    db = factory()
    try:
        _execute_benchmark(benchmark_run_id, db, report_base_dir, positions_file, assess_model=assess_model, generation_mode=generation_mode)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        raise
    finally:
        db.close()


def _execute_benchmark(
    benchmark_run_id: int,
    db: Any,
    report_base_dir: str,
    positions_file: str,
    assess_model: str | None = None,
    generation_mode: str | None = None,
) -> None:
    """Main benchmark execution logic — runs in the background task."""
    from backend.app.db.repositories.benchmark_run_repository import BenchmarkRunRepository
    from backend.app.db.repositories.benchmark_run_position_repository import BenchmarkRunPositionRepository
    from backend.app.db.repositories.candidate_profile_repository import CandidateProfileRepository
    from backend.app.services.generation_service import (
        _build_candidate_profile_text,
        _ensure_candidate_prompt,
        _override_simple_model,
    )
    from tailor.assess import (
        load_positions,
        _aggregate,
        _save_csv,
        _DEFAULT_WEIGHTS,
        _SCORE_KEYS as _ASSESS_SCORE_KEYS,
    )
    from tailor.config import ASSESS_MODEL, ASSESS_TEMPERATURE
    from tailor.docx.template_fill import read_docx
    from tailor.config import RESUME_TEMPLATE, COVER_TEMPLATE

    repo = BenchmarkRunRepository(db)
    pos_repo = BenchmarkRunPositionRepository(db)

    run = repo.get_by_id(benchmark_run_id)
    if run is None:
        logger.error("Benchmark run %s not found", benchmark_run_id)
        return

    # Use assess_model from parameter (passed at enqueue time from the run record)
    effective_assess_model = assess_model or run.assess_model or ASSESS_MODEL

    # Mark as running
    repo.update(run, status="running", started_at=datetime.now(tz=timezone.utc))
    db.commit()

    try:
        # Load positions
        urls = load_positions(positions_file)
        if not urls:
            raise ValueError(f"Positions file is empty: {positions_file}")

        repo.update(run, positions_count=len(urls))
        db.commit()

        # Set up report directory
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir = Path(report_base_dir) / ts
        raw_dir = run_dir / "raw"
        report_path = run_dir / f"assess_{ts}.json"
        csv_path = run_dir / f"assess_{ts}.csv"
        run_dir.mkdir(parents=True, exist_ok=True)

        # Load model config from the stored run record
        simple_model = run.simple_model

        # Load shared resources
        resume_template = read_docx(str(RESUME_TEMPLATE))
        cover_template = read_docx(str(COVER_TEMPLATE))

        # Build dynamic candidate profile from DB
        profile_repo = CandidateProfileRepository(db)
        profile = profile_repo.get_by_user_id(run.client_id)
        candidate_profile_text = _build_candidate_profile_text(profile)
        candidate_layer = _ensure_candidate_prompt(
            profile=profile,
            model=simple_model or ASSESS_MODEL,
            profile_repo=profile_repo,
        )
        db.commit()

        # Commit any candidate prompt updates before starting threaded work
        # Use the profile_str for the assessment input (JSON for assess LLM)
        profile_str = candidate_profile_text or ""

        # Thread count: min(positions_count, MAX_WORKERS_CAP)
        effective_workers = min(len(urls), _MAX_WORKERS_CAP)

        weights = _DEFAULT_WEIGHTS
        print_lock = threading.Lock()

        # Progress counter (thread-safe)
        progress_lock = threading.Lock()
        _completed_count = [0]

        def _progress_callback():
            with progress_lock:
                _completed_count[0] += 1
                count = _completed_count[0]
            # Each commit in background is its own transaction
            _update_progress(repo, db, run, count)

        # Resolve generation_mode from parameter (passed at enqueue time) or run record
        effective_generation_mode = generation_mode or run.generation_mode or "conservative"
        positions_dir = Path(positions_file).resolve().parent

        # Run benchmark with model override
        with _override_simple_model(simple_model):
            with ThreadPoolExecutor(max_workers=effective_workers) as executor:
                futures = [
                    executor.submit(
                        _web_process_one_position,
                        url, i, len(urls),
                        resume_template, cover_template,
                        profile_str, candidate_layer,
                        effective_assess_model, ASSESS_TEMPERATURE,
                        raw_dir, weights, print_lock,
                        _progress_callback,
                        effective_generation_mode,
                        positions_dir,
                    )
                    for i, url in enumerate(urls, 1)
                ]
                results = [future.result() for future in futures]
        position_entries: list[dict] = [
            r for r in results if r is not None and not r.get("skipped")
        ]
        skipped: list[dict] = [
            {k: r[k] for k in ("position_url", "stage", "error")}
            for r in results if r is not None and r.get("skipped")
        ]

        # A run that scored nothing is a failure, not a 0.00 result (#177).
        if not position_entries:
            raise RuntimeError(
                "No positions were scored. " + _summarize_skips(skipped, len(urls))
            )
        if skipped:
            logger.warning("Benchmark run %s: %s", run.id, _summarize_skips(skipped, len(urls)))

        # Aggregate results
        agg = _aggregate(position_entries, weights)

        report: dict = {
            "version": "assess_report_v1",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "model": effective_assess_model,
            "calibrate": False,
            "calibrate_data": False,
            "positions_count": len(position_entries),
            "positions": position_entries,
            "skipped": skipped,
            "category_averages": agg["category_averages"],
            "integrated_score": agg["integrated_score"],
            "weights": weights,
        }

        # Write JSON report
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)

        # Write CSV report
        _save_csv(csv_path, position_entries)

        # Parse scores into DB columns
        category_avgs = agg["category_averages"]
        score_kwargs: dict[str, Any] = {
            _SCORE_KEY_TO_COL[k]: category_avgs.get(k)
            for k in _SCORE_KEY_TO_COL
            if category_avgs.get(k) is not None
        }

        # Save position rows
        for entry in position_entries:
            scores = entry.get("scores", {})
            pos_kwargs: dict[str, Any] = {
                "benchmark_run_id": run.id,
                "position_url": entry["position_url"],
                "company": entry.get("company"),
                "role_title": entry.get("role_title"),
                "integrated_score": entry.get("integrated_score"),
                "raw_assessment_path": entry.get("raw_assessment_path"),
                "assessment_json": entry.get("assessment_json"),
            }
            for k in _SCORE_KEY_TO_COL:
                pos_kwargs[_SCORE_KEY_TO_COL[k]] = scores.get(k)
            pos_repo.create(**pos_kwargs)

        # Finalize the run record
        repo.update(
            run,
            status="completed",
            completed_at=datetime.now(tz=timezone.utc),
            completed_positions=len(position_entries),
            positions_count=len(urls),
            report_dir=str(run_dir),
            report_json_path=str(report_path),
            report_csv_path=str(csv_path),
            report_json=report,
            weights_json=weights,
            integrated_score=agg["integrated_score"],
            **score_kwargs,
        )
        db.commit()
        logger.info(
            "Benchmark run %s completed: %d/%d positions, integrated=%.2f",
            run.id, len(position_entries), len(urls), agg["integrated_score"],
        )

    except Exception as exc:
        logger.error("Benchmark run %s failed: %s", benchmark_run_id, exc, exc_info=True)
        db.rollback()
        try:
            run = repo.get_by_id(benchmark_run_id)
            if run:
                repo.update(
                    run,
                    status="failed",
                    error_message=str(exc)[:2000],
                    completed_at=datetime.now(tz=timezone.utc),
                )
                db.commit()
        except Exception:
            logger.error("Failed to update benchmark run status to failed", exc_info=True)


def _update_progress(repo: Any, db: Any, run: Any, completed: int) -> None:
    """Persist progress count to DB — best effort, never raises."""
    try:
        repo.update(run, completed_positions=completed)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Public service API (called from admin.py route handler)
# ---------------------------------------------------------------------------

class BenchmarkService:
    """Orchestrate Web benchmark runs: validate, start, and query."""

    def start(
        self,
        client_id: str,
        db: Any,
        background_tasks: Any,
        database_url: str,
        report_base_dir: str,
        positions_file: str,
        assess_model: str | None = None,
        generation_mode: str | None = None,
    ) -> Any:
        """Validate inputs, create a benchmark_run record, and enqueue the job.

        Returns the BenchmarkRun ORM record (status=queued).
        Raises HTTPException on validation failures.
        """
        from fastapi import HTTPException, status as http_status
        from backend.app.db.repositories.benchmark_run_repository import BenchmarkRunRepository
        from backend.app.db.repositories.user_repository import UserRepository
        from backend.app.db.repositories.admin_config_repository import AdminConfigRepository

        # Validate client exists
        user = UserRepository(db).get_by_id(client_id)
        if user is None:
            raise HTTPException(
                status_code=http_status.HTTP_404_NOT_FOUND,
                detail=f"Client (user) not found: {client_id!r}",
            )

        repo = BenchmarkRunRepository(db)

        # Enforce single active run
        active = repo.get_active()
        if active is not None:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT,
                detail=(
                    f"A benchmark run is already active "
                    f"(id={active.id!r}, status={active.status!r})."
                ),
            )

        # Validate positions file
        pos_path = Path(positions_file)
        if not pos_path.exists():
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Positions file not found: {positions_file}",
            )
        from tailor.assess import load_positions
        urls = load_positions(positions_file)
        if not urls:
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Positions file is empty: {positions_file}",
            )
        missing = [
            ref for ref in urls
            if not _is_url(ref) and not _resolve_position_file(ref, pos_path.resolve().parent).is_file()
        ]
        if missing:
            raise HTTPException(
                status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Position files not found: {', '.join(missing)}",
            )

        # Read current admin generation config
        cfg = AdminConfigRepository(db).get()
        assess_model = assess_model or cfg.assess_model

        # Create benchmark run record
        run = repo.create(
            client_id=client_id,
            status="queued",
            positions_count=len(urls),
            completed_positions=0,
            simple_model=cfg.simple_model,
            assess_model=assess_model,
            generation_mode=generation_mode or "conservative",
        )
        db.commit()

        # Dispatch background job
        background_tasks.add_task(
            _run_benchmark_background,
            run.id,
            database_url,
            report_base_dir,
            positions_file,
            assess_model,
            generation_mode or "conservative",
        )

        logger.info(
            "Benchmark run %s queued for client=%s positions=%d",
            run.id, client_id, len(urls),
        )
        return run
