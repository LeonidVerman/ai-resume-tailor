"""Rendering library: interface, legacy engine, and independence from other subsystems."""
from __future__ import annotations

import ast
import glob
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from tailor.compiler.classification_models import ClassificationOutput
from tailor.compiler.pipeline import compile_resume, compile_resume_from_pdf
from tailor.config import RESUME_TEMPLATE
from tailor.content_translator import translate_resume_text
from tailor.docx.template_fill import save_doc_from_template
from tailor.rendering import ParsedDocument, TailoredContent, get_engine

_REPO = Path(__file__).resolve().parents[1]
_SAMPLES = _REPO / "tests" / "samples"
_LIBRARY = _REPO / "src" / "tailor" / "rendering"

# Subsystems the library must never depend on.
_FORBIDDEN = (
    "backend", "openai", "fastapi", "sqlalchemy",
    "tailor.cli", "tailor.core_generation", "tailor.prompts", "tailor.job",
    "tailor.assess", "tailor.content_translator",
)


def _sample(number: int, kind: str) -> Path:
    folder = "docx" if kind == "docx" else "pfd"
    return Path(glob.glob(str(_SAMPLES / "resume" / folder / f"{number}-*.{kind}"))[0])


def _llm_text(number: int) -> str:
    path = glob.glob(str(_SAMPLES / "generation" / f"{number}-*.json"))[0]
    return json.loads(Path(path).read_text(encoding="utf-8"))["llm_response"]["resume"]


def _classification(number: int, kind: str) -> dict:
    path = _SAMPLES / "classification" / kind / f"{_sample(number, kind).stem}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("classification") or data


def _parts(docx: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(docx)) as z:
        return {name: z.read(name) for name in z.namelist()}


def _is_forbidden(module: str) -> bool:
    return any(module == f or module.startswith(f + ".") for f in _FORBIDDEN)


# ── Independence ───────────────────────────────────────────────────────────

def test_library_source_imports_no_other_subsystem():
    offenders = []
    for path in _LIBRARY.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                modules = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
            else:
                continue
            offenders += [f"{path.name}: {m}" for m in modules if _is_forbidden(m)]
    assert offenders == []


def test_rendering_loads_no_other_subsystem():
    """Transitive check: parse and render in a clean interpreter."""
    script = (
        "import sys\n"
        "from tailor.rendering import ContentSection, TailoredContent, get_engine\n"
        "engine = get_engine()\n"
        "content = TailoredContent([ContentSection('Professional Summary', 'summary', ['Hi.'])])\n"
        "for path, kind in zip(sys.argv[1:], ('docx', 'pdf')):\n"
        "    assert engine.render(engine.parse(open(path, 'rb').read(), kind), content).docx\n"
        "print('\\n'.join(sys.modules))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(_sample(1, "docx")), str(_sample(1, "pdf"))],
        capture_output=True, text=True, cwd=_REPO / "src",
    )
    assert result.returncode == 0, result.stderr
    assert [m for m in result.stdout.split() if _is_forbidden(m)] == []


# ── Legacy engine produces what the compiler produces ──────────────────────

@pytest.mark.parametrize("number", [1, 16])
def test_docx_source_matches_compiler(number, tmp_path):
    source, text = _sample(number, "docx"), _llm_text(number)
    classification = _classification(number, "docx")
    expected = tmp_path / "expected.docx"
    compile_resume(
        str(source), text, str(expected),
        classification=ClassificationOutput.from_dict(classification),
    )

    engine = get_engine()
    result = engine.render(
        engine.parse(source.read_bytes(), "docx"), translate_resume_text(text), classification,
    )

    assert _parts(result.docx) == _parts(expected.read_bytes())
    assert result.engine == "legacy"
    assert result.debug_model


@pytest.mark.parametrize("number", [2, 38])
def test_pdf_source_matches_compiler(number, tmp_path):
    source, text = _sample(number, "pdf"), _llm_text(number)
    expected = tmp_path / "expected.docx"
    compile_resume_from_pdf(str(source), text, str(expected), RESUME_TEMPLATE)

    engine = get_engine()
    parsed = engine.parse(source.read_bytes(), "pdf")
    # The backend stores the model as JSON and rebuilds the document from it.
    stored = ParsedDocument("legacy", "pdf", model=json.loads(json.dumps(parsed.model)))
    result = engine.render(stored, translate_resume_text(text))

    assert _parts(result.docx) == _parts(expected.read_bytes())


def test_docx_without_experience_section_is_filled_from_source_text(tmp_path):
    source, text = _sample(40, "docx"), _llm_text(40)
    expected = tmp_path / "expected.docx"
    assert save_doc_from_template(str(source), str(expected), text) is None

    engine = get_engine()
    document = engine.parse(source.read_bytes(), "docx")
    result = engine.render(document, translate_resume_text(text))

    assert _parts(result.docx) == _parts(expected.read_bytes())
    assert result.debug_model is None
    with pytest.raises(ValueError, match="source_text"):
        engine.render(document, TailoredContent(translate_resume_text(text).sections))


@pytest.mark.parametrize("kind", ["docx", "pdf"])
def test_rendering_does_not_modify_its_inputs(kind):
    engine = get_engine()
    document = engine.parse(_sample(1, kind).read_bytes(), kind)
    content = translate_resume_text(_llm_text(1))
    first = engine.render(document, content)
    second = engine.render(document, content)
    assert _parts(first.docx) == _parts(second.docx)
    assert content == translate_resume_text(_llm_text(1))


def test_unreadable_classification_is_ignored():
    engine = get_engine()
    document = engine.parse(_sample(1, "docx").read_bytes(), "docx")
    content = translate_resume_text(_llm_text(1))
    broken = engine.render(document, content, {"sections": "not a list"})
    assert _parts(broken.docx) == _parts(engine.render(document, content).docx)


def test_engine_selection_errors():
    with pytest.raises(ValueError, match="Unknown rendering engine"):
        get_engine("nope")
    with pytest.raises(ValueError, match="parsed by engine 'other'"):
        get_engine().render(ParsedDocument("other", "pdf", model={}), TailoredContent([]))


# ── Translator and CLI ─────────────────────────────────────────────────────

def test_translator_structures_free_text():
    content = translate_resume_text(
        "Jane Doe\n\nProfessional Summary\nBuilds things.\n\n"
        "Experience\nEngineer | Acme\n2020 \x13 2024\n- Shipped \x00it.\n"
    )
    by_type = {s.semantic_type: s for s in content.sections}
    assert by_type["summary"].body_lines == ["Builds things."]
    role = by_type["experience"].roles[0]
    assert role.header == "Engineer | Acme"
    assert role.meta_lines == ["2020 – 2024"]
    assert "Shipped it." in role.bullets[0]
    assert "\x00" not in content.source_text


def test_cli_render_matches_template_fill(tmp_path):
    from tailor.cli import _render_resume

    text = _llm_text(1)
    expected, actual = tmp_path / "expected.docx", tmp_path / "actual.docx"
    save_doc_from_template(RESUME_TEMPLATE, str(expected), text)
    _render_resume(RESUME_TEMPLATE, str(actual), text)
    assert _parts(actual.read_bytes()) == _parts(expected.read_bytes())
