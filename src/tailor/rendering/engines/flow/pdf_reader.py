"""PDF -> FlowDocument: columns, paragraphs and their exact geometry."""
from __future__ import annotations

import itertools
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field, replace

from tailor.rendering.engines.flow.artwork import read_artwork
from tailor.rendering.engines.flow.bullets import measure_bullets
from tailor.rendering.engines.flow.fonts import font_family, is_bold, is_italic
from tailor.rendering.engines.flow.model import (
    Art, Column, Columns, Flow, FlowDocument, PageGroup, Paragraph, Run, Style, TabStop, iter_flows,
)

# Word and LibreOffice both put the baseline this far down a line of exact height.
BASELINE = 0.8
_DEFAULT_LINE = 1.2             # line height of a single line, relative to the font size

_BULLETS = set("•●▪■◦‣∙·○►▶➢❖✓–-*▪⁃")
_ROUND_BULLETS = set("●∙·•")
_INVISIBLE = re.compile("[​‌‍﻿­]")
_PAGE_NUMBER = re.compile(r"^(page\s*)?\d+(\s*(of|/)\s*\d+)?$", re.IGNORECASE)

# Text that starts a new item, however full the line above is.
_NEW_ITEM = re.compile(
    r"^(\+?\(?\d[\d\s().-]{6,}$|\S+@\S+\.\w|https?://|www\.|[\w-]+\.(com|org|net|io|me|ca)\b|\d{1,2}[.)]\s|[A-Z][\w &/]{1,24}:\s"
    r"|(19|20)\d\d\s*[-–—]|(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\.?\s+(19|20)\d\d)",
    re.IGNORECASE,
)
_SPACED_ADDRESS = re.compile(r"(www|https?:)\s*[./][\w\s./-]+|[\w.-][\w\s.-]*@[\w\s.-]+")
_YEAR_TEXT = re.compile(r"\b(19|20)(\d\d|XX)\b")
_PHONE = re.compile(r"\d{3}[\s.)-]+\d{3}")
_CONTINUES = re.compile(r"([,&/(–-]|\b(and|or|of|the|a|an|to|in|for|with|on|at|by|from|as|that|which))$")
_ICON_FONT = re.compile(r"awesome|icon|glyph|dingbat|webdings", re.IGNORECASE)

_ICON = (5.0, 24.0)
_MIN_GUTTER = 7.0
_MAX_COLUMN_DEPTH = 3
_TRACKING = (0.02, 0.25)
_BLANKS = re.compile(r"(?<=\S) {6,}(?=\S)")   # blanks that move text to the next column
_FOOT = 0.8                     # rules below all text and this far down the page close it
_FOOT_GAP = 24.0        # letter spacing, relative to the font size


@dataclass
class _Span:
    text: str
    x0: float
    x1: float
    size: float
    style: Style


@dataclass
class _Fragment:
    """Text on one baseline without a wide gap."""
    spans: list[_Span]
    baseline: float
    y0: float
    y1: float
    has_icon: bool = False        # an icon stands in front of it

    @property
    def x0(self) -> float: return self.spans[0].x0
    @property
    def x1(self) -> float: return self.spans[-1].x1
    @property
    def size(self) -> float: return max(s.size for s in self.spans)
    @property
    def text(self) -> str: return "".join(s.text for s in self.spans).strip()


@dataclass
class _Row:
    """Fragments that share a baseline within one column."""
    fragments: list[_Fragment]

    @property
    def x0(self) -> float: return self.fragments[0].x0
    @property
    def x1(self) -> float: return max(f.x1 for f in self.fragments)
    @property
    def baseline(self) -> float: return statistics.median(f.baseline for f in self.fragments)
    @property
    def size(self) -> float: return max(f.size for f in self.fragments)


@dataclass
class _Draft:
    """A paragraph while its lines are still being collected."""
    rows: list[_Row]
    runs: list[Run]
    text_x: float
    bullet: str = ""
    bullet_x: float = 0.0
    bullet_style: Style | None = None
    tab_fragments: list[_Fragment] = field(default_factory=list)
    centered: bool = False


def read_pdf(data: bytes) -> FlowDocument:
    import fitz

    doc = fitz.open(stream=data, filetype="pdf")
    text_free = fitz.open(stream=data, filetype="pdf")
    bullets = _symbol_bullets(doc)
    widths = _width_ratios(doc)
    read = [_read_fragments(page, bullets, widths) for page in doc]
    fragments = [r[0] for r in read]
    copies = _copies_of_first_page(fragments)
    if not copies:
        _drop_running_text(fragments, [p.rect.height for p in doc])
    if not any(fragments):
        raise RuntimeError("The PDF contains no text (it may be a scan).")

    pages = [p for p in zip(doc, text_free, fragments, (r[1] for r in read)) if p[2]]
    left = min(f.x0 for p in pages for f in p[2])
    right = max(f.x1 for p in pages for f in p[2])
    width, height = doc[0].rect.width, doc[0].rect.height
    tops = [min(f.y0 for f in p[2]) for p in pages]
    lowest = max(f.y1 for p in pages for f in p[2])
    top = max(0.0, min(tops) - 3)

    groups = []
    for number, (page, blank, frs, icons) in enumerate(pages):
        blank.add_redact_annot(blank.rect)
        blank.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
            text=fitz.PDF_REDACT_TEXT_REMOVE,
        )
        art, dots = read_artwork(page, blank, [(f.x0, f.x1, f.baseline, f.size) for f in frs])
        art = _drop_drawn_text(frs, _take_underlines(frs, art))
        for icon in icons:
            png = page.get_pixmap(clip=icon, dpi=200).tobytes("png")
            art.append(Art(icon.x0, icon.y0, icon.width, icon.height, len(art) + 1, png=png))
        for f in frs:
            f.has_icon = any(
                _ICON[0] < max(a.width, a.height) <= _ICON[1] and 0 < f.x0 - a.x - a.width < 1.6 * f.size
                and abs(a.y + a.height / 2 - f.baseline + 0.35 * f.size) < 0.6 * f.size for a in art
            )
        groups.append(_read_page(page, frs, art, dots, left, max(right, min(width - left, width - 18)), top))
        for flow in iter_flows(groups[-1].blocks):
            for p in flow.paragraphs:
                p.page = number
    return FlowDocument(
        groups=groups if copies else _join_pages(groups),
        left=min([left] + [_leftmost(g) for g in groups]),
        right=max(right, min(width - left, width - 18)),
        top=top,
        # A single page gets room to spare, so that rounding cannot push its last line out.
        bottom=max(
            [6.0, min(36.0, height - lowest - 2) - (14 if len(pages) == 1 else 0)]
            + [height - min(p.top for f in g.fixed for p in f.paragraphs) + 4 for g in groups if g.fixed]
            + [g.foot_room for g in groups]
        ),
    )


def _leftmost(group: PageGroup) -> float:
    return min(
        min(p.text_x, p.bullet_x if p.bullet else p.text_x)
        for flow in iter_flows(group.blocks) for p in flow.paragraphs
    )


# ── Text ───────────────────────────────────────────────────────────────────

def _symbol_bullets(doc) -> set[tuple[str, str, int]]:
    """(font, character, x) of symbol font glyphs that are used as bullets.

    Unknown characters all look the same, so the position tells bullets from icons.
    """
    import fitz

    uses: Counter = Counter()
    for page in doc:
        for block in page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    if _is_unreadable(span) and span["bbox"][0] < 0.5 * page.rect.width:
                        uses[span["font"], span["text"].strip(), round(span["bbox"][0])] += 1
    return {glyph for glyph, count in uses.items() if count >= 3}


def _width_ratios(doc) -> dict[str, float]:
    """Width of the text of each font family relative to Helvetica, over the whole document.

    One ratio per family keeps all its text in the same substitute font.
    """
    import fitz

    helvetica = fitz.Font("helv")
    totals: dict[str, list[float]] = {}
    for page in doc:
        for block in page.get_text("dict")["blocks"]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    if len(span["text"].strip()) >= 4 and not _is_unreadable(span):
                        total = totals.setdefault(_family_key(span["font"]), [0.0, 0.0])
                        total[0] += span["bbox"][2] - span["bbox"][0]
                        total[1] += helvetica.text_length(span["text"], span["size"])
    return {key: width / reference for key, (width, reference) in totals.items() if reference}


def _span_metrics(page) -> dict[tuple[float, float], tuple[float, tuple[float, float] | None]]:
    """(letter spacing, left and right edge of the visible letters) of each span, by its origin.

    Letter spacing is the distance from one letter to the next beyond the
    letter's own width.  Only spacing that most letters share counts; anything
    else is kerning or a font with unusual widths.
    """
    result: dict[tuple[float, float], tuple[float, tuple[float, float] | None]] = {}
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                chars = span["chars"]
                visible = [c for c in chars if not c["c"].isspace()]
                ink = (visible[0]["bbox"][0], visible[-1]["bbox"][2]) if visible else None
                key = round(span["origin"][0], 1), round(span["origin"][1], 1)
                result[key] = (0.0, ink)
                gaps = [
                    b["origin"][0] - a["origin"][0] - (a["bbox"][2] - a["bbox"][0])
                    for a, b in zip(chars, chars[1:]) if not a["c"].isspace() and not b["c"].isspace()
                ]
                if len(gaps) < 3:
                    continue
                typical = statistics.median(gaps)
                size = span["size"]
                if (
                    _TRACKING[0] * size <= abs(typical) <= _TRACKING[1] * size and abs(typical) >= 0.25
                    and sum(abs(g - typical) < 0.3 for g in gaps) >= 0.6 * len(gaps)
                ):
                    result[key] = (round(typical, 2), ink)
    return result


def _family_key(font: str) -> str:
    return re.split(r"[-,]", re.sub(r"^[A-Z]{6}\+", "", font), maxsplit=1)[0]


def _read_fragments(page, bullets: set[tuple[str, str, int]], widths: dict[str, float]) -> tuple[list[_Fragment], list]:
    """Return (text, boxes of icon font glyphs)."""
    import fitz

    links = [(fitz.Rect(l["from"]), l["uri"]) for l in page.get_links() if l.get("uri")]
    helvetica = fitz.Font("helv")
    metrics = _span_metrics(page)
    result: list[_Fragment] = []
    icons: list = []
    for block in page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)["blocks"]:
        for line in block.get("lines", []):
            if abs(line["dir"][1]) > 0.01:
                continue  # rotated text
            current: list[dict] = []
            for span in line["spans"]:
                span["text"] = _INVISIBLE.sub("", span["text"]).replace(" ", " ")
                if not span["text"]:
                    continue
                if _is_unreadable(span):
                    box = fitz.Rect(span["bbox"])
                    if (span["font"], span["text"].strip(), round(box.x0)) in bullets:
                        span["text"] = "• "     # bullet of a symbol font
                    else:
                        icons.append(box)
                        _add_fragment(result, current, links, helvetica, widths)
                        current = []
                        continue
                width = span["bbox"][2] - span["bbox"][0]
                is_gap = not span["text"].strip() and width > 2.5 * span["size"]
                if is_gap or (current and (
                    span["bbox"][0] - current[-1]["bbox"][2] > 1.5 * span["size"]
                    or _spaces_between(current[-1].get("raw", current[-1]["text"]), span["text"]) > 5
                )):
                    _add_fragment(result, current, links, helvetica, widths)
                    current = []
                if not is_gap:
                    span["tracking"], ink = metrics.get(
                        (round(span["origin"][0], 1), round(span["origin"][1], 1)), (0.0, None),
                    )
                    text = span["text"]
                    if ink and text.strip() not in _BULLETS and (
                        text.startswith("  ") or text.endswith("  ")
                    ):
                        # Blanks that move text can be wider than they look; the letters show where it is.
                        y0, y1 = span["bbox"][1], span["bbox"][3]
                        span["raw"], span["text"] = span["text"], span["text"].strip()
                        span["bbox"] = (ink[0], y0, ink[1], y1)
                    *finished, last = _split_at_blanks(span, helvetica)
                    for piece in finished:
                        _add_fragment(result, current + [piece], links, helvetica, widths)
                        current = []
                    current.append(last)
            _add_fragment(result, current, links, helvetica, widths)
    for before, f in zip(result, result[1:]):
        # Blanks at the start of a piece can lie under the text before it.
        if (
            abs(f.baseline - before.baseline) < 0.5 and before.x0 < f.x0 < before.x1 < f.x1
            and before.x1 - f.x0 < 2 * f.size and f.spans[0].x1 > before.x1
        ):
            f.spans[0] = replace(f.spans[0], x0=before.x1)
    return _drop_overprints(result), icons


def _split_at_blanks(span: dict, helvetica) -> list[dict]:
    """A span with a long run of blanks inside is two pieces of text, such as two grid cells."""
    match = _BLANKS.search(span["text"])
    if not match:
        return [span]
    text = span["text"]
    x0, x1 = span["bbox"][0], span["bbox"][2]
    scale = (x1 - x0) / max(helvetica.text_length(text, span["size"]), 1e-6)
    end = x0 + scale * helvetica.text_length(text[:match.start()], span["size"])
    cut = x0 + scale * helvetica.text_length(text[:match.end()], span["size"])
    first = dict(span, text=text[:match.start()], bbox=(x0, span["bbox"][1], end, span["bbox"][3]))
    second = dict(span, text=text[match.end():], bbox=(cut, span["bbox"][1], x1, span["bbox"][3]),
                  origin=(cut, span["origin"][1]))
    return [first, *_split_at_blanks(second, helvetica)]


def _drop_overprints(fragments: list[_Fragment]) -> list[_Fragment]:
    """Text printed twice with a tiny offset is meant to look bold."""
    kept: list[_Fragment] = []
    for f in fragments:
        twin = next((
            k for k in kept
            if abs(k.baseline - f.baseline) < 1.5 and abs(k.x0 - f.x0) < 1.5 and k.text == f.text
        ), None)
        if twin is None:
            kept.append(f)
        else:
            twin.spans = [replace(s, style=replace(s.style, bold=True)) for s in twin.spans]
    return kept


def _drop_drawn_text(fragments: list[_Fragment], art: list[Art]) -> list[Art]:
    """Outlines of letters drawn over the text itself are meant to make it look bold."""
    kept = []
    for item in art:
        text = next((
            f for f in fragments
            if item.png and item.height <= 1.2 * f.size and len(f.text) > 2
            and abs(item.x - f.x0) < 3 and abs(item.x + item.width - f.x1) < 5
            and f.baseline - 1.1 * f.size < item.y + item.height / 2 < f.baseline
        ), None)
        if text is None:
            kept.append(item)
        else:
            text.spans = [replace(s, style=replace(s.style, bold=True)) for s in text.spans]
    return kept


def _is_unreadable(span: dict) -> bool:
    text = span["text"].strip()
    if not text or text in _BULLETS:
        return False
    return bool(_ICON_FONT.search(span["font"])) or all(c == "\ufffd" or "\ue000" <= c <= "\uf8ff" for c in text)


def _add_fragment(result: list[_Fragment], spans: list[dict], links, helvetica, widths: dict[str, float]) -> None:
    while spans and not spans[0]["text"].strip():
        spans = spans[1:]
    while spans and not spans[-1]["text"].strip():
        spans = spans[:-1]
    if not spans:
        return
    main = max(spans, key=lambda s: len(s["text"].strip()))
    result.append(_Fragment(
        spans=_trim([
            _Span(s["text"], s["bbox"][0], s["bbox"][2], s["size"], _style(s, links, widths))
            for s in spans
        ], helvetica),
        baseline=main["origin"][1],
        y0=min(s["bbox"][1] for s in spans),
        y1=max(s["bbox"][3] for s in spans),
    ))


def _spaces_between(before: str, after: str) -> int:
    return len(before) - len(before.rstrip()) + len(after) - len(after.lstrip())


def _trim(spans: list[_Span], helvetica) -> list[_Span]:
    """Cut off blanks that were used to move the text."""
    first, last = spans[0], spans[-1]
    blanks = len(first.text) - len(first.text.lstrip())
    if blanks > 1:
        x0 = max(
            first.x0 + helvetica.text_length(" " * blanks, first.size),
            first.x1 - 1.05 * helvetica.text_length(first.text.lstrip(), first.size),
        )
        spans = [replace(first, text=first.text.lstrip(), x0=min(x0, first.x1 - 1))] + spans[1:]
        last = spans[-1]
    blanks = len(last.text) - len(last.text.rstrip())
    if blanks > 2:
        x1 = last.x1 - helvetica.text_length(" " * blanks, last.size)
        spans = spans[:-1] + [replace(last, text=last.text.rstrip(), x1=max(x1, last.x0 + 1))]
    return spans


def _style(span: dict, links, widths: dict[str, float]) -> Style:
    import fitz

    box = fitz.Rect(span["bbox"])
    ratio = widths.get(_family_key(span["font"]))
    center = fitz.Point((box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2)
    family = font_family(span["font"], span["flags"], ratio)
    return Style(
        font=family,
        size=round(span["size"] * 2) / 2,
        # A semibold family is already heavier; bold on top of it is too heavy.
        bold=is_bold(span["font"], span["flags"]) and not family.endswith("Semibold"),
        italic=is_italic(span["font"], span["flags"]),
        tracking=span.get("tracking", 0.0),
        color=f"{span['color'] & 0xFFFFFF:06X}",
        link=next((uri for rect, uri in links if rect.contains(center)), ""),
    )


def _take_underlines(fragments: list[_Fragment], art: list[Art]) -> list[Art]:
    """Turn lines drawn under text of the same colour into underlined text."""
    remaining = []
    for item in art:
        if item.fill and item.height < 1.6 and 6 < item.width and _underline_words(fragments, item):
            continue
        spans = []
        if item.fill and item.height < 1.6 and item.width > 6:
            spans = [
                (f, i) for f in fragments for i, s in enumerate(f.spans)
                if s.style.color == item.fill and -0.5 <= item.y - f.baseline <= 0.3 * s.size
                and item.x - 3 <= s.x0 and s.x1 <= item.x + item.width + 3
            ]
        covered = sum(f.spans[i].x1 - f.spans[i].x0 for f, i in spans)
        if covered < 0.7 * item.width:
            remaining.append(item)
            continue
        for f, i in spans:
            f.spans[i] = replace(f.spans[i], style=replace(f.spans[i].style, underline=True))
    return remaining


def _underline_words(fragments: list[_Fragment], line: Art) -> bool:
    """Underline the words above *line* when it covers only a part of a longer text."""
    for f in fragments:
        for i, span in enumerate(f.spans):
            if not (
                -0.5 <= line.y - f.baseline <= 0.35 * span.size
                and span.x0 - 1 <= line.x and line.x + line.width <= span.x1 + 1
                and line.width < 0.9 * (span.x1 - span.x0)
            ):
                continue
            scale = (span.x1 - span.x0) / max(_width(span.text), 1e-6)
            pieces: list[_Span] = []
            end = 0
            for word in re.finditer(r"\s*\S+\s*", span.text):
                x0, x1 = (span.x0 + scale * _width(span.text[:at]) for at in (end, word.end()))
                under = line.x - 2 <= (x0 + x1) / 2 <= line.x + line.width + 2
                pieces.append(replace(
                    span, text=word[0], x0=x0, x1=x1,
                    style=replace(span.style, underline=under or span.style.underline),
                ))
                end = word.end()
            f.spans[i:i + 1] = [
                replace(part[0], text="".join(s.text for s in part), x1=part[-1].x1)
                for _, group in itertools.groupby(pieces, key=lambda s: s.style.underline)
                for part in [list(group)]
            ]
            return True
    return False


def _copies_of_first_page(pages: list[list[_Fragment]]) -> bool:
    """True for template files that show the same resume in several colours."""
    keys = [{_key(f.text) for f in fragments} - {""} for fragments in pages]
    return len(pages) > 1 and all(len(k & keys[0]) >= 0.9 * max(len(k), len(keys[0]), 1) for k in keys[1:])


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9@]", "", text.lower())


def _drop_running_text(pages: list[list[_Fragment]], heights: list[float]) -> None:
    """Remove page numbers, and headers that later pages repeat from page 1.

    Page 1 keeps its header: it holds the candidate's name and contacts.
    """
    if len(pages) < 2:
        return
    header = {_key(f.text) for f in pages[0] if f.y0 < 0.2 * heights[0]} - {""}
    for number, (fragments, height) in enumerate(zip(pages, heights)):
        fragments[:] = [
            f for f in fragments
            if not (_PAGE_NUMBER.match(f.text) and (f.y0 > 0.9 * height or f.y1 < 0.08 * height))
            and not (number > 0 and f.y0 < 0.2 * height and _key(f.text) in header)
        ]


# ── Columns ────────────────────────────────────────────────────────────────

def _split_bands(fragments: list[_Fragment], rules: list[float], x0: float, x1: float) -> list:
    """Split at the full-width rules of the page, then into columns."""
    if len(rules) < 3:
        return _split_blocks(fragments, x0, x1)
    blocks: list = []
    edges = [float("-inf"), *sorted({*rules, *(_above_heading(fragments, y) for y in rules)}), float("inf")]
    for upper, lower in zip(edges, edges[1:]):
        band = [f for f in fragments if upper <= (f.y0 + f.y1) / 2 < lower]
        for block in _split_blocks(band, x0, x1, banded=True):
            if isinstance(block, tuple) and blocks and isinstance(blocks[-1], tuple):
                blocks[-1] = (blocks[-1][0] + block[0], x0, x1)
            else:
                blocks.append(block)
    return blocks


def _above_heading(fragments: list[_Fragment], rule: float) -> float:
    """Move the split above a single line that the rule underlines."""
    above = sorted((f for f in fragments if f.baseline < rule), key=lambda f: f.baseline)
    if len(above) < 2:
        return rule
    heading, before = above[-1], above[-2]
    if (
        rule - heading.baseline < 0.9 * heading.size and len(heading.text.split()) <= 4
        and heading.y0 - before.y1 > rule - heading.baseline
    ):
        return heading.y0 - 0.5
    return rule


def _split_blocks(
    fragments: list[_Fragment], x0: float, x1: float, depth: int = 0, banded: bool = False,
) -> list:
    """Split into blocks from top to bottom: raw flows and side-by-side columns.

    In a *banded* region, set off by rules, one line beside others is enough for
    a column: a heading left of its text.
    """
    if not fragments:
        return []
    gutter = _find_gutter(fragments, x0, banded) if depth < _MAX_COLUMN_DEPTH else None
    if gutter is None:
        return [(fragments, x0, x1)]
    left_end, right_start, top, bottom = gutter
    above = [f for f in fragments if f.y1 <= top + 1 and f.y0 < top]
    below = [f for f in fragments if f.y0 >= bottom - 1]
    beside = [f for f in fragments if f not in above and f not in below]
    boundary = right_start - 1
    columns = []
    for part, a, b in (
        ([f for f in beside if f.x0 < boundary], x0, right_start - 3),
        ([f for f in beside if f.x0 >= boundary], right_start, x1),
    ):
        columns.append((a, b, _split_blocks(part, a, b, depth + 1, banded)))
    return (
        _split_blocks(above, x0, x1, depth + 1, banded)
        + [columns]
        + _split_blocks(below, x0, x1, depth + 1, banded)
    )


def _find_gutter(
    fragments: list[_Fragment], x0: float, banded: bool,
) -> tuple[float, float, float, float] | None:
    """Best vertical gap between two columns: (left end, right start, top, bottom)."""
    if len(fragments) < (3 if banded else 6):
        return None
    best, best_score = None, 0.0
    for start in sorted({round(f.x0) for f in fragments}):
        if start <= x0 + 40:
            continue
        x = start - 1.5
        crossing = sorted((f.y0, f.y1) for f in fragments if f.x0 < x - 0.5 and f.x1 > x - 4)
        edges = [float("-inf")] + [y for pair in crossing for y in pair] + [float("inf")]
        for upper, lower in zip(edges[::2], edges[1::2]):
            band = [f for f in fragments if f.y0 >= upper - 1 and f.y1 <= lower + 1]
            left = [f for f in band if f.x1 <= x]
            right = [f for f in band if f.x0 >= x - 0.6]
            if not _are_columns(left, right, banded):
                continue
            left_end, right_start = max(f.x1 for f in left), min(f.x0 for f in right)
            gap = right_start - left_end
            if gap < _MIN_GUTTER:
                continue
            score = 2 * min(len(left), len(right)) + 0.5 * len(band) + 0.1 * min(gap, 40)
            if score > best_score:
                best_score = score
                top = _columns_top(left, right, upper)
                best = (left_end, right_start, top, max(f.y1 for f in band))
    return best


def _columns_top(left: list[_Fragment], right: list[_Fragment], text_above: float) -> float:
    """Top of the columns.

    The short last line of a paragraph above them does not cross the gutter,
    but belongs to that paragraph.
    """
    first_left, first_right = min(f.y0 for f in left), min(f.y0 for f in right)
    side, start = (left, first_right) if first_left < first_right else (right, first_left)
    y = text_above
    for f in sorted(side, key=lambda f: f.y0):
        if f.y1 > start or f.y0 - y > 0.8 * f.size:
            return f.y0 if f.y1 <= start else min(f.y0, start)
        y = f.y1
    return start


def _are_columns(left: list[_Fragment], right: list[_Fragment], banded: bool) -> bool:
    """True for real columns, False for text aligned with tabs."""
    if banded and 1 <= len(left) <= 2 and len({round(f.baseline) for f in right}) >= 2:
        return True
    if len(left) < 3 or len(right) < 3:
        return False
    if _have_headings(left, right):
        return True
    baselines = [f.baseline for f in left]
    aligned = sum(any(abs(f.baseline - b) < 0.5 * f.size for b in baselines) for f in right) / len(right)
    right_width = statistics.mean(f.x1 - f.x0 for f in right)
    if aligned > 0.8:
        if len(right) < 0.6 * len(left) and right_width < 110:
            return False  # dates or places at the end of lines
        if len({round(f.baseline) for f in right}) <= 4:
            return False  # a few rows of short items
        if sum(f.text.endswith(":") for f in left) > 0.6 * len(left):
            return False  # labels and values
    if statistics.median(len(f.text) for f in left) <= 2:
        return False  # bullets
    rows = sorted({round(f.baseline) for f in right})
    if not banded and len(rows) <= 4 and max(b - a for a, b in zip(rows, rows[1:] + rows[-1:])) > 40:
        return False  # a few unrelated items further down the page
    left_span = (min(f.y0 for f in left), max(f.y1 for f in left))
    right_span = (min(f.y0 for f in right), max(f.y1 for f in right))
    overlap = min(left_span[1], right_span[1]) - max(left_span[0], right_span[0])
    shorter = min(left_span[1] - left_span[0], right_span[1] - right_span[0])
    return overlap >= 0.35 * shorter


# ── Paragraphs ─────────────────────────────────────────────────────────────

def _rows(fragments: list[_Fragment]) -> list[_Row]:
    groups: list[list[_Fragment]] = []
    for f in sorted(fragments, key=lambda f: (f.baseline, f.x0)):
        for group in reversed(groups[-4:]):
            size = min(f.size, group[0].size)
            apart = all(f.x0 >= g.x1 + 20 or f.x1 <= g.x0 - 20 for g in group)
            adjacent = any(abs(f.x0 - g.x1) < 4 for g in group)
            tolerance = max(1.5, (0.45 if apart or adjacent else 0.22) * size)
            if abs(group[0].baseline - f.baseline) < tolerance and all(
                f.x0 >= g.x1 - 5 or f.x1 <= g.x0 + 5 for g in group
            ):
                group.append(f)
                break
        else:
            groups.append([f])

    # A bullet glyph of another font can sit on its own baseline.
    for group in groups:
        if len(group) != 1 or group[0].text not in _BULLETS:
            continue
        glyph = group[0]
        lines = [
            g for g in groups
            if g and g is not group and g[0].text not in _BULLETS
            and 0 < min(f.x0 for f in g) - glyph.x0 < 40
            and abs(g[0].baseline - glyph.baseline) < 0.8 * g[0].size
        ]
        if lines:
            target = min(lines, key=lambda g: abs(g[0].baseline - glyph.baseline))
            glyph.baseline = target[0].baseline
            target.append(glyph)
            group.clear()
    rows = [_Row(_join_touching(sorted(g, key=lambda f: f.x0))) for g in groups if g]
    return sorted(rows, key=lambda r: r.baseline)


def _join_touching(fragments: list[_Fragment]) -> list[_Fragment]:
    """Join pieces of one text that the PDF draws separately."""
    joined = [fragments[0]]
    for f in fragments[1:]:
        last = joined[-1]
        gap = f.x0 - last.x1
        # Justified text can have wide gaps after a full stop.
        sentence_gap = gap < 3.2 * f.size and last.text[-1:] in ".;:" and min(
            len(last.text.split()), len(f.text.split())) >= 3
        if (gap > 0.6 * f.size and not sentence_gap) or last.text in _BULLETS:
            joined.append(f)
            continue
        spans = f.spans
        if gap <= 0:
            spans = [replace(spans[0], text=spans[0].text.lstrip())] + spans[1:]
        elif sentence_gap:
            spans = [replace(spans[0], text=" " + spans[0].text.lstrip())] + spans[1:]
        joined[-1] = _Fragment(
            last.spans + spans, last.baseline, min(last.y0, f.y0), max(last.y1, f.y1), last.has_icon,
        )
    return joined


def _use_dot(dots: list[Art], number: int, used: set[int]) -> None:
    """Mark a dot as used, with the other pieces it may be drawn in."""
    dot = dots[number]
    used.update(
        i for i, d in enumerate(dots) if abs(d.x - dot.x) < 6 and abs(d.y + d.height / 2 - dot.y - dot.height / 2) < 2
    )


def _dot_style(style: Style, dot: Art) -> Style:
    """Style of a bullet character as large as *dot*."""
    size = max(style.size, min(1.4 * style.size, dot.height / 0.36))
    return replace(style, color=dot.fill or style.color, size=round(2 * size) / 2, underline=False, link="")


def _dot_before(x: float, row: _Row, rows: list[_Row], dots: list[Art], used: set[int]) -> int | None:
    """The dot in front of *x* that is nearer to *row* than to any other row."""
    def distance(r: _Row, y: float) -> float:
        return abs(r.baseline - 0.35 * r.size - y)

    for i, dot in enumerate(dots):
        middle = dot.y + dot.height / 2
        if (
            i not in used and 0 < x - dot.x < 26
            and row.baseline - 1.2 * row.size < middle < row.baseline + 0.45 * row.size
            and not any(distance(r, middle) < distance(row, middle) - 0.5 for r in rows)
        ):
            return i
    return None


def _take_bullet(
    row: _Row, rows: list[_Row], dots: list[Art], used: set[int],
) -> tuple[str, float, float, Style] | None:
    """Remove a leading bullet from *row*: (glyph, bullet x, text x, style)."""
    first = row.fragments[0]
    text = first.text
    if text and text[0] in _BULLETS and (len(text) == 1 or text[1].isspace()):
        glyph = "•" if text[0] in _ROUND_BULLETS or text[0] >= "" else text[0]
        x, style = first.x0, first.spans[0].style
        if len(text) == 1:
            if len(row.fragments) == 1:
                return None
            row.fragments = row.fragments[1:]
        else:
            span = first.spans[0]
            rest = span.text.lstrip()[1:].lstrip()
            if rest:
                share = 1 - _width(rest) / max(_width(span.text), 1e-6)
                first.spans[0] = replace(span, text=rest, x0=span.x0 + share * (span.x1 - span.x0))
            else:
                first.spans = first.spans[1:]
                while len(first.spans) > 1 and not first.spans[0].text.strip():
                    first.spans = first.spans[1:]
                first.spans[0] = replace(first.spans[0], text=first.spans[0].text.lstrip())
        return glyph, x, row.x0, style
    number = _dot_before(row.x0, row, rows, dots, used)
    if number is None:
        return None
    _use_dot(dots, number, used)
    return "•", dots[number].x, row.x0, _dot_style(first.spans[0].style, dots[number])


def _take_inner_bullets(row: _Row, rows: list[_Row], dots: list[Art], used: set[int]) -> None:
    """Lists in several columns: put the dots between the items into the text."""
    for fragment in row.fragments[1:]:
        number = _dot_before(fragment.x0, row, rows, dots, used)
        if number is not None:
            _use_dot(dots, number, used)
            first = fragment.spans[0]
            fragment.spans[0] = replace(first, text="• " + first.text, x0=dots[number].x)


def _width(text: str) -> float:
    """Relative width of *text*."""
    import fitz

    return fitz.get_text_length(text, "helv", 10)


def _row_runs(row: _Row) -> list[Run]:
    runs: list[Run] = []
    for i, fragment in enumerate(row.fragments):
        if i:
            runs.append(Run("\t", replace(runs[-1].style, underline=False, link="")))
        previous = None
        for span in fragment.spans:
            text = span.text
            if (
                previous is not None and span.x0 - previous.x1 > 0.18 * span.size
                and not text[:1].isspace() and not previous.text[-1:].isspace()
                and not (span.style.link and span.style.link == previous.style.link)
            ):
                text = " " + text
            runs.append(Run(text, span.style))
            previous = span
    return _close_addresses(runs)


def _close_addresses(runs: list[Run]) -> list[Run]:
    """Remove blanks inside web and mail addresses; some PDFs hide them under the letters."""
    result: list[Run] = []
    for linked, group in itertools.groupby(runs, key=lambda r: bool(r.style.link)):
        part = list(group)
        text = "".join(r.text for r in part).strip()
        if linked and " " in text and _SPACED_ADDRESS.fullmatch(text):
            part = [replace(r, text=r.text.replace(" ", "")) for r in part]
            part = [r for r in part if r.text]
        result += part
    return result


def _continues(draft: _Draft, row: _Row, runs: list[Run], right: float) -> bool:
    """True when *row* is the next line of the paragraph."""
    previous = draft.rows[-1]
    pitch = row.baseline - previous.baseline
    last, first = draft.runs[-1].style, runs[0].style
    if row.fragments[0].has_icon or abs(row.size - previous.size) > 0.6 or last.color != first.color:
        return False
    if len(draft.rows) > 1 and abs(pitch - (draft.rows[1].baseline - draft.rows[0].baseline)) > 1.2:
        return False
    text = "".join(r.text for r in runs).strip()
    above = "".join(r.text for r in draft.runs).strip()
    if _NEW_ITEM.match(text) or ("•" in text and "•" in above and not draft.bullet):
        return False
    # Lower case after a line that does not end a sentence, or a line that cannot
    # end there, continue the text however short the line is.
    runs_on = (text[:1].islower() and not re.search(r"[.!?:;]$", above)) or bool(_CONTINUES.search(above))
    if pitch > (2.3 if runs_on else 1.75) * row.size:
        return False
    # A capital after a line that ends early starts a new item, as in lists of skills.
    if (
        not runs_on and not draft.bullet
        and previous.x1 - previous.x0 < 0.82 * (right - draft.text_x)
    ):
        return False
    # The line was full: the next word would not have fitted.
    first_word = len(text.split(" ")[0]) * (row.x1 - row.x0) / max(1, len(text))
    if not runs_on and previous.x1 + first_word + 0.25 * row.size <= right - 2:
        return False
    same_left = abs(row.x0 - draft.text_x) < 2.5
    if draft.bullet and abs(row.x0 - draft.bullet_x) < 1.5 and draft.text_x - draft.bullet_x < row.size:
        # Lines wrap under the bullet: the bullet is simply the first character.
        draft.text_x = draft.bullet_x
        same_left = True
    same_center = (
        abs((row.x0 + row.x1) - (previous.x0 + previous.x1)) < 3 and abs(row.x0 - previous.x0) > 2
    )
    if not (same_left or same_center):
        return False
    # A bold line followed by regular text is a title, not the start of the sentence.
    if len(draft.rows) == 1 and last.bold and not first.bold and all(r.style.bold for r in draft.runs):
        return False
    draft.centered = same_center if len(draft.rows) == 1 else draft.centered and same_center
    return True


def _is_middle_of(draft: _Draft, row: _Row, bullet_x: float) -> bool:
    """True when the bullet of *row* is centred beside the paragraph that *draft* starts."""
    previous = draft.rows[-1]
    return (
        not draft.bullet and not draft.tab_fragments and len(draft.rows) <= 3
        and len(previous.fragments[0].text.split()) >= 3
        and draft.text_x > bullet_x + 4 and abs(draft.text_x - row.x0) < 3
        and draft.runs[-1].style == row.fragments[0].spans[0].style
        and row.baseline - previous.baseline < 2.1 * row.size
        and not re.search(r"[.!?:;]$|@|www\.|\.com\b|\d{3}", "".join(r.text for r in draft.runs).strip())
    )


def _build_flow(fragments, x0: float, x1: float, dots: list[Art], used: set[int]) -> Flow:
    rows = _rows(fragments)
    right = max(r.x1 for r in rows)
    drafts: list[_Draft] = []
    for row in rows:
        bullet = _take_bullet(row, rows, dots, used)
        _take_inner_bullets(row, rows, dots, used)
        runs = _row_runs(row)
        if (
            drafts and not bullet and len(row.fragments) == 1 and not drafts[-1].tab_fragments
            and _continues(drafts[-1], row, runs, right)
        ):
            draft = drafts[-1]
            if not draft.runs[-1].text.endswith((" ", "-")):
                draft.runs.append(Run(" ", draft.runs[-1].style))
            draft.runs += runs
            draft.rows.append(row)
            continue
        if bullet and drafts and _is_middle_of(drafts[-1], row, bullet[1]):
            draft = drafts[-1]
            draft.runs += [Run(" ", draft.runs[-1].style), *runs]
            draft.rows.append(row)
            draft.bullet, draft.bullet_x, _, draft.bullet_style = bullet
            continue
        glyph, bullet_x, text_x, bullet_style = bullet or ("", 0.0, row.x0, None)
        drafts.append(_Draft(
            [row], runs, text_x, glyph, bullet_x, bullet_style, row.fragments[1:],
        ))
    for draft in drafts:
        if not draft.bullet and len(draft.rows) > 1:
            _take_centred_dot(draft, dots, used)
    return Flow([_finish(d, x0, x1, right) for d in drafts], x0, x1)


def _take_centred_dot(draft: _Draft, dots: list[Art], used: set[int]) -> None:
    """A bullet can stand beside the middle of the paragraph, between two lines."""
    first, last = draft.rows[0], draft.rows[-1]
    for i, dot in enumerate(dots):
        middle = dot.y + dot.height / 2
        if i not in used and 4 < draft.text_x - dot.x < 26 and first.baseline - first.size < middle < last.baseline:
            _use_dot(dots, i, used)
            draft.bullet, draft.bullet_x = "•", dot.x
            draft.bullet_style = _dot_style(draft.runs[0].style, dot)
            return


def _finish(draft: _Draft, x0: float, x1: float, right: float) -> Paragraph:
    left = min(r.x0 for r in draft.rows)
    end = max(r.x1 for r in draft.rows)
    size = max(r.size for r in draft.rows)
    pitch = 0.0
    if len(draft.rows) > 1:
        pitch = (draft.rows[-1].baseline - draft.rows[0].baseline) / (len(draft.rows) - 1)
    center = (left + end) / 2

    align = "left"
    if not draft.bullet and not draft.tab_fragments:
        ragged = max(r.x0 for r in draft.rows) - left
        if (draft.centered and ragged > 3) or (
            len(draft.rows) == 1 and abs(center - (x0 + max(x1, right)) / 2) < 3 and left - x0 > 12
        ):
            align = "center"
        elif len(draft.rows) == 1 and abs(end - right) < 1.5 and left - x0 > 0.35 * (x1 - x0):
            align = "right"
    if len(draft.rows) >= 3 and all(abs(r.x1 - end) < 0.6 for r in draft.rows[:-1]):
        align = "both"

    return Paragraph(
        runs=draft.runs, text_x=draft.text_x, wrap_x=max(right, end) + 2,
        # Baselines for now; _measure turns them into line boxes.
        top=draft.rows[0].baseline, bottom=draft.rows[-1].baseline,
        line_height=pitch or -size, align=align, center_x=center,
        bullet=draft.bullet, bullet_x=draft.bullet_x, bullet_style=draft.bullet_style,
        tabs=[
            TabStop(f.x1, True) if f is draft.tab_fragments[-1] and abs(f.x1 - right) < 2
            and f.x0 - x0 > 0.5 * (x1 - x0) else TabStop(f.x0)
            for f in draft.tab_fragments
        ],
    )


# ── Vertical geometry ──────────────────────────────────────────────────────

def _line_pitches(flows: list[Flow]) -> dict[float, float]:
    """Typical line height per font size, from paragraphs with several lines."""
    by_size: dict[float, list[float]] = {}
    for flow in flows:
        for p in flow.paragraphs:
            if p.line_height > 0:
                by_size.setdefault(p.style.size, []).append(p.line_height)
    return {size: statistics.median(values) for size, values in by_size.items()}


def _measure(blocks: list, y: float, pitches: dict[float, float]) -> float:
    """Turn baselines into line boxes and gaps; return the bottom of the blocks."""
    for block in blocks:
        if isinstance(block, Columns):
            y = max(_measure(c.blocks, y, pitches) for c in block.columns)
            continue
        for p in block.paragraphs:
            first, last = p.top, p.bottom
            single = p.line_height < 0
            if single and not p.bullet and p.align == "left":
                # A substitute font can be wider; one line must stay one line.
                p.wrap_x = max(p.wrap_x, min(block.x1, p.wrap_x + 0.08 * (p.wrap_x - p.text_x)))
            if single:
                size = -p.line_height
                p.line_height = pitches.get(p.style.size, _DEFAULT_LINE * size)
                room = first - y
                if BASELINE * p.line_height > room:
                    p.line_height = max(room / BASELINE, 0.75 * size)
            p.top = first - BASELINE * p.line_height
            p.bottom = last + (1 - BASELINE) * p.line_height
            p.gap = max(0.0, p.top - y)
            y = p.bottom
    return y


# ── Pages ──────────────────────────────────────────────────────────────────

def _have_headings(left: list[_Fragment], right: list[_Fragment]) -> bool:
    """True when both sides start with a heading on the same line."""
    a, b = (min(side, key=lambda f: f.baseline) for side in (left, right))
    style = a.spans[0].style
    return (
        abs(a.baseline - b.baseline) < 2 and style == b.spans[0].style
        and max(len(a.text.split()), len(b.text.split())) <= 3
        and not any(f.spans[0].style == style for side in (left, right) for f in side if f not in (a, b)
                    and f.baseline - a.baseline < 4 * a.size)
        and not _YEAR_TEXT.search(a.text + b.text)
    )


def _wide_rules(art: list[Art], left: float, right: float) -> list[float]:
    """Vertical positions of thin lines across the whole text area."""
    ys = sorted(
        a.y + a.height / 2 for a in art
        if a.height < 5 and a.width > 0.9 * (right - left)
    )
    return [y for i, y in enumerate(ys) if i == 0 or y - ys[i - 1] > 4]


def _read_page(page, fragments, art: list[Art], dots: list[Art], left: float, right: float, top: float) -> PageGroup:
    for dot in dots:
        if any(
            0 < f.x0 - dot.x < 26 and f.baseline - f.size < dot.y + dot.height / 2 < f.baseline + 1
            for f in fragments
        ):
            left = min(left, dot.x)
    used: set[int] = set()

    def build(raw: list) -> list:
        blocks: list = []
        for item in raw:
            if isinstance(item, tuple):
                blocks.append(_build_flow(*item, dots, used))
            else:
                blocks.append(Columns([Column(a, b, build(inner)) for a, b, inner in item]))
        return blocks

    text_right = max(f.x1 for f in fragments)
    blocks = build(_split_bands(fragments, _wide_rules(art, left, text_right), left, right))
    measure_bullets(page, [p for flow in iter_flows(blocks) for p in flow.paragraphs])
    _measure(blocks, top, _line_pitches(list(iter_flows(blocks))))

    _limit_by_dividers(blocks, art)
    blocks = _split_rows(blocks, top)

    text_end = max(f.y1 for f in fragments)
    art, foot = _place_separators(blocks, art, left, right, page.rect.height)

    used_dots = {id(dots[i]) for i in used}
    taken = [dots[i] for i in used]
    paragraphs = [(flow, p) for flow in iter_flows(blocks) for p in flow.paragraphs]
    pinned, repeated = list(foot), []
    width, height = page.rect.width, page.rect.height
    for item in art:
        if id(item) in used_dots or (max(item.width, item.height) < 6 and any(
            abs(item.x - d.x) < 6 and abs(item.y - d.y) < 2 for d in taken
        )):
            continue
        if item.height > 0.9 * height:
            repeated.append(item)
        elif (
            item.height > 0.16 * height or item.width > 0.95 * width
            or _is_foot_band(item, width, height, text_end)
            or (item.height > 5 and item.y + item.height > min(height - 2, max(text_end + 12, 0.9 * height)))
        ):
            pinned.append(item)
        elif not (_attach_behind(item, fragments, paragraphs) or _attach(item, paragraphs)):
            pinned.append(item)
    _detach_rules(blocks)
    _set_gaps(blocks, top)
    group = PageGroup(width, height, blocks, pinned, repeated)
    if foot:
        # Text keeps the distance it had from the rule, at most a few lines.
        rule = min(a.y for a in foot)
        group.foot_room = height - rule + min(_FOOT_GAP, max(2.0, rule - text_end))
    group.fixed = _take_footer(group)
    group.header_bottom = max(
        [a.y + a.height for a in pinned if a.y < 0.15 * height and a.width > 0.4 * width], default=0.0,
    )
    return group


def _place_separators(
    blocks: list, art: list[Art], left: float, right: float, height: float,
) -> tuple[list[Art], list[Art]]:
    """Put wide rules between two blocks into the text flow.

    Return (the other artwork, rules below all text at the foot of the page).
    Those close the page like a frame; they stay where they are, and longer
    text continues on the next page instead of pushing them off this one.
    """
    style = next(p.style for flow in iter_flows(blocks) for p in flow.paragraphs)
    remaining, foot = [], []
    for item in art:
        if item.height >= 5 or item.width < 0.6 * (right - left):
            remaining.append(item)
            continue
        ends = [max(p.bottom for f in iter_flows([b]) for p in f.paragraphs) for b in blocks]
        starts = [min(p.top for f in iter_flows([b]) for p in f.paragraphs) for b in blocks]
        at = next((
            i for i in range(1, len(blocks) + 1)
            if ends[i - 1] - 2 <= item.y and (i == len(blocks) or item.y <= starts[i] + 2)
            and any(isinstance(b, Columns) for b in blocks[i - 1:i + 1])
        ), None)
        if at is None:
            remaining.append(item)
            continue
        if at == len(blocks) and item.y > _FOOT * height:
            foot.append(item)
            continue
        y = max(ends[at - 1], item.y - 0.5)
        blocks.insert(at, Flow([Paragraph(
            [Run("", style)], left, right, top=y, bottom=y + 1, line_height=1, art=[item],
        )], left, right))
    return remaining, foot


def _detach_rules(blocks: list) -> None:
    """Give a rule under a longer paragraph a paragraph of its own.

    It then stays below the text when the text gets more lines.
    """
    for flow in iter_flows(blocks):
        result: list[Paragraph] = []
        for p in flow.paragraphs:
            result.append(p)
            rules = [a for a in p.art if a.height < 5 and a.width > 40 and a.y > p.bottom - 0.3 * p.line_height]
            if len(p.text.split()) <= 8 or not rules:
                continue
            p.art = [a for a in p.art if not any(a is r for r in rules)]
            y = max(p.bottom, min(a.y for a in rules) - 0.5)
            result.append(Paragraph(
                [Run("", p.style)], p.text_x, p.wrap_x, top=y, bottom=y + 1, line_height=1, art=rules, page=p.page,
            ))
        flow.paragraphs[:] = result


def _set_gaps(blocks: list, y: float) -> float:
    """Recompute the gaps from the line boxes."""
    for block in blocks:
        if isinstance(block, Columns):
            y = max(_set_gaps(c.blocks, y) for c in block.columns)
            continue
        for p in block.paragraphs:
            p.gap = max(0.0, p.top - y)
            y = max(p.bottom, y)
    return y


def _is_foot_band(art: Art, width: float, height: float, text_end: float) -> bool:
    """A filled band with the last text of the page on it."""
    return (
        art.fill != "FFFFFF"           # only the paper behind a line
        and art.y > 0.75 * height and art.width > 0.5 * width and art.height > 12
        and art.y + art.height > text_end - 6
    )


def _take_footer(group: PageGroup) -> list[Flow]:
    """Remove and return text that stands on a band at the foot of the page."""
    text_end = max(p.bottom for flow in iter_flows(group.blocks) for p in flow.paragraphs)
    bands = [a for a in group.pinned if _is_foot_band(a, group.width, group.height, text_end)]
    fixed = []
    for flow in iter_flows(group.blocks):
        start = len(flow.paragraphs)
        while start and any(
            band.y - 2 <= p.top + 0.3 * p.line_height and p.bottom <= band.y + band.height + 6
            for p in [flow.paragraphs[start - 1]] for band in bands
        ):
            start -= 1
        if start < len(flow.paragraphs):
            for p in flow.paragraphs[start:]:
                group.pinned += p.art
                p.art = []
            fixed.append(replace(flow, paragraphs=flow.paragraphs[start:]))
            del flow.paragraphs[start:]
    group.blocks = _without_empty(group.blocks)
    return fixed


def _without_empty(blocks: list) -> list:
    return [b for b in blocks if any(flow.paragraphs for flow in iter_flows([b]))]


def _limit_by_dividers(blocks: list, art: list[Art]) -> None:
    """Text must not run into the vertical line between two columns."""
    dividers = [a for a in art if a.width < 4 and a.height > 60]
    for block in blocks:
        if not isinstance(block, Columns):
            continue
        for column, following in zip(block.columns, block.columns[1:]):
            lines = [a.x for a in dividers if column.x0 + 40 < a.x <= following.x0 + 2]
            for flow in iter_flows(column.blocks):
                if lines and min(lines) - 4 > flow.x0:
                    flow.x1 = min(flow.x1, min(lines) - 4)
        for column in block.columns:
            _limit_by_dividers(column.blocks, art)


def _split_rows(blocks: list, y: float) -> list:
    """Split columns whose left side only labels the right side into rows.

    Headings or dates beside the text then stay level with it when it grows.
    """
    result: list = []
    for block in blocks:
        rows = _label_rows(block) if isinstance(block, Columns) else None
        if rows is None:
            if isinstance(block, Columns):
                for column in block.columns:
                    column.blocks = _split_rows(column.blocks, y)
            result.append(block)
        else:
            for left, right in rows:
                for p in (left[:1] + right[:1]):
                    p.gap = max(0.0, p.top - y)
                y = max(p.bottom for p in left + right)
                a, b = block.columns
                result.append(Columns([
                    Column(a.x0, a.x1, [Flow(left, a.x0, a.blocks[0].x1)] if left else []),
                    Column(b.x0, b.x1, [Flow(right, b.x0, b.blocks[0].x1)] if right else []),
                ]))
        y = max([p.bottom for flow in iter_flows([block]) for p in flow.paragraphs], default=y)
    return result


def _label_rows(block: Columns) -> list[tuple[list[Paragraph], list[Paragraph]]] | None:
    if len(block.columns) != 2 or any(
        len(c.blocks) != 1 or not isinstance(c.blocks[0], Flow) for c in block.columns
    ):
        return None
    left, right = (c.blocks[0].paragraphs for c in block.columns)
    if sum(len(p.text) for p in left) > 0.35 * sum(len(p.text) for p in right):
        return None
    if statistics.median(len(p.text.split()) for p in left) > 6 or any(
        len(p.text.split()) > 8 or _NEW_ITEM.match(p.text) and "@" in p.text or _PHONE.search(p.text) for p in left
    ):
        return None
    labels = [[left[0]]]
    for above, p in zip(left, left[1:]):
        if p.gap > 0.8 * p.line_height:
            labels.append([p])
        else:
            labels[-1].append(p)
    if len(labels) < 2:
        return None
    # Each label starts level with a paragraph of the text.
    starts = []
    for label in labels:
        reach = 1.2 * max(label[0].line_height, right[0].line_height)
        level = [
            i for i, p in enumerate(right) if abs(p.top - label[0].top) < reach
            and (i == 0 or right[i - 1].bottom < label[0].bottom)
        ]
        # The text of a label begins after a gap.
        starts.append(max(level, key=lambda i: (round(right[i].gap), -abs(right[i].top - label[0].top))) if level else None)
    beside = [s for label, s in zip(labels, starts) if label[-1].bottom > right[0].top]
    if sum(s is not None for s in beside) < max(2, 0.8 * len(beside)):
        return None
    rows: list[tuple[list[Paragraph], list[Paragraph]]] = []
    previous = -1                      # start of the current row's text
    for label, start in zip(labels, starts):
        if start is None or start <= previous:
            if rows:
                rows[-1][0].extend(label)
            else:
                rows.append((list(label), []))
            continue
        before = right[max(previous, 0):start]
        if rows:
            rows[-1][1].extend(before)
        elif before:
            rows.append(([], before))
        rows.append((list(label), []))
        previous = start
    rows[-1][1].extend(right[max(previous, 0):])
    return rows if len(rows) > 1 else None


def _attach_behind(art: Art, fragments: list[_Fragment], paragraphs: list[tuple[Flow, Paragraph]]) -> bool:
    """Attach an icon that stands closely behind a line, as in right-aligned contact details."""
    if not (2 < art.height <= 24 and art.width <= 24):
        return False
    middle = art.y + art.height / 2
    level = [f for f in fragments if f.baseline - 1.2 * f.size < middle < f.baseline + 0.4 * f.size]
    before = [f for f in level if -1 <= art.x - f.x1 < 14]
    if not before:
        return False
    nearest = max(before, key=lambda f: f.x1)
    if any(-1 <= f.x0 - (art.x + art.width) <= art.x - nearest.x1 for f in level):
        return False
    for flow, p in paragraphs:
        if flow.x0 - 2 <= nearest.x0 <= flow.x1 and p.top - 2 <= nearest.baseline <= p.bottom + 2:
            p.art.append(art)
            return True
    return False


def _attach(art: Art, paragraphs: list[tuple[Flow, Paragraph]]) -> bool:
    """Attach *art* to the paragraph it decorates, so both move together."""
    center, middle = art.x + art.width / 2, art.y + art.height / 2
    if 2 < art.height <= 24 and art.width <= 24:
        # An icon or dot belongs to the line it stands in front of.
        lines = [
            p for _, p in paragraphs
            if 0 <= p.text_x - (art.x + art.width) <= 48 and p.top - 5 <= middle <= p.top + p.line_height + 5
        ]
        if lines:
            min(lines, key=lambda p: abs(middle - p.top - p.line_height / 2)).art.append(art)
            return True
    beside = [p for flow, p in paragraphs if flow.x0 - 30 <= center <= flow.x1 + 30]
    if not beside:
        return False

    def distance(p: Paragraph) -> float:
        if p.top - 2 <= middle <= p.bottom + 2:
            return 0.0
        # Prefer the paragraph above: rules usually underline a heading.
        return min(abs(middle - p.bottom), abs(middle - p.top) + 4)

    min(beside, key=distance).art.append(art)
    return True


def _join_pages(pages: list[PageGroup]) -> list[PageGroup]:
    """Join pages whose text runs on, so tailored text can move across the break."""
    groups = [pages[0]]
    for page in pages[1:]:
        current = groups[-1]
        if _join_blocks(current.blocks, page.blocks):
            known = {(round(a.x), round(a.width)) for a in current.repeated}
            current.repeated += [a for a in page.repeated if (round(a.x), round(a.width)) not in known]
        else:
            groups.append(page)
    return groups


def _join_blocks(blocks: list, following: list) -> bool:
    last, first = blocks[-1], following[0]
    if isinstance(last, Flow) and isinstance(first, Flow):
        _close_gap(first, [p for f in iter_flows(blocks) for p in f.paragraphs])
        last.paragraphs += first.paragraphs
    elif (
        isinstance(last, Columns) and isinstance(first, Columns)
        and len(last.columns) == len(first.columns)
        and all(abs(a.x0 - b.x0) < 8 for a, b in zip(last.columns, first.columns))
    ):
        for a, b in zip(last.columns, first.columns):
            if b.blocks and not (a.blocks and _join_blocks(a.blocks, b.blocks)):
                a.blocks += b.blocks
    elif isinstance(last, Columns) and isinstance(first, Flow) and (column := _column_of(last, first)):
        # The next page continues one of the columns, such as the main column beside a sidebar.
        if not (column.blocks and _join_blocks(column.blocks, [first])):
            column.blocks.append(first)
    else:
        return False
    blocks += following[1:]
    return True


def _column_of(block: Columns, flow: Flow) -> Column | None:
    """The column of *block* that all the text of *flow* lies in."""
    if not flow.paragraphs:
        return None
    left = min(min(p.text_x, p.bullet_x) if p.bullet else p.text_x for p in flow.paragraphs)
    right = max(p.text_x for p in flow.paragraphs)
    edges = [c.x0 for c in block.columns[1:]] + [float("inf")]
    return next(
        (c for c, end in zip(block.columns, edges) if c.x0 - 4 <= left and right < end), None,
    )


def _close_gap(flow: Flow, above: list[Paragraph]) -> None:
    """The space above the first line of a page is margin, not a gap in the text.

    The line gets the gap that lines like it have in the text it continues,
    such as the space above a heading.
    """
    if not flow.paragraphs:
        return
    first = flow.paragraphs[0]
    alike = [p.gap for p in above[1:] if p.style == first.style and bool(p.bullet) == bool(first.bullet)]
    first.gap = statistics.median(alike) if alike else min(first.gap, 6.0)
