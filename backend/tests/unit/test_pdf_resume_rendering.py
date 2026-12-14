"""
backend/tests/unit/test_pdf_resume_rendering.py

PDF resumes are rendered by the flow engine from the original PDF; the stored
parse (template_ir_jsonb) is only the fallback when the file cannot be loaded.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fitz
import pytest

from backend.app.services.generation_service import GenerationService
from backend.app.services.rendering_service import RenderingService
from tailor.rendering import RenderResult

_LLM_TEXT = """Jane Doe

Professional Summary
Backend engineer for payment platforms.

Experience
Engineer, Initech
2016 - 2020
- Migrated the reporting database without downtime.

Technical Skills
Languages: Kotlin, Python
"""


def _pdf() -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    for y, text, size, font in [
        (50, "Jane Doe", 20, "helv"),
        (110, "Summary", 14, "hebo"),
        (130, "Old summary that says very little about the candidate.", 10, "helv"),
        (170, "Experience", 14, "hebo"),
        (190, "Engineer, Initech", 10, "hebo"),
        (206, "2016 - 2020", 10, "helv"),
        (222, "·  Old bullet about reports", 10, "helv"),
    ]:
        page.insert_text((50, y), text, fontsize=size, fontname=font)
    return doc.tobytes()


@pytest.fixture(autouse=True)
def _no_libreoffice(monkeypatch):
    from tailor.rendering.engines.flow.engine import FlowEngine

    monkeypatch.setattr(FlowEngine, "_lay_out", lambda self, docx: None)


def test_pdf_resume_is_rendered_by_the_flow_engine_from_the_original():
    result = RenderingService().render_resume(_LLM_TEXT, template_ir_dict={"ignored": True}, source_pdf=_pdf())
    assert result.engine == "flow"


def test_without_the_original_the_stored_parse_is_rendered_by_the_legacy_engine():
    svc = RenderingService()
    stored = svc.parse_pdf_template(_pdf())
    assert svc.render_resume(_LLM_TEXT, template_ir_dict=stored).engine == "legacy"


def _service(storage):
    return GenerationService(MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(), storage)


def test_generation_uses_the_original_pdf_and_the_pdf_the_engine_laid_out():
    storage = MagicMock()
    storage.get_bytes.return_value = b"%PDF-1.7 original"
    resume = SimpleNamespace(
        id=7, classification_jsonb=None, template_ir_jsonb={"stored": True}, source_file_url="resumes/7.pdf",
    )
    result = SimpleNamespace(resume=_LLM_TEXT, cover_letter=None)
    with patch.object(RenderingService, "render_resume", return_value=RenderResult(b"DOCX", "flow", pdf=b"PDF")) as render, \
            patch.object(RenderingService, "render_resume_pdf") as convert:
        _service(storage)._render_and_upload("user", 1, MagicMock(), resume, result)
    assert render.call_args.kwargs["source_pdf"] == b"%PDF-1.7 original"
    convert.assert_not_called()
    storage.upload_resume_pdf.assert_called_once_with("user", 1, b"PDF")


def test_generation_falls_back_to_the_stored_parse_when_the_original_is_missing():
    storage = MagicMock()
    storage.get_bytes.side_effect = RuntimeError("gone")
    resume = SimpleNamespace(
        id=7, classification_jsonb=None, template_ir_jsonb={"stored": True}, source_file_url="resumes/7.pdf",
    )
    result = SimpleNamespace(resume=_LLM_TEXT, cover_letter=None)
    with patch.object(RenderingService, "render_resume", return_value=RenderResult(b"DOCX", "legacy")) as render, \
            patch.object(RenderingService, "render_resume_pdf", return_value=b"CONVERTED"):
        _service(storage)._render_and_upload("user", 1, MagicMock(), resume, result)
    assert render.call_args.kwargs["source_pdf"] is None
    assert render.call_args.kwargs["template_ir_dict"] == {"stored": True}
    storage.upload_resume_pdf.assert_called_once_with("user", 1, b"CONVERTED")
