"""The flow engine behind the rendering interface."""
from __future__ import annotations

import logging
from typing import Callable

from tailor.rendering.engines.flow.model import Columns
from tailor.rendering.interface import ParsedDocument, RenderResult, SourceKind, TailoredContent

log = logging.getLogger(__name__)


class FlowEngine:
    """PDF sources only.  The PDF is read at render time, so nothing is cached.

    *to_pdf* lays a DOCX out.  It is used only for documents with a sidebar,
    to see whether the tailored text needs more pages than the original.
    """

    name = "flow"
    source_kinds = ("pdf",)

    def __init__(self, to_pdf: Callable[[bytes], bytes] | None = None) -> None:
        if to_pdf is None:
            from tailor.rendering.pdf import docx_to_pdf_bytes as to_pdf
        self._to_pdf = to_pdf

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
        from tailor.rendering.engines.flow.pdf_reader import read_pdf
        from tailor.rendering.engines.flow.placement import place_content, sidebars

        if document.engine != self.name:
            raise ValueError(f"Document was parsed by engine {document.engine!r}, not {self.name!r}")
        if document.source is None:
            raise ValueError("The flow engine needs the source PDF")
        layout = read_pdf(document.source)
        candidates = sidebars(layout)        # before the jobs are replaced
        place_content(layout, content)
        docx = write_docx(layout)
        if not candidates:
            return RenderResult(docx=docx, engine=self.name)

        # Columns are written as a table, whose page breaks can separate a
        # heading from its text and lose the artwork beside it.  When the text
        # runs over more than one page, the sidebar floats beside the other
        # column instead, which then breaks like ordinary text.  A floating
        # sidebar cannot continue on the next page, so only a sidebar that
        # fits on one page floats.
        pdf = self._lay_out(docx)
        if pdf is None or _pages(pdf) < 2:
            return RenderResult(docx=docx, engine=self.name, pdf=pdf)
        fitting = [
            (block, side) for block, side in candidates
            if _on_one_page(pdf, block.columns[side])
            # A table cannot stand beside the floating sidebar.
            and not any(isinstance(b, Columns) for b in block.columns[1 - side].blocks)
        ]
        if not fitting:
            return RenderResult(docx=docx, engine=self.name, pdf=pdf)
        for block, sidebar in fitting:
            block.sidebar = sidebar
        docx = write_docx(layout)
        return RenderResult(docx=docx, engine=self.name, pdf=self._lay_out(docx))

    def _lay_out(self, docx: bytes) -> bytes | None:
        try:
            return self._to_pdf(docx)
        except Exception as exc:          # no LibreOffice: keep the table layout
            log.warning("Flow engine could not lay out the DOCX (%s); columns stay a table", exc)
            return None


def _on_one_page(pdf: bytes, column) -> bool:
    """True when the first and the last words of *column* are on the same page of *pdf*."""
    import fitz

    from tailor.rendering.engines.flow.model import iter_flows

    words = " ".join(p.text for f in iter_flows(column.blocks) for p in f.paragraphs).split()
    if len(words) < 2:
        return True
    head, tail = words[:3], words[-3:]
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        pages = [
            [w[4] for w in page.get_text("words", sort=True) if column.x0 - 3 <= w[0] and w[2] <= column.x1 + 3]
            for page in doc
        ]

    def page_of(sequence: list[str]) -> set[int]:
        n = len(sequence)
        return {i for i, page in enumerate(pages) for k in range(len(page) - n + 1) if page[k:k + n] == sequence}

    first, last = page_of(head), page_of(tail)
    return bool(first) and first == last


def _pages(pdf: bytes) -> int:
    import fitz

    with fitz.open(stream=pdf, filetype="pdf") as doc:
        return len(doc)
