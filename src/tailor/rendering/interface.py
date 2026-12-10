"""Public types of the rendering library and the interface every engine implements."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Protocol

SourceKind = Literal["docx", "pdf"]


# ── Content: what the resume should say ────────────────────────────────────

@dataclass
class ContentRole:
    """One job inside an experience section."""
    header: str
    meta_lines: list[str] = field(default_factory=list)
    bullets: list[str] = field(default_factory=list)


@dataclass
class ContentSection:
    """One resume section.  Experience sections use ``roles``, others ``body_lines``."""
    heading: str
    semantic_type: str
    body_lines: list[str] = field(default_factory=list)
    roles: list[ContentRole] = field(default_factory=list)


@dataclass
class TailoredContent:
    """New text for a resume, independent of any document or engine.

    ``source_text`` is the free text the sections were translated from.  The
    legacy engine needs it for DOCX templates in which it finds no experience
    section; other engines should not rely on it.
    """
    sections: list[ContentSection]
    source_text: str = ""


# ── Documents ──────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ParsedDocument:
    """A source document as prepared by one engine.

    ``model`` is private to the engine named in ``engine``: callers may store it
    (it is JSON-serializable) and hand it back, but must not look inside.
    """
    engine: str
    source_kind: SourceKind
    source: bytes | None = None
    model: dict | None = None


@dataclass(frozen=True)
class RenderResult:
    docx: bytes
    engine: str
    # Engine-specific state after rendering, for debug output only.
    debug_model: dict | None = None


# ── Engine ─────────────────────────────────────────────────────────────────

class RenderingEngine(Protocol):
    name: str

    def parse(self, source: bytes, source_kind: SourceKind) -> ParsedDocument:
        """Prepare a source document for rendering."""
        ...

    def render(
        self,
        document: ParsedDocument,
        content: TailoredContent,
        classification: dict | None = None,
    ) -> RenderResult:
        """Return *document* with its text replaced by *content*, as DOCX.

        ``classification`` is optional information about the document's
        structure; an engine may ignore it.
        """
        ...
