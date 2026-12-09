"""
backend/tests/unit/test_benchmark_positions.py

Benchmark positions are stored job-description files (#181).  positions.txt
entries may be a file path relative to that file or an http(s) URL; files are
loaded directly, URLs are scraped, and missing files fail the run at start.
"""

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.app.api.admin import _POSITIONS_FILE
from backend.app.services.benchmark_service import (
    _is_url,
    _load_position,
    _resolve_position_file,
    _web_process_one_position,
)
from tailor.assess import load_positions
from tailor.job import JobData

_POSITION = {
    "company": "League",
    "job_title": "Engineering Manager, Apps & Solutions",
    "source_url": "https://hiring.cafe/viewjob/exwk8pxuhzs8v6d6",
    "description": "About League\n\nLead a team...",
}


def _write(tmp_path: Path, name: str, data: dict) -> Path:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_is_url():
    assert _is_url("https://hiring.cafe/viewjob/x")
    assert _is_url("HTTP://example.com")
    assert not _is_url("positions/league.json")
    assert not _is_url("C:/bench/league.json")


def test_resolve_relative_to_positions_dir(tmp_path: Path):
    assert _resolve_position_file("positions/a.json", tmp_path) == tmp_path / "positions" / "a.json"
    assert _resolve_position_file(str(tmp_path / "a.json"), tmp_path) == tmp_path / "a.json"
    assert _resolve_position_file("a.json", None) == Path("a.json")


def test_load_position_from_file(tmp_path: Path):
    _write(tmp_path, "positions/league.json", _POSITION)
    with patch("tailor.job.scrape.scrape_job_url", side_effect=AssertionError("must not scrape")):
        job = _load_position("positions/league.json", tmp_path)
    assert isinstance(job, JobData)
    assert job.company == "League"
    assert job.job_title == "Engineering Manager, Apps & Solutions"
    assert job.description.startswith("About League")
    assert job.source_url == _POSITION["source_url"]


def test_load_position_without_source_url(tmp_path: Path):
    data = {k: v for k, v in _POSITION.items() if k != "source_url"}
    _write(tmp_path, "p.json", data)
    assert _load_position("p.json", tmp_path).source_url is None


def test_load_position_rejects_missing_fields(tmp_path: Path):
    _write(tmp_path, "p.json", {"company": "X", "job_title": "", "description": "   "})
    with pytest.raises(ValueError, match="missing fields: job_title, description"):
        _load_position("p.json", tmp_path)


def test_load_position_missing_file_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        _load_position("nope.json", tmp_path)


def test_load_position_url_scrapes():
    job = JobData(company="X", job_title="Y", description="Z", source_url="https://x/1")
    with patch("tailor.job.scrape.scrape_job_url", return_value=job) as scrape:
        assert _load_position("https://x/1", Path("/irrelevant")) is job
    scrape.assert_called_once_with("https://x/1")


def test_worker_marks_file_load_failure_as_load_stage(tmp_path: Path):
    calls = []
    out = _web_process_one_position(
        "positions/missing.json", 1, 1,
        "resume", "cover", "{}", None,
        "gpt-5.2", 0.0, tmp_path, {}, threading.Lock(),
        lambda: calls.append(1),
        "conservative", tmp_path,
    )
    assert out["skipped"] is True
    assert out["stage"] == "load"
    assert out["position_url"] == "positions/missing.json"
    assert calls == [1]


def test_worker_uses_file_without_scraping(tmp_path: Path):
    _write(tmp_path, "positions/league.json", _POSITION)
    seen = {}

    def fake_tailor(job, *args, **kwargs):
        seen["job"] = job
        raise RuntimeError("stop here")  # recorded as a tailoring skip

    with patch("tailor.job.scrape.scrape_job_url", side_effect=AssertionError("must not scrape")), \
         patch("backend.app.services.benchmark_service._web_tailor_position", side_effect=fake_tailor):
        out = _web_process_one_position(
            "positions/league.json", 1, 1,
            "resume", "cover", "{}", None,
            "gpt-5.2", 0.0, tmp_path, {}, threading.Lock(),
            lambda: None,
            "conservative", tmp_path,
        )
    assert seen["job"].company == "League"
    assert out["stage"] == "tailoring"


def test_repo_positions_file_entries_all_load():
    """The committed benchmark set must be self-contained: no URLs, every file valid."""
    positions_dir = Path(_POSITIONS_FILE).parent
    refs = load_positions(_POSITIONS_FILE)
    assert len(refs) == 5
    assert not any(_is_url(r) for r in refs)
    jobs = [_load_position(r, positions_dir) for r in refs]
    assert {j.company for j in jobs} == {"League", "Render", "GitLab", "Hightouch", "Upstart"}
    assert all(len(j.description) > 3000 for j in jobs)
    assert all("Manager" in j.job_title for j in jobs)
