"""Graders must never use rendered samples that are not current."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).parent
sys.path.insert(0, str(_TESTS))
sys.path.insert(0, str(_TESTS / "rendering"))

import artefacts
import compare_pipelines
import grade_layout
import render_samples

_STEM = "1-Leonid_Verman_Resume_Template"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A minimal repository: one engine source file and one sample."""
    for rel in (
        "src/tailor/compiler/engine.py",
        f"tests/samples/resume/docx/{_STEM}.docx",
        "tests/samples/generation/1-x.json",
        f"tests/samples/classification/docx/{_STEM}.json",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(rel)
    monkeypatch.setattr(artefacts, "REPO", tmp_path)
    monkeypatch.setattr(artefacts, "_ENGINE_CODE", ("src/tailor/compiler",))
    artefacts._code_fingerprint.cache_clear()
    yield tmp_path
    artefacts._code_fingerprint.cache_clear()


def _render(repo: Path, options=()) -> Path:
    docx = artefacts.artefact_root() / "rendering" / "docx" / f"{_STEM}.docx"
    docx.parent.mkdir(parents=True, exist_ok=True)
    docx.write_text("docx")
    docx.with_suffix(".pdf").write_text("pdf")
    artefacts.write_stamp(docx, "legacy", "docx", list(options))
    return docx


def _stale(docx: Path, engine="legacy", **kwargs):
    artefacts._code_fingerprint.cache_clear()
    return artefacts.stale_reason(docx, engine, "docx", **kwargs)


def test_fresh_sample_is_current(repo):
    assert _stale(_render(repo)) is None


@pytest.mark.parametrize("changed", [
    "src/tailor/compiler/engine.py",
    f"tests/samples/resume/docx/{_STEM}.docx",
    "tests/samples/generation/1-x.json",
    f"tests/samples/classification/docx/{_STEM}.json",
])
def test_changed_code_or_input_makes_a_sample_stale(repo, changed):
    docx = _render(repo)
    stat = (repo / changed).stat()
    (repo / changed).write_text("changed")
    os.utime(repo / changed, (stat.st_atime, stat.st_mtime))   # content decides, not the date
    assert "changed since" in _stale(docx)


def test_missing_stamp_output_or_other_engine_is_stale(repo):
    docx = _render(repo)
    assert "engine 'legacy'" in _stale(docx, engine="other")
    docx.with_suffix(".pdf").write_text("edited")
    assert "modified" in _stale(docx)
    artefacts.stamp_path(docx).unlink()
    assert "no render stamp" in _stale(docx)
    docx.with_suffix(".pdf").unlink()
    assert _stale(docx) == "not rendered"


def test_non_default_options_only_count_right_after_rendering(repo):
    docx = _render(repo, options=["no-timeline-v2"])
    assert "non-default options" in _stale(docx)
    assert _stale(docx, allow_options=True) is None


def test_fingerprint_covers_everything_the_legacy_engine_imports():
    """Run the engine in a clean interpreter and compare with the fingerprinted files."""
    import subprocess

    script = (
        "import sys\n"
        "from tailor.content_translator import translate_resume_text\n"
        "from tailor.rendering import get_engine\n"
        "engine = get_engine()\n"
        "for path, kind in zip(sys.argv[1:], ('docx', 'pdf')):\n"
        "    engine.render(engine.parse(open(path, 'rb').read(), kind), translate_resume_text('Summary\\nHi.'))\n"
        "print('\\n'.join(m.__file__ for n, m in sys.modules.items() if n.startswith('tailor.') and m.__file__))\n"
    )
    samples = artefacts.REPO / "tests" / "samples" / "resume"
    out = subprocess.run(
        [sys.executable, "-c", script, str(samples / "docx" / f"{_STEM}.docx"),
         str(samples / "pfd" / f"{_STEM}.pdf")],
        capture_output=True, text=True, cwd=artefacts.REPO / "src",
    )
    assert out.returncode == 0, out.stderr
    covered = [(artefacts.REPO / entry).resolve() for entry in artefacts._ENGINE_CODE]
    uncovered = [
        line for line in out.stdout.split("\n") if line.strip() and not any(
            c == Path(line).resolve() or c in Path(line).resolve().parents for c in covered
        )
    ]
    assert uncovered == []


def _use_tmp_artefacts(monkeypatch, tmp_path):
    for module in (render_samples, grade_layout, compare_pipelines):
        monkeypatch.setattr(module, "artefact_root", lambda engine="legacy": tmp_path / engine)
    monkeypatch.setattr(render_samples, "_REPO", render_samples._REPO)


@pytest.fixture
def tmp_artefacts(tmp_path, monkeypatch):
    _use_tmp_artefacts(monkeypatch, tmp_path)
    render_samples._use_engine("legacy")
    grade_layout._use_engine("legacy")
    yield tmp_path / "legacy"
    monkeypatch.undo()
    render_samples._use_engine("legacy")
    grade_layout._use_engine("legacy")


def test_failed_render_leaves_no_old_output(tmp_artefacts, monkeypatch):
    import tailor.rendering

    pair = next(p for p in render_samples.discover("1")[0] if p.source_kind == "docx")
    rend = tmp_artefacts / "rendering" / "docx"
    old = [rend / f"{_STEM}{ext}" for ext in (".docx", ".pdf", ".render.json")]
    old += [rend / "ir" / f"{_STEM}_IR.json", rend / "_batch" / f"{_STEM}.pdf"]
    for path in old:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("old")

    class Broken:
        def parse(self, *args):
            raise RuntimeError("boom")

    monkeypatch.setattr(tailor.rendering, "get_engine", lambda name: Broken())
    assert render_samples._compile_sample(pair, verbose=False) is None
    assert [p for p in old if p.exists()] == []


def test_failed_pdf_conversion_is_a_failure(tmp_artefacts):
    pair = next(p for p in render_samples.discover("1")[0] if p.source_kind == "docx")
    docx = tmp_artefacts / f"{_STEM}.docx"
    docx.parent.mkdir(parents=True, exist_ok=True)
    docx.write_text("new docx")
    docx.with_suffix(".pdf").write_text("pdf of an earlier run")
    compiled = render_samples._Compiled(pair, docx, docx, docx.with_suffix(".pdf"), "[1/DOCX]")
    assert render_samples._finish_sample(compiled, {}, screenshots=False) is False
    assert not artefacts.stamp_path(docx).exists()


def test_grader_refuses_stale_samples(tmp_artefacts, capsys):
    rend = tmp_artefacts / "rendering" / "docx"
    rend.mkdir(parents=True)
    (rend / f"{_STEM}.docx").write_text("old")
    (rend / f"{_STEM}.pdf").write_text("old")
    assert grade_layout.main(["--no-render", "--docx-only", "1"]) == 1
    out = capsys.readouterr().out
    assert "NOT GRADED: no render stamp" in out
    assert "score=" not in out


def test_unknown_engine_is_rejected():
    with pytest.raises(SystemExit):
        render_samples.main(["--engine", "nope", "1"])
