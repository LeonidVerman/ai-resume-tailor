"""
backend/tests/unit/test_config_version.py

app_version must default to the release version in the root pyproject.toml
(#174) so the admin page and /health show e.g. ``0.9.0.2.BETA`` without an
APP_VERSION environment variable.
"""

import re
from pathlib import Path

from backend.app.config import _ROOT_PYPROJECT, _project_version


def test_root_pyproject_is_found():
    assert _ROOT_PYPROJECT.name == "pyproject.toml"
    assert _ROOT_PYPROJECT.exists()


def test_project_version_matches_pyproject():
    text = _ROOT_PYPROJECT.read_text(encoding="utf-8")
    expected = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE).group(1)
    assert _project_version() == expected
    assert _project_version() != "dev"


def test_project_version_parses_quoted_value(tmp_path: Path):
    f = tmp_path / "pyproject.toml"
    f.write_text('[build-system]\nrequires = ["setuptools"]\n\n[project]\nname = "x"\nversion = "1.2.3.BETA"\n', encoding="utf-8")
    assert _project_version(f) == "1.2.3.BETA"


def test_project_version_falls_back_when_missing(tmp_path: Path):
    assert _project_version(tmp_path / "nope.toml") == "dev"
    assert _project_version(tmp_path / "nope.toml", default="unknown") == "unknown"


def test_project_version_falls_back_without_version_line(tmp_path: Path):
    f = tmp_path / "pyproject.toml"
    f.write_text('[project]\nname = "x"\n', encoding="utf-8")
    assert _project_version(f) == "dev"


def test_env_override_still_wins(monkeypatch):
    from backend.app.config import Settings

    monkeypatch.setenv("APP_VERSION", "override-1")
    assert Settings().app_version == "override-1"
