"""Tighten the layout when tailored text is longer than the space it had."""
from __future__ import annotations

import functools
import math
from dataclasses import replace

from tailor.rendering.engines.flow.model import Columns, Flow, FlowDocument, PageGroup, Paragraph, Run

# Steps from looser to tighter: (gaps, line height, change of the font size)
_STEPS = (
    (0.85, 1.0, 0.0), (0.7, 0.97, 0.0), (0.6, 0.94, 0.0), (0.6, 0.94, -0.5), (0.5, 0.9, -0.5), (0.5, 0.9, -1.0),
)
_MIN_FONT = 8.0
_MIN_LINE = 1.1              # line height relative to the font size
_BODY_FONT_MAX = 12.5        # larger text is a name or heading and keeps its size
_SAFETY = 1.02               # wrapping is estimated, so plan for slightly more text

_METRICS = {
    "Times New Roman": ("tiro", 1.0), "Cambria": ("tiro", 1.07), "Georgia": ("tiro", 1.13),
    "Calibri": ("helv", 0.9), "Arial": ("helv", 1.0), "Verdana": ("helv", 1.17), "Courier New": ("cour", 1.0),
    "Trebuchet MS": ("helv", 0.96), "Segoe UI": ("helv", 0.98), "Tahoma": ("helv", 0.96), "Corbel": ("helv", 0.92),
}


@functools.lru_cache(maxsize=4096)
def _word_width(word: str, font: str, bold: bool) -> float:
    """Width of *word* at size 1."""
    import fitz

    base, factor = _METRICS.get(font, ("helv", 1.0))
    name = {"helv": "hebo", "tiro": "tibo", "cour": "cobo"}[base] if bold else base
    return factor * fitz.get_text_length(word, name, 1)


def line_count(p: Paragraph) -> int:
    """Estimated number of lines of *p*."""
    room = max(p.wrap_x - p.text_x, 20.0)
    if p.align == "center":
        room = max(2 * (p.wrap_x - p.center_x), 20.0)
    lines, x = 1, 0.0
    for run in p.runs:
        style = run.style
        space = _word_width(" ", style.font, style.bold) * style.size
        for word in run.text.replace("\t", " ").split(" "):
            width = _word_width(word, style.font, style.bold) * style.size
            if x and x + width > room:
                lines, x = lines + 1, 0.0
            x += width + (space if word else 0.0)
    return lines if not p.tabs else 1


def text_height(blocks: list) -> float:
    """Estimated height of *blocks*."""
    total = 0.0
    for block in blocks:
        if isinstance(block, Columns):
            total += max(text_height(c.blocks) for c in block.columns)
        else:
            total += sum(p.gap + line_count(p) * p.line_height for p in block.paragraphs)
    return total


def fit_pages(document: FlowDocument, original: list[float]) -> None:
    """Tighten each group until it needs no more pages than before, if possible.

    When even the tightest step is not enough, the text gets its normal spacing
    and simply continues on another page.
    """
    for group, before in zip(document.groups, original):
        page = group.height - document.top - document.bottom
        available = page * max(1, math.ceil((before - 0.02 * page) / page))
        if _SAFETY * text_height(group.blocks) <= available:
            continue
        for step in _STEPS:
            tighter = _tightened(group, *step)
            if _SAFETY * text_height(tighter) <= available:
                group.blocks = tighter
                break


def _tightened(group: PageGroup, gaps: float, lines: float, font: float) -> list:
    """Tighter copy of the blocks.

    The space above each column stays: it keeps the text clear of artwork that
    is fixed to the page.
    """
    def paragraph(p: Paragraph, first: bool) -> Paragraph:
        if p.top - 1 < group.header_bottom:
            return p
        # Keeps the distance across the lower edge of the header artwork, too.
        first = first or p.top - p.gap < group.header_bottom
        size = p.style.size
        body = size <= _BODY_FONT_MAX
        change = font if body and size + font >= _MIN_FONT else 0.0
        runs = [Run(r.text, replace(r.style, size=r.style.size + change)) for r in p.runs] if change else p.runs
        line_height = max(p.line_height * lines * (size + change) / size, min(p.line_height, _MIN_LINE * (size + change)))
        return replace(
            p, runs=runs, gap=p.gap if first else p.gap * gaps, line_height=line_height if body else p.line_height,
            bullet_style=replace(p.bullet_style, size=p.bullet_style.size + change)
            if change and p.bullet_style else p.bullet_style,
        )

    def block(b):
        if isinstance(b, Flow):
            paragraphs = [paragraph(p, i == 0) for i, p in enumerate(b.paragraphs)]
            for above, p, old in zip(paragraphs, paragraphs[1:], b.paragraphs[1:]):
                # A rule under a heading must not run through the next line.
                p.gap = max(p.gap, min(above.rule_room(above.line_height), old.gap))
            return replace(b, paragraphs=paragraphs)
        return Columns([replace(c, blocks=[block(x) for x in c.blocks]) for c in b.columns])

    return [block(b) for b in group.blocks]
