"""
backend/app/services/rendering_service.py

Rendering service — converts LLM text output into DOCX and PDF files.

Resumes go through the rendering library (tailor.rendering): the LLM text is
translated into structured content and handed to an engine together with the
user's document.  Cover letters fill a fixed DOCX template
(tailor.docx.template_fill).
"""

from __future__ import annotations

import logging
import os
import tempfile

logger = logging.getLogger(__name__)


class RenderingService:
    """Render LLM-generated text into DOCX and PDF bytes suitable for storage upload."""

    def parse_pdf_template(self, pdf_bytes: bytes) -> dict:
        """Parse an uploaded PDF resume into the dict stored as template_ir_jsonb.

        This is the legacy engine's parse.  Classification reads it; rendering
        uses the original PDF with the flow engine.
        """
        from tailor.rendering import DEFAULT_ENGINE, get_engine

        return get_engine(DEFAULT_ENGINE).parse(pdf_bytes, "pdf").model

    def render_resume_docx(
        self,
        resume_text: str,
        template_bytes: bytes | None = None,
        template_ir_dict: dict | None = None,
        classification_dict: dict | None = None,
        source_pdf: bytes | None = None,
    ) -> bytes:
        """Fill the user's resume with LLM-generated text; return DOCX bytes.

        See :meth:`render_resume` for the parameters.
        """
        return self.render_resume(
            resume_text, template_bytes, template_ir_dict, classification_dict, source_pdf,
        ).docx

    def render_resume_for_generation(
        self,
        resume_text: str,
        template_bytes: bytes | None = None,
        template_ir_dict: dict | None = None,
        classification_dict: dict | None = None,
        source_pdf: bytes | None = None,
    ) -> tuple[bytes, dict | None]:
        """Like render_resume_docx but also returns the engine's debug model.

        Returns
        -------
        (docx_bytes, debug_model)
            debug_model is the legacy engine's updated IR, for the generation
            debug JSON; None for the flow engine and when it was not captured.
        """
        result = self.render_resume(
            resume_text, template_bytes, template_ir_dict, classification_dict, source_pdf,
        )
        return result.docx, result.debug_model

    def render_resume(
        self,
        resume_text: str,
        template_bytes: bytes | None = None,
        template_ir_dict: dict | None = None,
        classification_dict: dict | None = None,
        source_pdf: bytes | None = None,
    ):
        """Render the tailored resume; return the engine's ``RenderResult``.

        Parameters
        ----------
        resume_text:
            LLM-generated resume text.
        template_bytes:
            The user's original resume DOCX, for DOCX uploads.
        template_ir_dict:
            The stored parse of a PDF upload (see parse_pdf_template).  Used
            only when the original PDF is not available.
        classification_dict:
            Optional serialized ClassificationOutput dict; the legacy engine
            constrains section updates with it.
        source_pdf:
            The user's original PDF.  PDF resumes are rendered from it by the
            flow engine, which can also return the PDF it laid out
            (``RenderResult.pdf``).

        Without any of the three sources the CLI's default template is used.
        """
        from tailor.content_translator import translate_resume_text
        from tailor.rendering import DEFAULT_ENGINE, ParsedDocument, engine_for, get_engine

        content = translate_resume_text(resume_text)
        if source_pdf is not None:
            engine = engine_for("pdf")
            return engine.render(engine.parse(source_pdf, "pdf"), content, classification_dict)

        if template_ir_dict is not None:
            # A PDF upload whose original file could not be loaded: the stored parse
            # belongs to the legacy engine.
            engine = get_engine(DEFAULT_ENGINE)
            document = ParsedDocument(engine=DEFAULT_ENGINE, source_kind="pdf", model=template_ir_dict)
            return engine.render(document, content, classification_dict)

        if template_bytes is None:
            from tailor.config import RESUME_TEMPLATE
            with open(RESUME_TEMPLATE, "rb") as f:
                template_bytes = f.read()
        engine = engine_for("docx")
        return engine.render(engine.parse(template_bytes, "docx"), content, classification_dict)

    def render_cover_letter_docx(self, cover_letter_text: str) -> bytes:
        """
        Fill the cover letter DOCX template with LLM-generated text.

        Normalizes blank lines before template fill (matches CLI behaviour).
        Returns raw DOCX bytes.
        """
        from tailor.config import COVER_TEMPLATE
        from tailor.docx.template_fill import normalize_cover_letter, save_doc_from_template

        normalized = normalize_cover_letter(cover_letter_text)

        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
            tmp_path = tmp.name

        try:
            save_doc_from_template(str(COVER_TEMPLATE), tmp_path, normalized)
            with open(tmp_path, "rb") as f:
                return f.read()
        finally:
            _safe_remove(tmp_path)

    def render_resume_pdf(self, resume_docx_bytes: bytes, method: str = "subprocess") -> bytes:
        """
        Convert a resume DOCX (bytes) to PDF bytes.

        Parameters
        ----------
        resume_docx_bytes:
            DOCX content as bytes (typically from render_resume_docx).
        method:
            'docker' — LibreOffice via Docker (high fidelity, requires Docker).
            'local'  — xhtml2pdf fallback (lower fidelity, no external deps).
        """
        from tailor.rendering import docx_to_pdf_bytes

        return docx_to_pdf_bytes(resume_docx_bytes, method=method)

    def render_cover_letter_pdf(self, cover_letter_docx_bytes: bytes, method: str = "local") -> bytes:
        """
        Convert a cover letter DOCX (bytes) to PDF bytes.

        Parameters
        ----------
        cover_letter_docx_bytes:
            DOCX content as bytes (typically from render_cover_letter_docx).
        method:
            'docker' — LibreOffice via Docker (high fidelity, requires Docker).
            'local'  — xhtml2pdf fallback (lower fidelity, no external deps).
        """
        from tailor.rendering import docx_to_pdf_bytes

        return docx_to_pdf_bytes(cover_letter_docx_bytes, method=method)


def _safe_remove(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as exc:
        logger.warning("Could not remove temp file %s: %s", path, exc)
