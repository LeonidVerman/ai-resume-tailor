"""Put tailored content into the paragraphs it replaces.

Rules
-----
- Only Summary, Experience and Skills change; everything else stays.
- Headings, job titles, companies and dates always stay the document's own.
- Under each job the bullets are replaced.  A role intro or "Tech Stack:" line
  is replaced if the content has one, and kept if it does not.
- A Summary or Skills section the document lacks is added.

New paragraphs copy the formatting of the paragraphs they replace.
"""
from __future__ import annotations

import functools
import re
import statistics
from dataclasses import dataclass, replace

from tailor.rendering.engines.flow.model import (
    Art, Column, Columns, Flow, FlowDocument, Paragraph, Run, Style, iter_flows,
)
from tailor.rendering.interface import ContentLine, TailoredContent

_EDITABLE = ("summary", "experience", "skills")
_YEAR = re.compile(r"\b(?:19|20)(?:\d\d|XX)\b", re.IGNORECASE)
_LABEL = re.compile(r"^([A-Z][\w &/().+-]{1,40}:)(\s.*)$", re.DOTALL)
_TECH_LINE = re.compile(
    r"^\s*(?:[\w ]{0,14}\b)?(?:tech(?:nical|nology)?\s*stack|technologies|tools|stack|environment)"
    r"\b[^:]{0,12}:", re.IGNORECASE,
)
_HIGHLIGHTS = re.compile(r"^\s*highlights?\s*:", re.IGNORECASE)
_NUMBERED = re.compile(r"^\d{1,2}([.)])\s")
_CONTACT = re.compile(r"@|https?://|www\.|\+?\d[\d\s().-]{7,}")
_IDENTITY_MAX_WORDS = 16
_INTRO_MIN_WORDS = 9


def place_content(document: FlowDocument, content: TailoredContent) -> None:
    identity = [
        line.text for block in content.blocks if block.semantic_type == "experience"
        for line in block.lines if line.kind == "identity"
    ]
    for part in _copies(document, identity) or [document]:
        sections = _find_sections(part, identity)
        _place(part, _tailored_lines(content, sections), sections)


def _tailored_lines(content: TailoredContent, sections: list["_Section"]) -> dict[str, list[ContentLine]]:
    """Lines of each editable kind.

    The LLM copies the rest of the document after its own sections.  Its copy
    of a Skills section is old text, not new skills: a later block of the same
    kind, or a line, that repeats a heading of the document starts such a copy.
    """
    headings = {_letters(s.heading.text) for s in sections}
    skill_headings = {_letters(s.heading.text) for s in sections if s.kind == "skills"}
    lines: dict[str, list[ContentLine]] = {kind: [] for kind in _EDITABLE}
    for block in content.blocks:
        kind = block.semantic_type
        if kind not in _EDITABLE or (lines[kind] and _letters(block.heading) in headings):
            continue
        for i, line in enumerate(block.lines):
            if (i or lines[kind]) and kind == "skills" and _letters(line.text) in skill_headings:
                break
            lines[kind].append(line)
    return lines


def sidebars(document: FlowDocument) -> list[tuple[Columns, int]]:
    """Two columns side by side where one holds the jobs: (block, the other column).

    The other column may hold the Experience heading, as a label beside the jobs.
    A column of jobs with columns of its own is left out: a table cannot stand
    beside the floating sidebar, so it would be pushed below it.
    """
    jobs = {id(p) for s in _find_sections(document, []) if s.kind == "experience" for p in s.body}
    result = []
    for group in document.groups:
        for block in group.blocks:
            if not isinstance(block, Columns) or len(block.columns) != 2:
                continue
            holds = [
                any(id(p) in jobs for f in iter_flows(c.blocks) for p in f.paragraphs)
                for c in block.columns
            ]
            if holds.count(True) == 1 and not any(
                isinstance(b, Columns) for b in block.columns[holds.index(True)].blocks
            ):
                result.append((block, holds.index(False)))
    return result


def _copies(document: FlowDocument, identity: list[str]) -> list[FlowDocument]:
    """Template files can hold the same resume several times; each copy is filled."""
    parts = [replace(document, groups=[group]) for group in document.groups]
    if len(parts) > 1 and all(
        any(s.kind == "experience" for s in _find_sections(part, identity)) for part in parts
    ):
        return parts
    return []


def _place(document: FlowDocument, lines: dict[str, list[ContentLine]], sections: list[_Section]) -> None:
    for kind in _EDITABLE:
        if not lines[kind]:
            continue
        texts = [line.text for line in lines[kind]]
        found = [s for s in sections if s.kind == kind]
        if kind == "experience":
            if found:
                _place_experience(document, found, sections, lines[kind])
        elif found:
            _replace_body(document, found, texts, kind)
        elif kind == "summary" and (prose := _unlabelled_summary(document, sections)):
            _replace_unlabelled_summary(document, prose, " ".join(texts))
        else:
            _add_section(document, sections, kind, texts)


# ── Sections ───────────────────────────────────────────────────────────────

@dataclass
class _Section:
    kind: str
    heading: Paragraph
    flow: Flow
    body: list[Paragraph]


_OTHER_HEADINGS = {
    "contact", "contact info", "contact information", "contacts", "references", "personal references",
    "affiliations", "awards", "honors", "achievements", "accomplishments", "projects", "publications",
    "volunteer", "volunteering", "interests", "hobbies", "activities", "communication", "leadership",
    "additional information", "additional", "websites, portfolios, profiles", "language",
    "software engineering projects", "personal projects", "activities and interests",
}
_OTHER_TITLES = {
    "education summary": "education", "education history": "education",
    "skills & competencies": "skills", "skills and competencies": "skills",
    "skills & abilities": "skills", "skills and abilities": "skills", "relevant skills": "skills",
}
# Words that tell the type of a heading with an unusual title.
_HEADING_WORDS = (
    ("skill", "skills"), ("proficienc", "skills"), ("competenc", "skills"), ("qualification", "skills"),
    ("experience", "experience"), ("employment", "experience"), ("work history", "experience"),
    ("education", "education"), ("certificat", "certifications"),
)


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", text.lower())


@functools.lru_cache(maxsize=1)
def _known_titles() -> dict[str, str]:
    """Heading title (letters only) -> section type."""
    from tailor.compiler.text_parser import _ALL_KNOWN, _classify

    titles = {_letters(t): _classify(t) for t in _ALL_KNOWN}
    titles |= {_letters(t): "other" for t in _OTHER_HEADINGS}
    return titles | {_letters(t): kind for t, kind in _OTHER_TITLES.items()}


def _is_title(p: Paragraph) -> bool:
    text = p.text
    return (
        not p.bullet and bool(_letters(text)) and len(text) <= 60
        and not text.endswith((".", ",", ";")) and not text[0].islower()
    )


def _looks_like(p: Paragraph, headings: list[Paragraph]) -> bool:
    """True when *p* is formatted like the known headings."""
    style = p.style
    return _is_title(p) and len(p.text.split()) <= 6 and not _YEAR.search(p.text) and any(
        (style.font, style.bold, style.color) == (h.style.font, h.style.bold, h.style.color)
        and abs(style.size - h.style.size) < 0.6
        and p.text.isupper() == h.text.isupper()
        for h in headings
    )


def _find_sections(document: FlowDocument, identity: list[str]) -> list[_Section]:
    flows = list(document.flows())
    known: dict[int, str] = {}
    second_lines: set[int] = set()
    headings: list[Paragraph] = []
    for flow in flows:
        for p, following in zip(flow.paragraphs, flow.paragraphs[1:] + [None]):
            if id(p) in second_lines or not _is_title(p):
                continue
            # A narrow column can break a heading over two lines.
            if following and _is_title(following) and following.style.bold == p.style.bold:
                kind = _known_titles().get(_letters(p.text + following.text))
                if kind:
                    second_lines.add(id(following))
                    known[id(p)] = kind
                    headings.append(p)
                    continue
            kind = _known_titles().get(_letters(p.text))
            if kind:
                known[id(p)] = kind
                headings.append(p)

    if headings:
        # A small sub-heading can have the same words as a section ("Languages" under Skills).
        usual = statistics.median(h.style.size for h in headings)
        headings = [h for h in headings if h.style.size >= 0.8 * usual]
        known = {id(h): known[id(h)] for h in headings}

    job = _Job(identity, [])
    body_size = _body_size(flows)
    # Formatting only identifies a heading when it differs from ordinary text.
    distinct = [
        h for h in headings
        if h.style.size > body_size + 0.9 or (h.text.isupper() and h.style.bold)
    ]
    sections: list[_Section] = []
    for flow in flows:
        current: _Section | None = None
        for p in flow.paragraphs:
            if id(p) in second_lines:
                continue
            kind = known.get(id(p))
            if not kind and _looks_like(p, distinct) and _identity_score(p, job) < 0.7:
                kind = next((k for word, k in _HEADING_WORDS if word in p.text.lower()), "other")
            if kind:
                current = _Section(kind, p, flow, [])
                sections.append(current)
            elif current:
                current.body.append(p)
    # "Qualifications" are the skills when nothing else is.
    qualifications = [s for s in sections if "qualification" in s.heading.text.lower()]
    others = [s for s in sections if s.kind == "skills" and s not in qualifications]
    for s in qualifications:
        s.kind = "other" if others else "skills"
    _adopt_bodies_beside_headings(document, sections)
    for section in sections:
        section.heading.keep_next = any(p is section.heading for p in section.flow.paragraphs)
    return sections


def _adopt_bodies_beside_headings(document: FlowDocument, sections: list[_Section]) -> None:
    """Find the body of a heading that stands in a column of its own, left of the text."""
    owned = {id(p) for s in sections for p in [s.heading, *s.body]}
    for flow in document.flows():
        free = [p for p in flow.paragraphs if id(p) not in owned]
        if len(free) < len(flow.paragraphs) or not free:
            continue
        beside = sorted(
            (s for s in sections if not s.body and s.flow is not flow and s.flow.x1 <= flow.x0 + 1
             and free[0].top - 30 <= s.heading.top <= free[-1].bottom + 5),
            key=lambda s: s.heading.top,
        )
        for i, section in enumerate(beside):
            start = section.heading.top - section.heading.line_height
            end = beside[i + 1].heading.top - beside[i + 1].heading.line_height if i + 1 < len(beside) else 1e9
            section.body = [p for p in free if start <= p.top < end]
            if section.body:
                section.flow = flow


def _body_size(flows: list[Flow]) -> float:
    sizes = [p.style.size for f in flows for p in f.paragraphs for _ in range(len(p.text))]
    return statistics.median(sizes) if sizes else 10.0


# ── Text and formatting ────────────────────────────────────────────────────

def _set_text(p: Paragraph, text: str) -> None:
    """Replace the text of *p*; a bold label stays bold."""
    regular = replace(p.style, underline=False, link="")
    first = p.runs[0].style
    label = _LABEL.match(text)
    if label and first.bold and not regular.bold:
        p.runs = [Run(label[1], replace(first, underline=False, link="")), Run(label[2], regular)]
    else:
        p.runs = [Run(text, regular)]
    p.tabs = []
    if p.align == "right" and len(text) > 40:
        p.align = "left"
    if p.align == "both" and p.wrap_x - p.text_x < 220:
        p.align = "left"     # new text in a narrow column would get wide gaps


def _copy(p: Paragraph, text: str, gap: float | None = None) -> Paragraph:
    new = replace(p, runs=list(p.runs), tabs=[], art=[])
    if gap is not None:
        new.gap = gap
    _set_text(new, text)
    return new


def _widen(paragraphs: list[Paragraph], flow: Flow) -> None:
    """Let new text use the column, not just the width of the short lines it replaces."""
    edge = max([p.wrap_x for p in flow.paragraphs] + [flow.x0 + 0.8 * (flow.x1 - flow.x0)])
    edge = max(min(edge, flow.x1), flow.x0 + 40)
    for p in paragraphs:
        p.wrap_x = edge
        if p.align == "left" and not p.bullet and p.text_x - flow.x0 > 0.35 * (edge - flow.x0):
            p.text_x = flow.x0      # replaced a short line that stood further right


def _index(flow: Flow, p: Paragraph) -> int:
    return next(i for i, q in enumerate(flow.paragraphs) if q is p)


def _swap(flow: Flow, old: list[Paragraph], new: list[Paragraph], at: int) -> None:
    """Replace *old* by *new*, inserted at position *at* of the flow."""
    gone = {id(p) for p in old}
    kept_art = [a for p in old for a in p.art if a.height < 5 and a.width > 0.6 * (flow.x1 - flow.x0)]
    before = [p for p in flow.paragraphs[:at] if id(p) not in gone]
    after = [p for p in flow.paragraphs[at:] if id(p) not in gone]
    flow.paragraphs[:] = before + new + after
    if kept_art and new:
        # A rule that closed the replaced text closes the new text.
        last_old, last = old[-1], new[-1]
        for art in kept_art:
            if art in last_old.art:
                last.top, last.bottom = last_old.top, last_old.bottom
                last.art.append(art)


# ── Summary and Skills ─────────────────────────────────────────────────────

def _replace_body(document: FlowDocument, sections: list[_Section], texts: list[str], kind: str) -> None:
    section = max(sections, key=lambda s: sum(len(p.text) for p in s.body))
    body = [p for p in section.body if p.text and not (kind == "summary" and _CONTACT.search(p.text))]
    if not body:
        if kind == "skills":
            _drop_grid_below(document, section)
        _insert_after(section.flow, section.heading, texts)
        return
    if kind == "skills" and (grid := _grid(body)):
        _replace_grid(document, section.flow, body, texts, grid)
        return
    if kind == "summary":
        texts = [" ".join(texts)]
        # Only the prose is the summary; short lines around it belong to something else.
        prose = [p for p in body if len(p.text.split()) >= 5]
        body = [p for i, p in enumerate(body) if any(p is q for q in prose) or _ends_sentence(body, i)] if prose else body
    template = _typical(body)
    gaps = [p.gap for p in body[1:]] or [0.2 * template.line_height]
    new = [
        _copy(template, text, body[0].gap if i == 0 else statistics.median(gaps))
        for i, text in enumerate(texts)
    ]
    _widen(new, section.flow)
    _swap(section.flow, body, new, _index(section.flow, body[0]))
    for other in sections:
        if other is not section and kind == "skills" and other.body:
            # Skills in several places: the first holds the new text.
            _swap(other.flow, other.body, [], 0)


_BULLET_GLYPHS = "•·●▪■◦○∙‣-–*"


@dataclass
class _Cell:
    x: float            # left edge: the bullet, or the text when there is none
    bullet: bool


def _is_bullet(text: str) -> bool:
    text = text.strip()
    return len(text) == 1 and (text in _BULLET_GLYPHS or "\uf000" <= text <= "\uf0ff")


def _cells(p: Paragraph) -> list[_Cell]:
    """Cells of a grid row: its text split at left tabs.  A bullet alone between tabs belongs to the next cell."""
    parts = "".join(r.text for r in p.runs).split("\t")
    if len(parts) < 2 or any(t.right for t in p.tabs):
        return []
    starts = [p.bullet_x if p.bullet else p.text_x] + sorted(t.x for t in p.tabs)
    if len(starts) != len(parts):
        return []
    cells: list[_Cell] = []
    pending: float | None = None
    for i, (x, part) in enumerate(zip(starts, parts)):
        if i and _is_bullet(part):
            pending = x
            continue
        bullet = bool(p.bullet) if i == 0 else pending is not None or _is_bullet(part.lstrip()[:1])
        cells.append(_Cell(pending if pending is not None else x, bullet))
        pending = None
    return cells if len(cells) >= 2 else []


def _grid(body: list[Paragraph]) -> list[_Cell]:
    """The cells of the rows when the skills stand in a grid, otherwise nothing."""
    widest = max((_cells(p) for p in body), key=len, default=[])
    rows = sum("\t" in "".join(r.text for r in p.runs) for p in body)
    return widest if widest and rows >= 0.5 * len(body) else []


def _replace_grid(
    document: FlowDocument, flow: Flow, body: list[Paragraph], texts: list[str], grid: list[_Cell],
) -> None:
    """New skills in the grid of the old ones, column by column; long lines wrap in their column."""
    row = _typical(body)
    indent = row.text_x - row.bullet_x if row.bullet else 0.0
    bullet = row.bullet or "•"
    style = replace(row.style, underline=False, link="")
    gaps = [p.gap for p in body[1:]] or [0.2 * row.line_height]
    gap = statistics.median(gaps)
    sizes = [len(texts) // len(grid) + (i < len(texts) % len(grid)) for i in range(len(grid))]
    # The template's cells fit short items; long lines need columns of equal width.
    share = (flow.x1 - grid[0].x) / len(grid)
    grid = [replace(cell, x=grid[0].x + i * share) for i, cell in enumerate(grid)]
    edges = [c.x for c in grid] + [flow.x1]
    columns = []
    for i, cell in enumerate(grid):
        chunk = texts[sum(sizes[:i]):sum(sizes[:i + 1])]
        right = edges[i + 1] - (4 if i + 1 < len(grid) else 0)
        paragraphs = []
        for k, text in enumerate(chunk):
            p = replace(
                row, runs=[Run(text, style)], tabs=[], art=[], align="left", gap=body[0].gap if k == 0 else gap,
                bullet=bullet if cell.bullet else "", bullet_x=cell.x,
                bullet_style=row.bullet_style or style, text_x=cell.x + (indent or 10.0) if cell.bullet else cell.x,
                wrap_x=right, keep_next=False,
            )
            _set_text(p, text)
            paragraphs.append(p)
        if paragraphs:
            columns.append(Column(cell.x, right, [Flow(paragraphs, cell.x, right)]))

    at = _index(flow, body[0])
    end = _index(flow, body[-1]) + 1
    before, after = flow.paragraphs[:at], flow.paragraphs[end:]
    rules = [a for p in body for a in p.art if a.height < 5 and a.width > 0.6 * (flow.x1 - flow.x0)]
    if rules:
        # A rule that closed the old skills closes the new ones.
        rule = rules[-1]
        drop = max(0.0, rule.y - body[-1].bottom)
        separator = Paragraph(
            [Run("", style)], flow.x0, flow.x1, top=rule.y, bottom=rule.y + 1, line_height=1, gap=drop, art=[rule],
        )
        if after:
            after[0].gap = max(0.0, after[0].gap - drop - 1)
        after = [separator] + after
    blocks = [Flow(before, flow.x0, flow.x1)] if before else []
    blocks.append(Columns(columns))
    if after:
        blocks.append(Flow(after, flow.x0, flow.x1))
    _replace_block(document, flow, blocks)


def _replace_block(document: FlowDocument, old: Flow, new: list) -> None:
    def walk(blocks: list) -> bool:
        for i, block in enumerate(blocks):
            if block is old:
                blocks[i:i + 1] = new
                return True
            if isinstance(block, Columns) and any(walk(c.blocks) for c in block.columns):
                return True
        return False

    for group in document.groups:
        if walk(group.blocks):
            return


def _drop_grid_below(document: FlowDocument, section: _Section) -> None:
    """Remove skills that stand side by side below the heading, with their level bars."""
    for group in document.groups:
        for i, block in enumerate(group.blocks):
            if block is not section.flow or section.flow.paragraphs[-1] is not section.heading:
                continue
            # Only a rule may stand between the heading and the skills.
            at = i + 1
            while at < len(group.blocks) and not any(p.text for f in iter_flows([group.blocks[at]]) for p in f.paragraphs):
                at += 1
            if at < len(group.blocks) and isinstance(group.blocks[at], Columns) and all(
                len(p.text.split()) <= 5 and not _YEAR.search(p.text) and _letters(p.text) not in _known_titles()
                for f in iter_flows([group.blocks[at]]) for p in f.paragraphs
            ):
                del group.blocks[at]
            return


def _ends_sentence(body: list[Paragraph], i: int) -> bool:
    """True for a last short line that was not joined to its paragraph."""
    p, above = body[i], body[i - 1] if i else None
    return (
        above is not None and above.style == p.style and not p.bullet and len(above.text.split()) >= 5
        and p.gap < 0.5 * p.line_height and p.text.endswith(".") and not above.text.endswith(".")
    )


def _typical(body: list[Paragraph]) -> Paragraph:
    """The paragraph whose formatting covers most of the text."""
    weight: dict[tuple, int] = {}
    for p in body:
        key = (p.style, bool(p.bullet), round(p.text_x))
        weight[key] = weight.get(key, 0) + len(p.text)
    best = max(weight, key=weight.get)
    return next(p for p in body if (p.style, bool(p.bullet), round(p.text_x)) == best)


def _insert_after(
    flow: Flow, heading: Paragraph, texts: list[str], ordinary: list[Paragraph] | None = None,
) -> None:
    neighbours = [p for p in flow.paragraphs if p is not heading and len(p.text.split()) >= 4]
    if not neighbours and ordinary:
        template = replace(_typical(ordinary), align="left", text_x=heading.text_x)
    elif neighbours:
        template = _typical([p for p in neighbours if not p.bullet] or neighbours)
    else:
        template = replace(heading, runs=[Run("", replace(heading.style, bold=False))])
    if len(texts) == 1:
        template = replace(_unbulleted(template), text_x=heading.text_x)
    template = replace(template, runs=[Run("", replace(template.style, italic=False))])
    new = [_copy(template, t, 0.3 * template.line_height) for t in texts]
    if new:
        new[0].gap = max(new[0].gap, heading.rule_room(heading.line_height))
    _widen(new, flow)
    at = _index(flow, heading) + 1
    flow.paragraphs[at:at] = new


def _unlabelled_summary(document: FlowDocument, sections: list[_Section]) -> Paragraph | None:
    """Prose above the first section, or under the candidate's job title."""
    known = {
        id(p) for s in sections for p in [s.heading, *s.body]
        if s.kind != "other" or _letters(s.heading.text) in _known_titles()
    }
    before: list[Paragraph] = []
    experience = {id(s.heading) for s in sections if s.kind == "experience"}
    for p in (p for f in document.flows() for p in f.paragraphs):
        if id(p) in experience:
            break
        before.append(p)
    candidates = [
        p for p in before
        if id(p) not in known and not p.bullet and sum(len(w) > 1 for w in p.text.split()) >= 10
        and not _CONTACT.search(p.text) and p.page == 0 and p.top < 0.5 * document.groups[0].height
    ]
    return min(candidates, key=lambda p: p.top) if candidates else None


def _replace_unlabelled_summary(document: FlowDocument, prose: Paragraph, text: str) -> None:
    flow = next(f for f in document.flows() if any(p is prose for p in f.paragraphs))
    # Lists of key words in several lines are replaced as a whole.
    at = _index(flow, prose) + 1
    while at < len(flow.paragraphs):
        p = flow.paragraphs[at]
        if (
            p.style != prose.style or p.align != prose.align or len(p.text.split()) < 4
            or p.gap > 0.5 * p.line_height or _letters(p.text) in _known_titles()
        ):
            break
        del flow.paragraphs[at]
    _set_text(prose, text)


def _add_section(document: FlowDocument, sections: list[_Section], kind: str, texts: list[str]) -> None:
    experience = [s for s in sections if s.kind == "experience"]
    anchors = experience or sections
    if anchors:
        anchor = max(anchors, key=lambda s: s.flow.x1 - s.flow.x0)
        flow, model = anchor.flow, anchor.heading
    else:
        flow = max(document.flows(), key=lambda f: sum(len(p.text) for p in f.paragraphs))
        model = flow.paragraphs[0]
    title = "Summary" if kind == "summary" else "Skills"
    width = document.right - document.left
    if kind == "skills" and flow.x1 - flow.x0 < 0.5 * width and anchors:
        # Too narrow for lists of skills: use the full width below the columns.
        left = min(f.x0 for f in document.flows())
        flow = Flow([], left, document.right)
        document.groups[-1].blocks.append(flow)
        model = replace(model, text_x=left, wrap_x=document.right)
    heading = _copy(model, title.upper() if model.text.isupper() else title)
    heading.gap = max(model.gap, 0.8 * model.line_height)
    heading.art = [replace(a) for a in model.art if a.height < 3 or a.fill]
    heading.top, heading.bottom = model.top, model.bottom

    in_flow = any(p is model for p in flow.paragraphs)
    if kind == "summary" and in_flow:
        at = _index(flow, model)
    elif anchors and any(p is anchor.heading for p in flow.paragraphs):
        # After the anchor's section, whose old body may have been replaced: before the next heading.
        headings = {id(s.heading) for s in sections}
        start = _index(flow, anchor.heading) + 1
        at = next((i for i in range(start, len(flow.paragraphs)) if id(flow.paragraphs[i]) in headings),
                  len(flow.paragraphs))
    else:
        at = len(flow.paragraphs)
    if at == 0:
        heading.gap, model.gap = model.gap, heading.gap
    flow.paragraphs.insert(at, heading)
    ordinary = [
        p for f in document.flows() for p in f.paragraphs if not p.bullet and len(p.text.split()) >= 8
    ]
    count = len(flow.paragraphs)
    _insert_after(flow, heading, texts if kind == "skills" else [" ".join(texts)], ordinary)
    # Sections that end with a rule: the new one ends with one too.
    end = _index(flow, heading) + 1 + len(flow.paragraphs) - count
    above = flow.paragraphs[at - 1] if at else _block_above(document, flow)
    closing = _closing_rule(above, flow) if above is not None else None
    if closing and end < len(flow.paragraphs):
        rule, distance, own = closing
        last = flow.paragraphs[end - 1]
        separator = Paragraph(
            [Run("", replace(last.style, underline=False, link=""))], last.text_x, last.wrap_x,
            top=rule.y, bottom=rule.y + 1, line_height=1, gap=distance, art=[replace(rule)],
        )
        following = flow.paragraphs[end]
        if not own:     # the gap below was measured from the text, across the rule
            following.gap = max(0.0, following.gap - distance - 1)
        flow.paragraphs.insert(end, separator)


def _block_above(document: FlowDocument, flow: Flow) -> Paragraph | None:
    """The last paragraph of the block just above *flow*, when that block is a single flow."""
    def walk(blocks: list) -> Paragraph | None | bool:
        for i, block in enumerate(blocks):
            if block is flow:
                before = blocks[i - 1] if i else None
                return before.paragraphs[-1] if isinstance(before, Flow) and before.paragraphs else None
            if isinstance(block, Columns):
                for column in block.columns:
                    found = walk(column.blocks)
                    if found is not False:
                        return found
        return False

    for group in document.groups:
        found = walk(group.blocks)
        if found is not False:
            return found
    return None


def _closing_rule(p: Paragraph, flow: Flow) -> tuple[Art, float, bool] | None:
    """(rule, its distance below the text, whether it has a paragraph of its own) that ends a section at *p*."""
    rules = [a for a in p.art if a.height < 6 and a.width > 0.6 * (flow.x1 - flow.x0)]
    if not rules:
        return None
    if not p.text:
        return rules[0], p.gap, True
    below = [a for a in rules if a.y >= p.bottom - 3]
    return (below[-1], max(0.0, below[-1].y - p.bottom), False) if below else None


# ── Experience ─────────────────────────────────────────────────────────────

@dataclass
class _Job:
    """One job of the tailored content."""
    identity: list[str]
    lines: list[ContentLine]


def _jobs(lines: list[ContentLine]) -> list[_Job]:
    jobs: list[_Job] = []
    for line in lines:
        if line.kind == "identity":
            if not jobs or jobs[-1].lines:
                jobs.append(_Job([], []))
            jobs[-1].identity.append(line.text)
        else:
            if not jobs:
                jobs.append(_Job([], []))
            jobs[-1].lines.append(line)
    return jobs


def _words(text: str) -> set[str]:
    words = (re.sub(r"[^a-z0-9+#]", "", w) for w in re.split(r"[\s|,;:/()‐-―●•-]+", text.lower()))
    return {w for w in words if len(w) > 2 or w.isdigit()}


_NOTHING = Paragraph([Run("", Style("Arial", 10, False, False, "000000"))], 0, 0, 0, 0, 12)


def _identity_score(p: Paragraph, job: _Job) -> float:
    """Share of the paragraph's words that are in the job's title, company and dates.

    The content may have changed the title, so the same years together with the
    company are enough.
    """
    if p.bullet and len(p.text.split()) > 6 or len(p.text.split()) > _IDENTITY_MAX_WORDS:
        return 0.0
    words = _words(p.text)
    if not words:
        return 0.0
    theirs = _words(" ".join(job.identity))
    share = len(words & theirs) / len(words)
    years = {w for w in words if re.fullmatch(r"(19|20)\d\d", w)}
    if years and years <= theirs and len((words & theirs) - years) >= 1:
        share = max(share, 0.7)
    return share


def _locate_jobs(body: list[Paragraph], jobs: list[_Job]) -> list[tuple[int, int] | None]:
    """Find each job's own lines in *body*: (first, last + 1) or None.

    The content may list the jobs in another order than the document, so the
    alignment is tried for the orders that the best matches suggest.
    """
    score = [[_identity_score(p, job) for job in jobs] for p in body]
    weight = [min(4, len(_words(p.text))) for p in body]
    given = list(range(len(jobs)))
    by_position = sorted(given, key=lambda j: max(
        range(len(body)), key=lambda i: (score[i][j] * weight[i] if score[i][j] >= 0.7 else 0, -i),
    ))
    best: list[tuple[int, int] | None] = []
    best_value = (-1, -1.0)
    for order in (given, by_position, given[::-1]):
        total, taken = _align([[row[j] for j in order] for row in score], weight)
        spans: list[tuple[int, int] | None] = [None] * len(jobs)
        for j, rows in zip(order, taken):
            spans[j] = _heading_span(rows)
        value = (sum(s is not None for s in spans), total)
        if value > best_value:
            best, best_value = spans, value
    return best


_MONTH = re.compile(r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|present|current|ongoing|now)")


def _assign_jobs(bodies: list[list[Paragraph]], jobs: list[_Job]) -> dict[int, tuple[int, tuple[int, int]]]:
    """Find the best place for each job: job -> (body, span of its heading).

    A title or company counts more than a date, because dates can stand in a
    column of their own.
    """
    located: dict[int, tuple[int, tuple[int, int]]] = {}
    while len(located) < len(jobs):
        open_jobs = [i for i in range(len(jobs)) if i not in located]
        candidates = []
        for number, body in enumerate(bodies):
            taken = {k for place, (a, b) in located.values() if place == number for k in range(a, b)}
            free = [p if k not in taken else _NOTHING for k, p in enumerate(body)]
            for i, span in zip(open_jobs, _locate_jobs(free, [jobs[i] for i in open_jobs]) if free else []):
                if span:
                    theirs = _words(" ".join(jobs[i].identity))
                    words = set().union(*(_words(p.text) for p in body[span[0]:span[1]])) & theirs
                    names = {w for w in words if not w.isdigit() and not _MONTH.match(w)}
                    candidates.append((bool(names), len(names), len(words), -number, i, span))
        if not candidates:
            break
        added = False
        for named, _, _, number, i, span in sorted(candidates, key=lambda c: c[:5], reverse=True):
            place = (-number, span)
            free = not any(
                other == place[0] and a < span[1] and span[0] < b for other, (a, b) in located.values()
            )
            if i not in located and free and (named or len(bodies) == 1 or not any(c[0] for c in candidates if c[4] == i)):
                located[i] = place
                added = True
        if not added:
            break
    return located


def _align(score: list[list[float]], weight: list[int]) -> tuple[float, list[list[int]]]:
    """Assign paragraphs to jobs that follow each other, with maximal similarity."""
    n, m = len(score), len(score[0]) if score else 0
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    choice: dict[tuple[int, int], str] = {}
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            options = {"next": best[i][j + 1], "skip": best[i + 1][j]}
            if score[i][j] >= 0.7:
                # Lines of one job's heading stand together.
                together = i + 1 < n and score[i + 1][j] >= 0.7
                options["take"] = score[i][j] * weight[i] + (0.5 if together else 0.0) + best[i + 1][j]
            choice[i, j] = max(options, key=lambda k: (options[k], k == "take"))
            best[i][j] = options[choice[i, j]]
    taken: list[list[int]] = [[] for _ in range(m)]
    i = j = 0
    while i < n and j < m:
        step = choice[i, j]
        if step == "take":
            taken[j].append(i)
        if step == "next":
            j += 1
        else:
            i += 1
    return best[0][0], taken


def _heading_span(rows: list[int]) -> tuple[int, int] | None:
    """The first lines that stand together; later matches are only mentions."""
    if not rows:
        return None
    first = last = rows[0]
    for row in rows[1:]:
        if row - last > 2:
            break
        last = row
    return first, last + 1


def _place_experience(
    document: FlowDocument, found: list[_Section], sections: list[_Section], lines: list[ContentLine],
) -> None:
    jobs = _jobs(lines)
    section = max(found, key=lambda s: sum(len(p.text) for p in s.body))
    # Jobs usually follow the heading, but can also stand in columns of their own.
    owned = {id(p) for s in sections for p in [s.heading, *s.body]}
    flows = list(document.flows())
    heading_at = next(i for i, f in enumerate(flows) if any(p is section.heading for p in f.paragraphs))
    places = [(section.flow, section.body)] + [
        (flow, free) for flow in flows[heading_at:]
        if (free := [p for p in flow.paragraphs if id(p) not in owned])
    ]
    located = _assign_jobs([body for _, body in places], jobs)
    if not located:
        if section.body:
            _replace_unlocated(section, lines)
        else:
            _insert_after(section.flow, section.heading, [line.text for line in lines])
        return

    # Jobs that could not be found follow the job before them, under their own title.
    # Entries of a section that stays as it is, such as projects, are there already.
    kept = [p for s in sections if s.kind not in _EDITABLE for p in s.body if not p.bullet]
    content = {i: list(jobs[i].lines) for i in located}
    for i, job in enumerate(jobs):
        if i not in content and job.lines and not _is_among(job, kept):
            before = [k for k in located if k < i]
            content[max(before) if before else min(located)] += _titled(job)

    ordinary = [
        p for f in document.flows() for p in f.paragraphs
        if p.align in ("left", "both") and len(p.text.split()) >= 8 and not p.style.bold
    ]
    fallback: Paragraph | None = None
    if ordinary:
        usual = _typical(ordinary)
        fallback = replace(usual, align="left", line_height=min(usual.line_height, 1.35 * usual.style.size))
    for number, (flow, body) in enumerate(places):
        order = sorted((i for i in located if located[i][0] == number), key=lambda i: located[i][1])
        if not order:
            continue
        spans = [located[i][1] for i in order]
        bullet = _bullet_template(body, spans, fallback)
        for start, stop in spans:
            for p in body[start:stop]:
                p.keep_next = True
        for i, (start, stop), end in zip(order, spans, [s[0] for s in spans[1:]] + [len(body)]):
            _replace_role_body(flow, body[start:stop], body[stop:end], content[i], bullet)


def _is_among(job: _Job, paragraphs: list[Paragraph]) -> bool:
    title = _words(job.identity[-1]) if job.identity else set()
    return len(title) >= 2 and any(len(title & _words(p.text)) >= 0.8 * len(title) for p in paragraphs)


def _titled(job: _Job) -> list[ContentLine]:
    """The job under its own title; its intro stays in place among the other lines."""
    lines = [replace(line, kind="text") if line.kind == "intro" else line for line in job.lines]
    return [ContentLine("identity", " | ".join(job.identity)), *lines] if job.identity else lines


def _bold(p: Paragraph) -> Paragraph:
    return replace(
        p, bullet="", text_x=p.bullet_x if p.bullet else p.text_x, keep_next=True,
        runs=[Run(r.text, replace(r.style, bold=True, italic=False)) for r in p.runs],
    )


def _replace_unlocated(section: _Section, lines: list[ContentLine]) -> None:
    """No job was recognised: keep short lines, replace the text between them."""
    lines = [line for job in _jobs(lines) for line in _titled(job)]
    prose = [p for p in section.body if p.text and (p.bullet or len(p.text.split()) >= _INTRO_MIN_WORDS)]
    if not prose:
        _insert_after(section.flow, section.body[-1], [line.text for line in lines])
        return
    template = _typical(prose)
    gap = min(template.gap, 0.35 * template.line_height)
    new = [
        _bold(_copy(template, line.text, max(gap, 0.5 * template.line_height)))
        if line.kind == "identity" else _copy(template, line.text, gap) for line in lines
    ]
    new[0].gap = prose[0].gap
    _widen(new, section.flow)
    _swap(section.flow, prose, new, _index(section.flow, prose[0]))


def _bullet_template(
    body: list[Paragraph], spans: list[tuple[int, int]], fallback: Paragraph | None,
) -> Paragraph:
    heading = {i for a, b in spans for i in range(a, b)}
    content = [p for i, p in enumerate(body) if i not in heading]
    bullets = [p for p in content if p.bullet]
    if bullets:
        return _typical(bullets)
    if content:
        return _typical(content)
    last = body[spans[0][1] - 1]
    if fallback:
        shift = last.text_x - fallback.text_x
        return replace(
            fallback, text_x=last.text_x, bullet_x=fallback.bullet_x + shift, wrap_x=last.wrap_x,
        )
    return replace(last, runs=[Run("", replace(last.style, bold=False, italic=False))])


def _is_note(p: Paragraph) -> bool:
    """A short remark with a year, such as "Acquired by Acme in 2021"."""
    return (
        not p.bullet and bool(_YEAR.search(p.text)) and len(p.text.split()) <= _IDENTITY_MAX_WORDS
        and not p.text.rstrip("*").endswith(".")
    )


def _is_intro(p: Paragraph, position: int, old: list[Paragraph]) -> bool:
    """Prose between the job's heading and its bullets."""
    return bool(_HIGHLIGHTS.match(p.text)) or (
        not p.bullet and position < next((i for i, q in enumerate(old) if q.bullet), 0)
        and len(p.text.split()) >= 4
    )


def _replace_role_body(
    flow: Flow, heading: list[Paragraph], old: list[Paragraph],
    lines: list[ContentLine], bullet: Paragraph,
) -> None:
    old = [p for p in old if p.text and any(q is p for q in flow.paragraphs)]
    intros = [p for i, p in enumerate(old) if _is_intro(p, i, old) and not _TECH_LINE.match(p.text)]
    tech = [p for p in old if _TECH_LINE.match(p.text)]
    # Notes and title lines are at the top of the job; further down, a short
    # line is a sub-heading of the old text, which the new text replaces.
    # A note below the last line of the job belongs to the next job's heading.
    content = [i for i, p in enumerate(old) if p.bullet or (len(p.text.split()) >= 4 and not _is_note(p))]
    top = content[0] if content else len(old)
    bottom = content[-1] + 1 if content else len(old)
    notes = [p for p in old[:top] + old[bottom:] if _is_note(p)]
    heading_area = old[:top]
    old = [p for p in old if not any(p is n for n in notes)]
    intros = [p for p in intros if not any(p is n for n in notes)]
    new_intro = [line.text for line in lines if line.kind == "intro"]
    # Short lines above the bullets are the job's title or the company, also when
    # the content repeats them in one line.
    first_bullet = next((i for i, p in enumerate(old) if p.bullet), 0)
    titles = [p for p in old[:first_bullet] if len(p.text.split()) < 4 and any(p is q for q in heading_area)]
    above = {w for p in old[:first_bullet] for w in _words(p.text)}
    if titles and new_intro and len(_words(" ".join(new_intro)) & above) >= 0.8 * len(_words(" ".join(new_intro))):
        new_intro = []
    if titles:
        heading = heading + titles
        old = [p for p in old if not any(p is t for t in titles)]
    special = {id(p) for p in intros + tech}
    bullets = [p for p in old if id(p) not in special]

    item = _typical(bullets) if bullets else bullet
    gaps = [p.gap for p in bullets[1:]]
    gap = statistics.median(gaps) if gaps else min(item.gap, 0.5 * item.line_height)
    first_gap = old[0].gap if old else max(gap, 0.15 * item.line_height)

    new_tech = [line.text for line in lines if line.kind == "labelled"]
    new_items = [line for line in lines if line.kind in ("bullet", "text", "identity")]
    numbered = _NUMBERED.match(bullets[0].text) if bullets else None
    if numbered:
        new_items = [
            replace(line, text=f"{i}{numbered[1]} {line.text}") for i, line in enumerate(new_items, start=1)
        ]
    prose = next(iter(intros), None) or (bullets[0] if bullets and not bullets[0].bullet else _unbulleted(item))
    new: list[Paragraph] = []
    new += [_copy(prose, t) for t in new_intro] if new_intro else intros
    new += [
        _bold(_copy(item, line.text, max(gap, 0.6 * item.line_height)))
        if line.kind == "identity" else _copy(item, line.text, gap) for line in new_items
    ]
    if new_tech:
        new += [_copy(tech[min(i, len(tech) - 1)] if tech else item, t, gap if not tech else None)
                for i, t in enumerate(new_tech)]
    else:
        new += tech
    if not new:
        return
    fresh = [p for p in new if not any(p is q for q in old)]
    _widen([p for p in fresh if p.align in ("left", "both")], flow)
    if new[0] in fresh:
        new[0].gap = first_gap

    at = _index(flow, old[0]) if old else _index(flow, heading[-1]) + 1
    replaced = [p for p in old if not any(p is q for q in new)]
    kept = [p for p in old if any(p is q for q in new)]
    for p in kept:
        del flow.paragraphs[_index(flow, p)]
    if replaced:
        at = min(at, len(flow.paragraphs))
    _swap(flow, replaced, new, at)


def _unbulleted(p: Paragraph) -> Paragraph:
    if not p.bullet:
        return p
    return replace(p, bullet="", text_x=p.bullet_x)
