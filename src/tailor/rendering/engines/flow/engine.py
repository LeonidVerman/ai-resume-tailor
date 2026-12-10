"""The flow engine behind the rendering interface."""
from __future__ import annotations

from tailor.rendering.interface import ParsedDocument, RenderResult, SourceKind, TailoredContent


class FlowEngine:
    """PDF sources only.  The PDF is read at render time, so nothing is cached."""

    name = "flow"
    source_kinds = ("pdf",)

    def parse(self, source: bytes, source_kind: SourceKind) -> ParsedDocument:
        if source_kind != "pdf":
            raise ValueError("The flow engine renders PDF resumes only")
        return ParsedDocument(engine=self.name, source_kind=source_kind, source=source)

    def render(
        self,
        document: ParsedDocument,
        content: TailoredContent,
        classification: dict | None = None,
    ) -> RenderResult:
        from tailor.rendering.engines.flow.docx_writer import write_docx
        from tailor.rendering.engines.flow.fitting import fit_pages, text_height
        from tailor.rendering.engines.flow.pdf_reader import read_pdf
        from tailor.rendering.engines.flow.placement import place_content

        if document.engine != self.name:
            raise ValueError(f"Document was parsed by engine {document.engine!r}, not {self.name!r}")
        if document.source is None:
            raise ValueError("The flow engine needs the source PDF")
        layout = read_pdf(document.source)
        heights = [text_height(group.blocks) for group in layout.groups]
        place_content(layout, content)
        fit_pages(layout, heights)
        return RenderResult(docx=write_docx(layout), engine=self.name)
