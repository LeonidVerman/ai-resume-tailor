"""The original engine: ``tailor.compiler`` behind the rendering interface.

DOCX sources are parsed at render time because the compiler works on the live
Word XML.  PDF sources are parsed once into a serializable IR (``model``).
"""
from __future__ import annotations

import logging
import tempfile
from pathlib import Path

from tailor.rendering.interface import (
    ParsedDocument,
    RenderResult,
    SourceKind,
    TailoredContent,
)

logger = logging.getLogger(__name__)


class LegacyEngine:
    name = "legacy"
    source_kinds = ("docx", "pdf")

    def parse(self, source: bytes, source_kind: SourceKind) -> ParsedDocument:
        model = None
        if source_kind == "pdf":
            from tailor.compiler.pdf_parser import parse_pdf
            model = parse_pdf(source).to_dict()
        return ParsedDocument(
            engine=self.name, source_kind=source_kind, source=source, model=model,
        )

    def render(
        self,
        document: ParsedDocument,
        content: TailoredContent,
        classification: dict | None = None,
    ) -> RenderResult:
        if document.engine != self.name:
            raise ValueError(
                f"Document was parsed by engine {document.engine!r}, not {self.name!r}"
            )
        cls_output = _load_classification(classification)

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            output_path = Path(tmp) / "output.docx"
            if document.source_kind == "pdf":
                updated = self._render_pdf_source(document, content, cls_output, output_path)
            else:
                updated = self._render_docx_source(document, content, cls_output, output_path)
            return RenderResult(
                docx=output_path.read_bytes(),
                engine=self.name,
                debug_model=updated.to_dict() if updated is not None else None,
            )

    def _render_pdf_source(self, document, content, classification, output_path: Path):
        from tailor.compiler.models import ResumeDocument
        from tailor.compiler.pipeline import compile_resume_from_ir
        from tailor.config import RESUME_TEMPLATE

        if document.model is None:
            raise ValueError("PDF document has no parsed model")
        return compile_resume_from_ir(
            template_ir=ResumeDocument.from_dict(document.model),
            llm_text=_to_llm_sections(content),
            output_path=str(output_path),
            style_template_path=str(RESUME_TEMPLATE),
            classification=classification,
        )

    def _render_docx_source(self, document, content, classification, output_path: Path):
        from tailor.compiler.pipeline import compile_resume
        from tailor.docx.template_fill import has_experience_section, save_doc_from_template

        if document.source is None:
            raise ValueError("DOCX document has no source bytes")
        template_path = output_path.with_name("template.docx")
        template_path.write_bytes(document.source)

        if has_experience_section(str(template_path)):
            return compile_resume(
                str(template_path),
                _to_llm_sections(content),
                str(output_path),
                classification=classification,
            )
        # No experience section found: fill the template from the free text.
        if not content.source_text:
            raise ValueError("This DOCX template can only be filled from source_text")
        return save_doc_from_template(str(template_path), str(output_path), content.source_text)


def _load_classification(classification: dict | None):
    """Parse the classification; an unreadable one must never block rendering."""
    if not classification:
        return None
    try:
        from tailor.compiler.classification_models import ClassificationOutput
        return ClassificationOutput.from_dict(classification)
    except Exception as exc:
        logger.warning("Failed to parse classification for rendering: %s", exc)
        return None


def _to_llm_sections(content: TailoredContent) -> list:
    """Build fresh compiler sections; the compiler may modify them while rendering."""
    from tailor.compiler.text_parser import LlmRole, LlmSection

    return [
        LlmSection(
            heading=s.heading,
            semantic_type=s.semantic_type,
            body_lines=list(s.body_lines),
            roles=[
                LlmRole(header=r.header, meta_lines=list(r.meta_lines), bullets=list(r.bullets))
                for r in s.roles
            ],
        )
        for s in content.sections
    ]
