"""
backend/tests/unit/test_benchmark_run_schemas.py

The benchmark history rows must carry the generation and judge models (#177)
so runs that differ only by model are distinguishable on the admin page.
"""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from backend.app.api.admin import _benchmark_run_to_detail, _benchmark_run_to_summary


def _run(**overrides):
    base = dict(
        id=7,
        client_id="bench",
        status="completed",
        positions_count=3,
        completed_positions=3,
        integrated_score=Decimal("7.25"),
        generation_mode="conservative",
        simple_model="gpt-6.1-terra",
        assess_model="gpt-5.2",
        truthfulness_score=None,
        role_fit_score=None,
        seniority_positioning_score=None,
        clarity_impact_score=None,
        mechanism_quality_score=None,
        constraint_compliance_score=None,
        cover_letter_effectiveness_score=None,
        overall_readiness_score=None,
        error_message=None,
        report_dir=None,
        weights_json=None,
        report_json=None,
        created_at=datetime(2026, 12, 8, tzinfo=timezone.utc),
        started_at=None,
        completed_at=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_summary_includes_generation_and_judge_models():
    summary = _benchmark_run_to_summary(_run())
    assert summary.simple_model == "gpt-6.1-terra"
    assert summary.assess_model == "gpt-5.2"
    assert summary.integrated_score == 7.25


def test_summary_allows_missing_models_on_legacy_runs():
    summary = _benchmark_run_to_summary(_run(simple_model=None, assess_model=None))
    assert summary.simple_model is None
    assert summary.assess_model is None
    assert "simple_model" in summary.model_dump()
    assert "assess_model" in summary.model_dump()


def test_detail_inherits_models():
    detail = _benchmark_run_to_detail(_run(), positions=[])
    assert detail.simple_model == "gpt-6.1-terra"
    assert detail.assess_model == "gpt-5.2"
    assert detail.positions == []
