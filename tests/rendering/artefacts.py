"""Where rendered samples live, per engine, and proof that they are current.

Every rendered sample gets a stamp ``<stem>.render.json`` with the engine, the
options and a fingerprint of everything that determines the output: engine code,
templates, the source resume, the LLM output and the classification.  Graders
call ``stale_reason`` and never use a sample whose stamp does not match.
"""
from __future__ import annotations

import functools
import hashlib
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEFAULT_ENGINE = "legacy"

_ENGINE_CODE = (
    "src/tailor/compiler", "src/tailor/docx", "src/tailor/rendering",
    "src/tailor/content_translator.py", "src/tailor/config.py", "templates",
)
# Imported by the legacy renderer at run time.
_ENGINE_CODE += ("src/tailor/eval/extractor.py", "src/tailor/eval/layout_grader/pdf_scorer.py")


def artefact_root(engine: str = DEFAULT_ENGINE) -> Path:
    """The default engine keeps the historical location."""
    root = REPO / "tmp" / "artefacts"
    return root if engine == DEFAULT_ENGINE else root / "engines" / engine


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@functools.lru_cache(maxsize=1)
def _code_fingerprint() -> str:
    digest = hashlib.sha256()
    for entry in _ENGINE_CODE:
        path = REPO / entry
        files = [path] if path.is_file() else sorted(
            f for f in path.rglob("*") if f.is_file() and "__pycache__" not in f.parts
        )
        for f in files:
            digest.update(f.relative_to(REPO).as_posix().encode())
            digest.update(_sha(f).encode())
    return digest.hexdigest()


def fingerprint(inputs: list[Path]) -> str:
    """Fingerprint of the engine code and the sample's input files."""
    digest = hashlib.sha256(_code_fingerprint().encode())
    for path in inputs:
        digest.update(path.name.encode())
        digest.update(_sha(path).encode() if path.exists() else b"absent")
    return digest.hexdigest()


def sample_inputs(source_kind: str, stem: str) -> list[Path]:
    """Files that determine the rendering of one sample."""
    samples = REPO / "tests" / "samples"
    prefix = stem.split("-")[0]
    resume = (
        samples / "resume" / "docx" / f"{stem}.docx" if source_kind == "docx"
        else samples / "resume" / "pfd" / f"{stem}.pdf"
    )
    return [
        resume,
        *sorted((samples / "generation").glob(f"{prefix}-*.json")),
        samples / "classification" / source_kind / f"{stem}.json",
    ]


def stamp_path(docx: Path) -> Path:
    return docx.with_suffix(".render.json")


def remove_outputs(*paths: Path) -> None:
    """Delete outputs of an earlier run, so a failed render leaves nothing to grade."""
    for path in paths:
        path.unlink(missing_ok=True)


def write_stamp(docx: Path, engine: str, source_kind: str, options: list[str]) -> None:
    stamp_path(docx).write_text(json.dumps({
        "engine": engine,
        "options": options,
        "fingerprint": fingerprint(sample_inputs(source_kind, docx.stem)),
        "docx": _sha(docx),
        "pdf": _sha(docx.with_suffix(".pdf")),
    }, indent=2), encoding="utf-8")


def stale_reason(
    docx: Path, engine: str, source_kind: str, allow_options: bool = False,
) -> str | None:
    """Why the rendered sample must not be used, or None when it is current.

    ``allow_options`` accepts samples rendered with non-default options, for
    grading right after such a render.
    """
    pdf = docx.with_suffix(".pdf")
    if not docx.exists() or not pdf.exists():
        return "not rendered"
    if not stamp_path(docx).exists():
        return "no render stamp (rendered by an older version of the tools)"
    stamp = json.loads(stamp_path(docx).read_text(encoding="utf-8"))
    if stamp["engine"] != engine:
        return f"rendered by engine {stamp['engine']!r}"
    if stamp["options"] and not allow_options:
        return f"rendered with non-default options {stamp['options']}"
    if stamp["fingerprint"] != fingerprint(sample_inputs(source_kind, docx.stem)):
        return "engine code, templates or sample inputs changed since it was rendered"
    if stamp["docx"] != _sha(docx) or stamp["pdf"] != _sha(pdf):
        return "DOCX or PDF was modified after rendering"
    return None
