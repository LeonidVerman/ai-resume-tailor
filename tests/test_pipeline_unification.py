"""Issue #160: one PDF render path for fresh parses and DB-loaded IR.

``compile_resume_from_pdf`` is ``parse_pdf`` + ``compile_resume_from_ir``; every
post-parse stage lives in ``compile_resume_from_ir`` and reads only fields that
survive ``ResumeDocument.to_dict`` / ``from_dict``.  These tests pin that
contract by rendering golden PDFs through both origins and requiring identical
DOCX output, and by covering the two profile fields that became serialisable
(``text_runs``, ``inline_image_bytes``).
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from tailor.compiler.models import ParagraphProfile, ResumeDocument
from tailor.compiler.pdf_parser import parse_pdf
from tailor.compiler.pipeline import compile_resume_from_ir, compile_resume_from_pdf
from tailor.config import RESUME_TEMPLATE
from tailor.eval.pipeline import _doc_to_llm_text

_PDF_DIR = Path(__file__).resolve().parent / "samples" / "resume" / "pfd"


def _sample(prefix: int) -> Path:
    return next(_PDF_DIR.glob(f"{prefix}-*.pdf"))


def _document_xml(path: Path) -> bytes:
    with zipfile.ZipFile(path) as z:
        return z.read("word/document.xml")


def _render_both(pdf: Path, tmp_path: Path) -> tuple[ResumeDocument, ResumeDocument, bytes, bytes]:
    """Render *pdf* via the fresh-parse path and via a JSON round-trip of the IR."""
    template_ir = parse_pdf(pdf.read_bytes())
    llm_text = _doc_to_llm_text(template_ir)
    ir_dict = json.loads(json.dumps(template_ir.to_dict()))  # the DB boundary

    fresh_docx = tmp_path / "fresh.docx"
    fresh = compile_resume_from_pdf(str(pdf), llm_text, str(fresh_docx), str(RESUME_TEMPLATE))

    rt_docx = tmp_path / "roundtrip.docx"
    rt = compile_resume_from_ir(
        ResumeDocument.from_dict(ir_dict), llm_text, str(rt_docx), str(RESUME_TEMPLATE)
    )
    return fresh, rt, _document_xml(fresh_docx), _document_xml(rt_docx)


class TestParagraphProfileRuntimeFieldsSerialised:
    def test_text_runs_round_trip(self):
        pp = ParagraphProfile(bold=True, text_runs=[("Acme Corp ", True), ("(contract)", False)])
        restored = ParagraphProfile.from_dict(json.loads(json.dumps(pp.to_dict())))
        assert restored.text_runs == [("Acme Corp ", True), ("(contract)", False)]

    def test_inline_image_round_trip(self):
        png = b"\x89PNG\r\n\x1a\n" + bytes(range(32))
        pp = ParagraphProfile(inline_image_bytes=png, inline_image_size_pt=9.5)
        restored = ParagraphProfile.from_dict(json.loads(json.dumps(pp.to_dict())))
        assert restored.inline_image_bytes == png
        assert restored.inline_image_size_pt == 9.5

    def test_absent_fields_stay_none_and_are_not_emitted(self):
        d = ParagraphProfile().to_dict()
        assert "text_runs" not in d and "inline_image_b64" not in d
        restored = ParagraphProfile.from_dict(d)
        assert restored.text_runs is None
        assert restored.inline_image_bytes is None
        assert restored.inline_image_size_pt == 0.0

    def test_pre_160_dict_without_new_keys_still_loads(self):
        legacy = {"font_name": "Arial", "font_size_pt": 10.0, "y_pt": 12.0}
        restored = ParagraphProfile.from_dict(legacy)
        assert restored.font_name == "Arial"
        assert restored.text_runs is None and restored.inline_image_bytes is None


class TestFreshAndRoundTripRenderIdentically:
    """Same DOCX whether the IR came from parse_pdf or from the stored JSON."""

    @pytest.mark.parametrize(
        "prefix",
        [
            1,   # single column
            16,  # two columns (independent_columns): render modes + column re-sort
            37,  # mixed-bold role headers (text_runs)
            2,   # contact icons (inline_image_bytes)
            4,   # two-column body rows under a standalone heading (label-table branch)
        ],
    )
    def test_document_xml_identical(self, prefix, tmp_path):
        _, _, fresh_xml, rt_xml = _render_both(_sample(prefix), tmp_path)
        assert fresh_xml == rt_xml

    def test_stages_run_on_deserialised_ir(self, tmp_path):
        """The stages compile_resume_from_pdf used to run alone now run on DB-loaded IR."""
        _, rt, _, _ = _render_both(_sample(16), tmp_path)
        assert any(s.container_type for s in rt.sections)
        assert any(s.render_mode for s in rt.sections)

    def test_from_pdf_returns_document(self, tmp_path):
        pdf = _sample(1)
        ir = parse_pdf(pdf.read_bytes())
        out = tmp_path / "out.docx"
        doc = compile_resume_from_pdf(str(pdf), _doc_to_llm_text(ir), str(out), str(RESUME_TEMPLATE))
        assert isinstance(doc, ResumeDocument)
        assert out.exists() and out.stat().st_size > 0


class TestLabelTableBranchDoesNotCrash:
    def test_sample4_two_col_body_renders(self, tmp_path):
        """Regression: UnboundLocalError '_lbl_tbl' when the heading is not a side label."""
        pdf = _sample(4)
        ir = parse_pdf(pdf.read_bytes())
        out = tmp_path / "out.docx"
        compile_resume_from_pdf(str(pdf), _doc_to_llm_text(ir), str(out), str(RESUME_TEMPLATE))
        xml = _document_xml(out)
        assert b"<w:tbl>" in xml  # the standard 2-col body table is emitted
