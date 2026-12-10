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
        """Parse an uploaded PDF resume into the dict stored as template_ir_jsonb."""
        from tailor.rendering import get_engine

        return get_engine().parse(pdf_bytes, "pdf").model

    def render_resume_docx(
        self,
        resume_text: str,
        template_bytes: bytes | None = None,
        template_ir_dict: dict | None = None,
        classification_dict: dict | None = None,
    ) -> bytes:
        """
        Fill the resume DOCX template with LLM-generated text.

        Parameters
        ----------
        resume_text:
            LLM-generated resume text.
        template_bytes:
            The user's original resume DOCX as raw bytes.  Used for DOCX
            uploads.  Mutually exclusive with template_ir_dict.
        template_ir_dict:
            Parsed document (see parse_pdf_template) for PDF-sourced resumes.
        classification_dict:
            Optional serialized ClassificationOutput dict (the "classification"
            key from the stored classification envelope).  When provided, the
            updater constrains section updates using rewrite_policy,
            preserve_heading, and preserve_body_structure.  None → no change.

        Returns raw DOCX bytes.
        """
        docx_bytes, _ = self.render_resume_for_generation(
            resume_text,
            template_bytes=template_bytes,
            template_ir_dict=template_ir_dict,
            classification_dict=classification_dict,
        )
        return docx_bytes

    def render_resume_for_generation(
        self,
        resume_text: str,
        template_bytes: bytes | None = None,
        template_ir_dict: dict | None = None,
        classification_dict: dict | None = None,
    ) -> tuple[bytes, dict | None]:
        """Like render_resume_docx but also returns the updated IR dict.

        Returns
        -------
        (docx_bytes, updated_ir_dict)
            updated_ir_dict is the serialized ResumeDocument after apply_tailored,
            suitable for inclusion in the generation debug JSON.  None when the
            updated IR could not be captured (cover-letter path, parse error, etc.).
        """
        from tailor.content_translator import translate_resume_text
        from tailor.rendering import DEFAULT_ENGINE, ParsedDocument, get_engine

        engine = get_engine()
        if template_ir_dict is not None:
            # Stored at upload time by parse_pdf_template.
            document = ParsedDocument(
                engine=DEFAULT_ENGINE, source_kind="pdf", model=template_ir_dict,
            )
        else:
            if template_bytes is None:
                from tailor.config import RESUME_TEMPLATE
                with open(RESUME_TEMPLATE, "rb") as f:
                    template_bytes = f.read()
            document = engine.parse(template_bytes, "docx")

        result = engine.render(
            document, translate_resume_text(resume_text), classification_dict,
        )
        return result.docx, result.debug_model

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
