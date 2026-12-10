"""Flow engine: PDF geometry turned into a natively flowing DOCX.

    pdf_reader   PDF page -> paragraphs with exact positions, columns, artwork
    placement    tailored content -> the paragraphs it replaces
    docx_writer  model -> DOCX

Each column becomes ordinary Word text whose line heights, gaps and indents
are measured from the PDF's baselines, so it looks like the source but still
wraps and moves when the text changes.  Artwork is pinned to the page or
attached to the paragraph it belongs to.
"""
from tailor.rendering.engines.flow.engine import FlowEngine

__all__ = ["FlowEngine"]
