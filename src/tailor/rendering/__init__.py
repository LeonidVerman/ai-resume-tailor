"""Resume rendering library: parse a document, replace its content, render it.

    engine = get_engine()
    document = engine.parse(source_bytes, "pdf")
    result = engine.render(document, content)      # content: TailoredContent
    pdf = result.pdf or docx_to_pdf_bytes(result.docx)

The library knows nothing about the LLM, the backend or the CLI.  Callers turn
whatever the LLM returned into ``TailoredContent`` first
(see ``tailor.content_translator``).
"""
from tailor.rendering.interface import (
    ContentBlock,
    ContentLine,
    ContentRole,
    ContentSection,
    ParsedDocument,
    RenderingEngine,
    RenderResult,
    SourceKind,
    TailoredContent,
)
from tailor.rendering.pdf import docx_to_pdf_bytes
from tailor.rendering.registry import DEFAULT_ENGINE, ENGINE_FOR_SOURCE, engine_for, get_engine

__all__ = [
    "ContentBlock",
    "ContentLine",
    "ContentRole",
    "ContentSection",
    "DEFAULT_ENGINE",
    "ENGINE_FOR_SOURCE",
    "ParsedDocument",
    "RenderingEngine",
    "RenderResult",
    "SourceKind",
    "TailoredContent",
    "docx_to_pdf_bytes",
    "engine_for",
    "get_engine",
]
