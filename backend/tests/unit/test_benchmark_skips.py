"""
backend/tests/unit/test_benchmark_skips.py

Benchmark positions that cannot be scraped/tailored/assessed must be
recorded as skips, and a run that scores nothing must fail instead of
completing with integrated_score 0.00 (#177).
"""

import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from backend.app.api.admin import _benchmark_run_to_detail
from backend.app.services.benchmark_service import (
    _skip_entry,
    _summarize_skips,
    _web_process_one_position,
)


def test_skip_entry_shape():
    e = _skip_entry("https://x/1", "scrape", RuntimeError("HTTP Error 410: "))
    assert e == {"skipped": True, "position_url": "https://x/1", "stage": "scrape",
                 "error": "HTTP Error 410: "}


def test_summarize_skips_groups_by_stage():
    skipped = [
        _skip_entry("u1", "scrape", RuntimeError("410")),
        _skip_entry("u2", "scrape", RuntimeError("410")),
        _skip_entry("u3", "tailoring", RuntimeError("boom")),
    ]
    text = _summarize_skips(skipped, total=5)
    assert text.startswith("3 of 5 positions skipped (2 x scrape failed, 1 x tailoring failed)")
    assert "first error: 410" in text


def test_worker_returns_skip_marker_when_scrape_fails(tmp_path: Path):
    calls = []
    with patch("tailor.job.scrape.scrape_job_url", side_effect=RuntimeError("HTTP Error 410: ")):
        out = _web_process_one_position(
            "https://hiring.cafe/viewjob/gone", 1, 1,
            "resume", "cover", "{}", None,
            "gpt-5.2", 0.0, tmp_path, {}, threading.Lock(),
            lambda: calls.append(1),
        )
    assert out["skipped"] is True
    assert out["stage"] == "scrape"
    assert "410" in out["error"]
    assert calls == [1], "progress callback must still fire on a skip"


def _run(report_json):
    return SimpleNamespace(
        id=11, client_id="c", status="completed", positions_count=5, completed_positions=0,
        integrated_score=None, generation_mode="conservative", simple_model="gpt-6.1-terra",
        assess_model="gpt-5.2", truthfulness_score=None, role_fit_score=None,
        seniority_positioning_score=None, clarity_impact_score=None, mechanism_quality_score=None,
        constraint_compliance_score=None, cover_letter_effectiveness_score=None,
        overall_readiness_score=None, error_message=None, report_dir=None, weights_json=None,
        report_json=report_json, created_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
        started_at=None, completed_at=None,
    )


def test_detail_exposes_skipped_positions_from_report():
    detail = _benchmark_run_to_detail(
        _run({"skipped": [{"position_url": "u1", "stage": "scrape", "error": "410"}]}),
        positions=[],
    )
    assert [s.model_dump() for s in detail.skipped] == [
        {"position_url": "u1", "stage": "scrape", "error": "410"}
    ]


@pytest.mark.parametrize("report_json", [None, {}, {"skipped": []}])
def test_detail_skipped_defaults_to_empty(report_json):
    assert _benchmark_run_to_detail(_run(report_json), positions=[]).skipped == []
