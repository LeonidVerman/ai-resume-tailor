#!/usr/bin/env python3
"""Deterministic rendering test for matched (classification + generation) pairs.

Discovers matched pairs by numeric prefix, then runs the full webapp rendering
pipeline for each: parse template → apply LLM output → render DOCX → PDF.

Fresh IR is always built from the original DOCX/PDF template — never reused
from the pre-stored updated_ir in generation JSON files.

The pipeline path mirrors what the webapp uses:
  DOCX source:
      compile_resume(template_path, llm_text, output_path)  ← same as RenderingService

  PDF source:
      Skipped (requires LibreOffice PDF→DOCX conversion at runtime; not available
      in all environments).  Re-enable by implementing pdf_to_ir() below.

Discovery:
  classification/docx/{N}-*_input.json  ← DOCX classified templates
  classification/pdf/{N}-*_input.json   ← PDF classified templates (skipped)
  generation/{N}-*.json                 ← LLM tailoring output

Classification is loaded from per-source-kind files:
  classification/docx/{stem}.json  for DOCX-origin samples
  classification/pdf/{stem}.json   for PDF-origin samples
Each file is the raw classify-file API response; the nested ``classification``
key is extracted.  Falls back to the ``structured_resume.classification`` field
of the generation JSON when the per-source-kind file is absent.

Matching is by numeric prefix N.  If multiple files share the same N within the
same source kind, the script aborts with a disambiguation error.

Usage:
  python tests/rendering/render_samples.py            # all matched pairs
  python tests/rendering/render_samples.py 1          # sample with prefix 1
  python tests/rendering/render_samples.py 1-Leonid   # match by filename fragment
  python tests/rendering/render_samples.py --roundtrip --pdf-only   # SaaS-shaped: IR -> JSON -> IR -> render
"""
from __future__ import annotations

import gc
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_REPO = Path(__file__).resolve().parents[2]
_TESTS = _REPO / "tests"
_SAMPLES = _TESTS / "samples"

_GEN_DIR      = _SAMPLES / "generation"
_RES_DOCX_DIR = _SAMPLES / "resume" / "docx"
_RES_PDF_DIR  = _SAMPLES / "resume" / "pfd"   # note: legacy typo preserved
_CLS_DOCX_DIR = _SAMPLES / "classification" / "docx"
_CLS_PDF_DIR  = _SAMPLES / "classification" / "pdf"

_OUT_IR_DOCX  = _REPO / "tmp" / "artefacts" / "ir"      / "docx"
_OUT_IR_PDF   = _REPO / "tmp" / "artefacts" / "ir"      / "pdf"
_OUT_REND_DOCX = _REPO / "tmp" / "artefacts" / "rendering" / "docx"
_OUT_REND_PDF  = _REPO / "tmp" / "artefacts" / "rendering" / "pdf"

# Rendered-document IR (re-parsed from the output DOCX/PDF, used by grade_layout.py)
_OUT_REND_IR_DOCX = _OUT_REND_DOCX / "ir"
_OUT_REND_IR_PDF  = _OUT_REND_PDF  / "ir"

_OUT_SS_DOCX = _OUT_REND_DOCX / "screenshots"
_OUT_SS_PDF  = _OUT_REND_PDF  / "screenshots"

# Transient batch dirs: LO writes PDFs here, then they are copied to the
# rendering dir.  Kept separate per source-kind so that docx-source and
# pdf-source samples (which share the same filename stem) never collide.
_OUT_BATCH_DOCX = _OUT_REND_DOCX / "_batch"
_OUT_BATCH_PDF_SRC = _OUT_REND_PDF / "_batch"

_NUM_RE = re.compile(r"^(\d+)-")


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class SamplePair:
    prefix: str
    source_kind: str           # "docx" or "pdf"
    resume_path: Path          # actual .docx / .pdf template file
    gen_path: Path             # generation JSON


@dataclass
class _Compiled:
    """Intermediate result from compile phase (stages 1–5a)."""
    pair: SamplePair
    out_docx: Path       # compiled DOCX ready for LO conversion
    out_ir: Path         # saved IR JSON
    grader_pdf: Path     # final PDF destination for grade_layout.py
    tag: str             # log prefix
    timeline_v2_disabled: bool = False  # whether v2 kill switch was engaged for this render


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------

def _num_prefix(name: str) -> Optional[str]:
    m = _NUM_RE.match(name)
    return m.group(1) if m else None


def discover(filter_arg: Optional[str] = None) -> tuple[list[SamplePair], list[str]]:
    """Return (matched_pairs, skip_messages).

    Pairs a generation JSON with the resume DOCX/PDF that shares its numeric prefix.
    Each prefix yields up to two pairs: one DOCX-origin and one PDF-origin.
    Classification is read from the generation JSON's ``structured_resume`` field
    at render time — no external classification files are required.

    *filter_arg* narrows to one or more numeric prefixes or a filename fragment.
    Raises ValueError on ambiguous multi-file conflicts.
    """
    # Index generation files by numeric prefix
    gen_index: dict[str, list[Path]] = {}
    for p in _GEN_DIR.glob("*.json"):
        n = _num_prefix(p.name)
        if n:
            gen_index.setdefault(n, []).append(p)

    # Index DOCX resume files by numeric prefix
    res_docx_index: dict[str, list[Path]] = {}
    for p in _RES_DOCX_DIR.glob("*.docx"):
        n = _num_prefix(p.name)
        if n:
            res_docx_index.setdefault(n, []).append(p)

    # Index PDF resume files by numeric prefix
    res_pdf_index: dict[str, list[Path]] = {}
    for p in _RES_PDF_DIR.glob("*.pdf"):
        n = _num_prefix(p.name)
        if n:
            res_pdf_index.setdefault(n, []).append(p)

    # Check for ambiguous multi-file conflicts
    for n, paths in gen_index.items():
        if len(paths) > 1:
            raise ValueError(
                f"Ambiguous: prefix {n!r} has {len(paths)} generation files: "
                + ", ".join(p.name for p in paths)
            )
    for idx_name, idx in [("DOCX", res_docx_index), ("PDF", res_pdf_index)]:
        for n, paths in idx.items():
            if len(paths) > 1:
                raise ValueError(
                    f"Ambiguous: prefix {n!r} has {len(paths)} {idx_name} resume files: "
                    + ", ".join(p.name for p in paths)
                )

    pairs: list[SamplePair] = []
    skips: list[str] = []

    for n in sorted(gen_index.keys(), key=int):
        gen_path = gen_index[n][0]
        if n in res_docx_index:
            pairs.append(SamplePair(
                prefix=n,
                source_kind="docx",
                resume_path=res_docx_index[n][0],
                gen_path=gen_path,
            ))
        else:
            skips.append(f"[{n}] skip - no resume DOCX found for prefix {n}")
        if n in res_pdf_index:
            pairs.append(SamplePair(
                prefix=n,
                source_kind="pdf",
                resume_path=res_pdf_index[n][0],
                gen_path=gen_path,
            ))

    # Filter by user argument(s).  Multiple numeric prefixes may be passed
    # (e.g. "2 3 4 14 25") and are treated as an OR filter.
    if filter_arg:
        _tokens = [t.strip() for t in filter_arg.replace(",", " ").split() if t.strip()]
        _num_matches: set[str] = set()
        _fragments: list[str] = []
        for tok in _tokens:
            nm = _num_prefix(tok + "-dummy")
            if nm is None:
                nm = tok.split("-")[0] if tok and tok[0].isdigit() else None
            if nm:
                _num_matches.add(nm)
            else:
                _fragments.append(tok.lower())

        if _num_matches:
            pairs = [p for p in pairs if p.prefix in _num_matches]
            skips = [s for s in skips if any(f"[{nm}]" in s for nm in _num_matches)]
        elif _fragments:
            pairs = [p for p in pairs
                     if any(frag in p.gen_path.name.lower()
                            or frag in p.resume_path.name.lower()
                            for frag in _fragments)]
            skips = []

    return pairs, skips


# ---------------------------------------------------------------------------
# Screenshot helper
# ---------------------------------------------------------------------------

def _generate_screenshot(
    original_path: Path,
    rendered_path: Path,
    out_path: Path,
    zoom: float = 2.0,
    verbose: bool = True,
    tag: str = "",
) -> None:
    """Generate a side-by-side comparison screenshot (non-fatal on failure).

    Always deletes the existing PNG first so a stale screenshot never survives
    a failed regeneration — if generation fails, the file is absent rather than
    showing outdated content.
    """
    # Remove old file unconditionally so a failed regeneration leaves no stale PNG.
    if out_path.exists():
        out_path.unlink()
    try:
        sys.path.insert(0, str(_REPO / "scripts"))
        from render_screenshot import make_comparison
        make_comparison(
            original_path=original_path,
            rendered_path=rendered_path,
            out_path=out_path,
            zoom=zoom,
        )
        if verbose:
            print(f"  SS    -> {out_path.relative_to(_REPO)}")
    except Exception as exc:
        print(f"{tag} WARN [stage=screenshot] {type(exc).__name__}: {exc}")


# ---------------------------------------------------------------------------
# Rendering — three-phase pipeline
# ---------------------------------------------------------------------------

def _compile_sample(pair: SamplePair, verbose: bool = True,
                    timeline_v2_disabled: bool = False,
                    roundtrip: bool = False) -> _Compiled | None:
    """Stages 1–5a: load JSON, compile DOCX, save IR.  Returns None on failure."""
    tag = f"[{pair.prefix}/{pair.source_kind.upper()}]"

    if verbose:
        print(f"\n{tag} -- compiling ------------------------------------------")
        print(f"  resume: {pair.resume_path.relative_to(_REPO)}")
        print(f"  gen:    {pair.gen_path.relative_to(_REPO)}")
        print(f"  TIMELINE_V2: {'DISABLED' if timeline_v2_disabled else 'auto'}")

    # ── Stage 1: load LLM text and structured_resume ──────────────────────
    structured_resume_data = None
    try:
        with open(pair.gen_path, encoding="utf-8") as f:
            gen = json.load(f)
        llm_text: str = gen["llm_response"]["resume"]
        if not llm_text or not llm_text.strip():
            print(f"{tag} SKIP — empty LLM resume text in generation file")
            return None
        structured_resume_data = gen.get("structured_resume") or None
    except Exception as e:
        print(f"{tag} FAIL [stage=load-llm] {type(e).__name__}: {e}")
        return None

    if verbose:
        print(f"  llm_text length: {len(llm_text)} chars")

    # ── Stage 2: set up output paths ───────────────────────────────────────
    stem = pair.resume_path.stem   # e.g. "1-Leonid_Verman_Resume_Template"

    if pair.source_kind == "docx":
        out_ir_dir      = _OUT_IR_DOCX
        out_rend_ir_dir = _OUT_REND_IR_DOCX
        out_rend_dir    = _OUT_REND_DOCX
    else:
        out_ir_dir      = _OUT_IR_PDF
        out_rend_ir_dir = _OUT_REND_IR_PDF
        out_rend_dir    = _OUT_REND_PDF

    out_ir_dir.mkdir(parents=True, exist_ok=True)
    out_rend_ir_dir.mkdir(parents=True, exist_ok=True)
    out_rend_dir.mkdir(parents=True, exist_ok=True)

    out_ir      = out_ir_dir      / f"{stem}_IR.json"
    out_rend_ir = out_rend_ir_dir / f"{stem}_IR.json"
    out_docx    = out_rend_dir    / f"{stem}.docx"
    # PDF lives alongside its compiled DOCX (docx-source → rendering/docx/,
    # pdf-source → rendering/pdf/) so screenshots and grader each get the
    # correct rendered file.
    grader_pdf = out_rend_dir / f"{stem}.pdf"

    # ── Stage 3: load per-source-kind classification ─────────────────────────
    # Prefer tests/samples/classification/{source_kind}/{stem}.json (API response
    # envelope; extract nested "classification" key).  Fall back to the embedded
    # structured_resume.classification in the generation JSON when the file is absent.
    classification = None
    sys.path.insert(0, str(_REPO / "src"))
    from tailor.compiler.classification_models import ClassificationOutput

    cls_dir = _CLS_DOCX_DIR if pair.source_kind == "docx" else _CLS_PDF_DIR
    cls_file = cls_dir / f"{stem}.json"
    if cls_file.exists():
        try:
            with open(cls_file, encoding="utf-8") as _f:
                _cls_data = json.load(_f)
            cls_dict = _cls_data.get("classification") or _cls_data
            classification = ClassificationOutput.from_dict(cls_dict)
            if verbose:
                print(f"  classification: {cls_file.relative_to(_REPO)}")
        except Exception as e:
            print(f"{tag} WARN [stage=load-classification] {type(e).__name__}: {e} — rendering without classification")
    elif structured_resume_data:
        try:
            cls_dict = structured_resume_data.get("classification")
            if cls_dict:
                classification = ClassificationOutput.from_dict(cls_dict)
                if verbose:
                    print(f"  classification: fallback from generation JSON structured_resume")
        except Exception as e:
            print(f"{tag} WARN [stage=load-classification] {type(e).__name__}: {e} — rendering without classification")

    # ── Stage 4: run the webapp rendering pipeline ─────────────────────────
    try:
        sys.path.insert(0, str(_REPO / "src"))

        if timeline_v2_disabled:
            from tailor.compiler.docx_renderer import _set_timeline_row_table_v2
            _set_timeline_row_table_v2(False)

        try:
            if pair.source_kind == "docx":
                from tailor.compiler.pipeline import compile_resume
                updated = compile_resume(
                    template_path=str(pair.resume_path),
                    llm_text=llm_text,
                    output_path=str(out_docx),
                    classification=classification,
                )
            else:  # pdf
                style_docx = _RES_DOCX_DIR / (stem + ".docx")
                if not style_docx.exists():
                    print(f"{tag} SKIP — no companion DOCX style template for {stem!r}")
                    return None
                if roundtrip:
                    # SaaS-shaped path: parse → to_dict → JSON → from_dict →
                    # compile_resume_from_ir, exercising the DB serialisation
                    # boundary (issue #160; would have caught the #158 family).
                    from tailor.compiler.models import ResumeDocument
                    from tailor.compiler.pdf_parser import parse_pdf
                    from tailor.compiler.pipeline import compile_resume_from_ir
                    _ir_dict = json.loads(json.dumps(parse_pdf(pair.resume_path.read_bytes()).to_dict()))
                    updated = compile_resume_from_ir(
                        template_ir=ResumeDocument.from_dict(_ir_dict),
                        llm_text=llm_text,
                        output_path=str(out_docx),
                        style_template_path=str(style_docx),
                        classification=classification,
                    )
                else:
                    from tailor.compiler.pipeline import compile_resume_from_pdf
                    updated = compile_resume_from_pdf(
                        pdf_path=str(pair.resume_path),
                        llm_text=llm_text,
                        output_path=str(out_docx),
                        style_template_path=str(style_docx),
                        classification=classification,
                    )
        finally:
            if timeline_v2_disabled:
                from tailor.compiler.docx_renderer import _set_timeline_row_table_v2
                _set_timeline_row_table_v2(True)  # restore default
    except Exception as e:
        print(f"{tag} FAIL [stage=compile-resume] {type(e).__name__}: {e}")
        if verbose:
            traceback.print_exc()
        return None

    if verbose:
        print(f"  DOCX  -> {out_docx.relative_to(_REPO)}")

    # ── Stage 5a: save two IR files ───────────────────────────────────────
    # (1) Template IR — parsed from the original source template.
    #     Written to tmp/artefacts/ir/{docx,pdf}/.  Used for manual
    #     investigation of the parser's view of the source document.
    # (2) Rendered IR — re-parsed from the written output DOCX.
    #     Written to tmp/artefacts/rendering/{docx,pdf}/ir/.  Used by
    #     grade_layout.py to detect serialisation gaps or renderer defects
    #     (wrong role count, column collapse, etc.).
    try:
        from tailor.compiler.docx_parser import parse_docx as _parse_docx
        # Template IR: only for DOCX-origin (can't call parse_docx on a PDF source)
        if pair.source_kind == "docx":
            _tmpl_parsed = _parse_docx(str(pair.resume_path))
            with open(out_ir, "w", encoding="utf-8") as f:
                json.dump(_tmpl_parsed.to_dict(), f, indent=2, ensure_ascii=False)
        # Rendered IR: always possible (out_docx is always a .docx)
        _rend_parsed = _parse_docx(str(out_docx))
        with open(out_rend_ir, "w", encoding="utf-8") as f:
            json.dump(_rend_parsed.to_dict(), f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"{tag} FAIL [stage=save-ir] {type(e).__name__}: {e}")
        return None

    if verbose:
        if pair.source_kind == "docx":
            print(f"  IR    -> {out_ir.relative_to(_REPO)}")
        print(f"  rendIR-> {out_rend_ir.relative_to(_REPO)}")

    return _Compiled(pair=pair, out_docx=out_docx, out_ir=out_ir,
                     grader_pdf=grader_pdf, tag=tag,
                     timeline_v2_disabled=timeline_v2_disabled)


def _batch_docx_to_pdf(compiled_list: list[_Compiled]) -> dict[Path, Path]:
    """Convert all compiled DOCXs to PDF using one LibreOffice call per source kind.

    DOCX-source and PDF-source samples share the same filename stem, so they
    must be converted in separate batches that write to separate output dirs
    (_OUT_BATCH_DOCX and _OUT_BATCH_PDF_SRC respectively) to avoid collisions.

    Returns a mapping of {out_docx: pdf_path} for every successfully converted
    file.  Missing files are retried individually.
    """
    if not compiled_list:
        return {}

    sys.path.insert(0, str(_REPO / "src"))
    from tailor.docx.pdf import _find_libreoffice_exe
    lo_exe = _find_libreoffice_exe()

    gc.collect()  # release lingering python-docx / lxml handles before LO

    output_map: dict[Path, Path] = {}

    for kind, batch_dir in [("docx", _OUT_BATCH_DOCX), ("pdf", _OUT_BATCH_PDF_SRC)]:
        batch = [c for c in compiled_list if c.pair.source_kind == kind]
        if not batch:
            continue

        batch_dir.mkdir(parents=True, exist_ok=True)
        docx_paths = [c.out_docx for c in batch]

        profile_dir = os.path.join(tempfile.gettempdir(), f"lo_profile_{uuid.uuid4().hex}")
        profile_uri = Path(profile_dir).as_uri()

        cmd = [
            lo_exe, "--headless",
            f"-env:UserInstallation={profile_uri}",
            "--convert-to", "pdf",
            *[str(p) for p in docx_paths],
            "--outdir", str(batch_dir),
        ]

        print(f"\n  Batch PDF: converting {len(docx_paths)} DOCX(s) in one LibreOffice call...")
        try:
            subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        except Exception as e:
            print(f"  WARN [batch-pdf-{kind}] LO subprocess error: {type(e).__name__}: {e} — falling back to per-file conversion")

        # Collect successful outputs
        for docx_path in docx_paths:
            pdf = batch_dir / (docx_path.stem + ".pdf")
            if pdf.exists():
                output_map[docx_path] = pdf

        # Per-file fallback for any DOCX whose PDF wasn't produced
        missing = [p for p in docx_paths if p not in output_map]
        if missing:
            print(f"  WARN [batch-pdf-{kind}] {len(missing)} PDF(s) missing from batch output — retrying per-file:")
            from tailor.docx.pdf import _docx_to_pdf_subprocess
            for docx_path in missing:
                try:
                    _docx_to_pdf_subprocess(str(docx_path))
                    lo_pdf = docx_path.with_suffix(".pdf")
                    if lo_pdf.exists():
                        target = batch_dir / lo_pdf.name
                        shutil.copy2(str(lo_pdf), str(target))
                        output_map[docx_path] = target
                        print(f"    fallback OK: {docx_path.name}")
                except Exception as e:
                    print(f"    fallback FAIL: {docx_path.name}: {type(e).__name__}: {e}")

        n_kind = sum(1 for p in docx_paths if p in output_map)
        print(f"  Batch PDF: {n_kind}/{len(docx_paths)} converted.")

    return output_map


def _finish_sample(compiled: _Compiled, batch_pdf_map: dict[Path, Path],
                   verbose: bool = True, screenshots: bool = True,
                   screenshot_zoom: float = 2.0) -> bool:
    """Stage 5b + 6: place PDF in grader dir and generate screenshot."""
    tag = compiled.tag

    # ── Stage 5b: copy batch PDF to grader destination ─────────────────────
    batch_pdf = batch_pdf_map.get(compiled.out_docx)
    if batch_pdf and batch_pdf.exists():
        if batch_pdf.resolve() != compiled.grader_pdf.resolve():
            shutil.copy2(str(batch_pdf), str(compiled.grader_pdf))
        if verbose:
            print(f"  PDF   -> {compiled.grader_pdf.relative_to(_REPO)}")
    elif compiled.grader_pdf.exists():
        # PDF wasn't refreshed but a previous version exists — warn, don't fail.
        if verbose:
            print(f"{tag} WARN: PDF not refreshed — LibreOffice did not produce {compiled.out_docx.stem}.pdf")
    else:
        print(f"{tag} FAIL [stage=docx-to-pdf] PDF not found at {compiled.grader_pdf}")
        return False

    # ── Stage 6: side-by-side screenshot ──────────────────────────────────
    if screenshots:
        if compiled.pair.source_kind == "docx":
            ss_dir = _OUT_SS_DOCX
        else:
            ss_dir = _OUT_SS_PDF
        ss_dir.mkdir(parents=True, exist_ok=True)
        _generate_screenshot(
            original_path=compiled.pair.resume_path,
            rendered_path=compiled.grader_pdf,
            out_path=ss_dir / f"{compiled.out_docx.stem}.png",
            zoom=screenshot_zoom,
            verbose=verbose,
            tag=tag,
        )

    if verbose:
        v2_label = " [timeline-v2=DISABLED]" if compiled.timeline_v2_disabled else " [timeline-v2=auto]"
        print(f"{tag} OK{v2_label}")
        print(f"  DOCX  -> {compiled.out_docx}")
        print(f"  PDF   -> {compiled.grader_pdf}")
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(
        description="Deterministic rendering test for matched samples.",
        add_help=False,
    )
    parser.add_argument("filter", nargs="*", default=None,
                        help="Numeric prefix(es) or filename fragment to filter samples. "
                             "Multiple values are accepted: render_samples.py 2 3 4 14")
    parser.add_argument("--screenshots", dest="screenshots", action="store_true",
                        default=True, help="Generate comparison screenshots (default).")
    parser.add_argument("--no-screenshots", dest="screenshots", action="store_false",
                        help="Disable screenshot generation.")
    parser.add_argument("--strict-screenshots", action="store_true", default=False,
                        help="Fail the run if any screenshot fails (default: warnings only).")
    parser.add_argument("--screenshot-zoom", type=float, default=2.0, metavar="ZOOM",
                        help="PyMuPDF rendering zoom factor (default 2.0).")
    parser.add_argument("--docx-only", action="store_true", default=False,
                        help="Render only DOCX-origin samples.")
    parser.add_argument("--pdf-only", action="store_true", default=False,
                        help="Render only PDF-origin samples.")
    parser.add_argument("--roundtrip", action="store_true", default=False,
                        help="PDF-origin samples: serialise the parsed IR to JSON and back "
                             "before rendering (the SaaS DB path) instead of rendering the "
                             "fresh parse.")
    parser.add_argument("--no-timeline-v2", dest="disable_timeline_v2",
                        action="store_true", default=False,
                        help="Disable the v2 timeline table renderer (kill switch). "
                             "By default v2 is auto-enabled for eligible templates.")
    parser.add_argument("--timeline-row-table-v2", dest="timeline_v2_legacy",
                        action="store_true", default=False,
                        help="Deprecated: v2 is now on by default. "
                             "Use --no-timeline-v2 to disable.")
    parser.add_argument("-h", "--help", action="help",
                        help="Show this help message and exit.")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    # Join multiple positional args: "2 3 4" → "2 3 4" so discover() can split them.
    filter_arg = " ".join(args.filter) if args.filter else None
    screenshots = args.screenshots
    zoom = args.screenshot_zoom
    # v2 is on by default; --no-timeline-v2 disables it.
    timeline_v2_disabled = args.disable_timeline_v2

    print("=" * 60)
    print("  render_samples.py - deterministic rendering test")
    print("=" * 60)
    if screenshots:
        print(f"  Screenshots: ON (zoom={zoom}x)")
    else:
        print("  Screenshots: OFF")
    print(f"  TIMELINE_V2: {'DISABLED (--no-timeline-v2)' if timeline_v2_disabled else 'auto (on for eligible templates)'}")
    if args.roundtrip:
        print("  PDF IR: JSON round-trip (parse -> to_dict -> from_dict -> render)")

    try:
        pairs, skips = discover(filter_arg)
    except ValueError as e:
        print(f"\nDISCOVERY ERROR: {e}")
        return 1

    if args.docx_only:
        pairs = [p for p in pairs if p.source_kind == "docx"]
    elif args.pdf_only:
        pairs = [p for p in pairs if p.source_kind == "pdf"]

    if not pairs and not skips:
        print("\nNo samples matched the filter.")
        return 1

    if skips:
        print(f"\nSkipped ({len(skips)}):")
        for s in skips:
            print(f"  {s}")

    if not pairs:
        print("\nNo matched pairs to render.")
        return 0

    print(f"\nMatched pairs ({len(pairs)}):")
    for p in pairs:
        print(f"  [{p.prefix}/{p.source_kind.upper()}] {p.resume_path.name}")

    n_ok = n_fail = 0

    # ── Phase 1: compile all samples (pure Python, no LO calls) ───────────
    compiled_list: list[_Compiled] = []
    for pair in pairs:
        c = _compile_sample(pair, verbose=True,
                            timeline_v2_disabled=timeline_v2_disabled,
                            roundtrip=args.roundtrip)
        if c:
            compiled_list.append(c)
        else:
            n_fail += 1

    # ── Phase 2: batch-convert all compiled DOCXs → PDFs (one LO call) ────
    batch_pdf_map: dict[Path, Path] = {}
    if compiled_list:
        batch_pdf_map = _batch_docx_to_pdf(compiled_list)

    # ── Phase 3: finish each sample (copy PDF, screenshots, report) ────────
    for c in compiled_list:
        if _finish_sample(c, batch_pdf_map, verbose=True,
                          screenshots=screenshots, screenshot_zoom=zoom):
            n_ok += 1
        else:
            n_fail += 1

    print("\n" + "=" * 60)
    print(f"  Results: {n_ok} OK  |  {n_fail} FAILED  |  {len(skips)} skipped")
    print("=" * 60)

    if n_fail:
        print("\nOutput artifacts (where generated):")
        for d in (_OUT_IR_DOCX, _OUT_IR_PDF, _OUT_REND_DOCX, _OUT_REND_PDF):
            if d.exists():
                files = sorted(d.iterdir())
                if files:
                    print(f"  {d.relative_to(_REPO)}/  ({len(files)} files)")

    if screenshots:
        print("\nScreenshots:")
        for ss_dir in (_OUT_SS_DOCX, _OUT_SS_PDF):
            if ss_dir.exists():
                pngs = sorted(ss_dir.glob("*.png"))
                if pngs:
                    print(f"  {ss_dir.relative_to(_REPO)}/  ({len(pngs)} files)")

    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())
