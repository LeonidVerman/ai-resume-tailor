"""Translate the LLM's free-text resume into structured content for rendering.

This is the only place that knows the resume arrives as free text.  When the
LLM returns structured output, only this module has to change.
"""
from __future__ import annotations

from tailor.rendering import ContentRole, ContentSection, TailoredContent


def translate_resume_text(text: str) -> TailoredContent:
    from tailor.compiler.text_parser import parse_llm_output
    from tailor.docx.template_fill import _sanitize_xml_text

    text = _sanitize_xml_text(text)
    return TailoredContent(
        sections=[
            ContentSection(
                heading=s.heading,
                semantic_type=s.semantic_type,
                body_lines=list(s.body_lines),
                roles=[
                    ContentRole(
                        header=r.header,
                        meta_lines=list(r.meta_lines),
                        bullets=list(r.bullets),
                    )
                    for r in s.roles
                ],
            )
            for s in parse_llm_output(text)
        ],
        source_text=text,
    )
