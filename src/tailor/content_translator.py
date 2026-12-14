"""Translate the LLM's free-text resume into structured content for rendering.

This is the only place that knows the resume arrives as free text.  When the
LLM returns structured output, only this module has to change.
"""
from __future__ import annotations

import re

from tailor.rendering import ContentBlock, ContentLine, ContentRole, ContentSection, TailoredContent

_BULLET = re.compile(r"^\s*[-*•●▪–]\s*(?=\S)")
_LABEL = re.compile(r"^[A-Z][\w &/-]{2,28}:\s")
_TECH_LABEL = re.compile(
    r"^(?:[\w ]{0,14}\b)?(?:tech(?:nical|nology)?\s*stack|technologies|tools|stack|environment)\b[^:]{0,12}:",
    re.IGNORECASE,
)
_LETTER_SPACED = re.compile(r"(?:\S\s{1,3}){3,}\S")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_SENTENCE_WORDS = 9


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
        blocks=_blocks(text),
    )


def _blocks(text: str) -> list[ContentBlock]:
    from tailor.compiler.text_parser import parse_llm_output

    # "S K I L L S" hides a heading from the parser.
    lines = [_collapse_letter_spacing(line) for line in text.splitlines()]
    # The parser drops bullet marks, so bullets are recognised from the text.
    bullets = {_key(line) for line in lines if _BULLET.match(line)}
    return [
        ContentBlock(s.heading, s.semantic_type, _lines(s, bullets))
        for s in parse_llm_output("\n".join(lines))
    ]


def _collapse_letter_spacing(line: str) -> str:
    stripped = line.strip()
    if not _LETTER_SPACED.fullmatch(stripped):
        return line
    return " ".join(re.sub(r"\s", "", part) for part in re.split(r"\s{2,}", stripped))


def _key(line: str) -> str:
    return re.sub(r"\W", "", line.lower())


def _lines(section, bullets: set[str]) -> list[ContentLine]:
    if section.semantic_type != "experience":
        texts = section.body_lines + [
            t for r in section.roles for t in [r.header, *r.meta_lines, *r.bullets]
        ]
        return [ContentLine("text", _BULLET.sub("", t).strip()) for t in texts if _key(t)]
    lines = [_experience_line(t, bullets) for t in section.body_lines if _key(t)]
    for role in section.roles:
        lines.append(ContentLine("identity", role.header.strip()))
        lines += [_experience_line(t, bullets) for t in role.meta_lines + role.bullets if _key(t)]
    return lines


def _experience_line(text: str, bullets: set[str]) -> ContentLine:
    clean = _BULLET.sub("", text).strip()
    if _TECH_LABEL.match(clean):
        return ContentLine("labelled", clean)
    if _key(text) in bullets:
        return ContentLine("bullet", clean)
    if _LABEL.match(clean) and not _YEAR.search(clean[:40]):
        return ContentLine("labelled", clean)
    if len(clean.split()) >= _SENTENCE_WORDS and not _YEAR.search(clean):
        return ContentLine("intro", clean)
    return ContentLine("identity", clean)
