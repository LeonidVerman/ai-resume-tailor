"""Experimental frame-based PDF→DOCX renderer (geometry-preserving, no IR).

Hypothesis under test (see doc/experiments/pdf2docx_roundtrip.md, "next
step"): a DOCX that pins every PDF text line into an absolutely positioned
Word frame (``w:framePr`` anchored to the page) survives the LibreOffice
DOCX→PDF round trip far better than any flow reconstruction, because nothing
can re-wrap or spill across pages.

What it emits, per PDF page, in paint order:

1. filled vector rectangles (sidebar bands, header bands, rules) as empty
   frame paragraphs with exact size and paragraph shading;
2. raster images (photos, decorations) as frame paragraphs holding the picture;
3. every text line as its own frame paragraph at the line's (x0, y0), with
   runs copied span by span (font family, size, bold, italic, colour).

Pages are separated by hard page breaks so page-anchored frames land on the
right page.  Not a product renderer: no tailoring, no IR, no semantic
structure.  Lives under tailor.eval and is reachable only through
``python -m tailor.eval --renderer frames``.
"""
from __future__ import annotations

import io
import re
from typing import Iterable

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

# Fills smaller than this (pt²) are ignored: bullet dots, glyph artefacts.
_MIN_FILL_AREA_PT2 = 0.5
# Thin rules narrower than this are still kept (h_rules are ~0.5-2 pt tall).
_MIN_FILL_SIDE_PT = 0.3
# Frame width slack so that slightly wider substitute fonts do not wrap.
_WIDTH_SLACK_PT = 6.0


def _twips(pt: float) -> int:
    return int(round(pt * 20))


def _hex(color_int: int) -> str:
    return f"{color_int & 0xFFFFFF:06x}"


def _fill_hex(color) -> str | None:
    """PyMuPDF drawing fill → RRGGBB, or None for no fill."""
    if color is None:
        return None
    r, g, b = (max(0.0, min(1.0, float(c))) for c in color[:3])
    return f"{int(round(r * 255)):02x}{int(round(g * 255)):02x}{int(round(b * 255)):02x}"


_SUBSET_RE = re.compile(r"^[A-Z]{6}\+")


def _font_family(pdf_font_name: str) -> str:
    """'ABCDEE+Calibri-BoldItalic' → 'Calibri'; 'Lato,Bold' → 'Lato'."""
    name = _SUBSET_RE.sub("", pdf_font_name or "")
    name = re.split(r"[-,]", name, maxsplit=1)[0]
    # CamelCase → spaced family names LibreOffice can match ('OpenSans' → 'Open Sans')
    name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    for suffix in (" Bold", " Italic", " Regular", " Light", " Medium", " Semibold", " Black"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name.strip() or "Arial"


def _add_frame_pr(paragraph, x_pt: float, y_pt: float, w_pt: float, h_pt: float) -> None:
    """Pin *paragraph* into an exact-size frame at page coordinates (x, y)."""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    pPr = paragraph._p.get_or_add_pPr()
    fp = OxmlElement("w:framePr")
    fp.set(qn("w:w"), str(max(20, _twips(w_pt))))
    fp.set(qn("w:h"), str(max(20, _twips(h_pt))))
    fp.set(qn("w:hRule"), "exact")
    fp.set(qn("w:wrap"), "none")
    fp.set(qn("w:vAnchor"), "page")
    fp.set(qn("w:hAnchor"), "page")
    fp.set(qn("w:x"), str(_twips(x_pt)))
    fp.set(qn("w:y"), str(_twips(y_pt)))
    fp.set(qn("w:hSpace"), "0")
    fp.set(qn("w:vSpace"), "0")
    # framePr must precede spacing/ind/jc in pPr; insert first.
    pPr.insert(0, fp)


def _zero_spacing(paragraph, line_pt: float | None = None) -> None:
    from docx.enum.text import WD_LINE_SPACING
    from docx.shared import Pt

    pf = paragraph.paragraph_format
    pf.space_before = Pt(0)
    pf.space_after = Pt(0)
    pf.left_indent = Pt(0)
    pf.first_line_indent = Pt(0)
    if line_pt is not None and line_pt > 0:
        pf.line_spacing_rule = WD_LINE_SPACING.EXACTLY
        pf.line_spacing = Pt(line_pt)


def _add_shading(paragraph, fill_hex: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    pPr = paragraph._p.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill_hex)
    pPr.append(shd)


def _iter_fills(page) -> Iterable[tuple[float, float, float, float, str]]:
    """Filled rectangles worth painting: (x0, y0, w, h, fill_hex).

    Uses ``get_drawings(extended=True)`` so a fill is clipped to the scissor
    rectangles of the clip paths enclosing it (a page-size dark rect clipped to
    a sidebar must not paint the whole page).  Paths made only of ``re`` items
    are painted item by item (a path holding many bullet squares must not
    become one black block); tiny curved paths (bullet dots) are painted as
    their bbox; other curved paths (icons, decorations) are skipped.
    """
    import fitz

    clips: list[tuple[int, fitz.Rect]] = []  # (level, scissor) stack
    for d in page.get_drawings(extended=True):
        level = int(d.get("level", 0))
        while clips and clips[-1][0] >= level:
            clips.pop()
        if d.get("type") == "clip":
            sc = d.get("scissor")
            if sc is not None:
                clips.append((level, fitz.Rect(sc)))
            continue
        items = d.get("items", [])
        fill = _fill_hex(d.get("fill"))
        if not fill:
            # Stroke-only paths: paint axis-aligned line segments (section
            # rules, dividers, box edges) as thin rectangles in the stroke
            # colour.  Curves (rings, icons) are skipped.
            stroke = _fill_hex(d.get("color"))
            lw = float(d.get("width") or 0.0)
            if not stroke or lw <= 0:
                continue
            segs: list[tuple[float, float, float, float]] = []
            for it in items:
                if it[0] == "l":
                    (x0, y0), (x1, y1) = (it[1].x, it[1].y), (it[2].x, it[2].y)
                    segs.append((x0, y0, x1, y1))
                elif it[0] == "re":
                    r = fitz.Rect(it[1])
                    segs += [(r.x0, r.y0, r.x1, r.y0), (r.x0, r.y1, r.x1, r.y1),
                             (r.x0, r.y0, r.x0, r.y1), (r.x1, r.y0, r.x1, r.y1)]
            for x0, y0, x1, y1 in segs:
                if abs(y1 - y0) < 0.5:   # horizontal
                    r = fitz.Rect(min(x0, x1), y0 - lw / 2, max(x0, x1), y0 + lw / 2)
                elif abs(x1 - x0) < 0.5:  # vertical
                    r = fitz.Rect(x0 - lw / 2, min(y0, y1), x0 + lw / 2, max(y0, y1))
                else:
                    continue
                for _, sc in clips:
                    r = r & sc
                r = r & page.rect
                if r.is_empty or r.width < _MIN_FILL_SIDE_PT or r.height < _MIN_FILL_SIDE_PT:
                    continue
                yield r.x0, r.y0, max(r.width, 0.5), max(r.height, 0.5), stroke
            continue
        kinds = {it[0] for it in items}
        bbox = d.get("rect")
        if bbox is None or fitz.Rect(bbox).is_empty:
            continue
        bbox = fitz.Rect(bbox)
        if kinds == {"re"}:
            rects = [fitz.Rect(it[1]) for it in items]
        elif bbox.width <= 6.0 and bbox.height <= 6.0:
            rects = [bbox]  # bullet dot
        elif kinds <= {"l", "qu"} and len(items) <= 5:
            rects = [bbox]  # simple closed polygon (band drawn as lines)
        else:
            continue
        for r in rects:
            for _, sc in clips:
                r = r & sc
            r = r & page.rect
            if r.is_empty:
                continue
            w, h = r.width, r.height
            if w < _MIN_FILL_SIDE_PT or h < _MIN_FILL_SIDE_PT or w * h < _MIN_FILL_AREA_PT2:
                continue
            yield r.x0, r.y0, w, h, fill


def _iter_images(page, doc) -> Iterable[tuple[float, float, float, float, bytes]]:
    for info in page.get_images(full=True):
        xref = info[0]
        try:
            rects = page.get_image_rects(xref)
        except Exception:
            rects = []
        if not rects:
            continue
        try:
            pix = doc.extract_image(xref)
            data = pix["image"]
            if pix.get("ext") not in ("png", "jpeg", "jpg"):
                import fitz
                data = fitz.Pixmap(doc, xref).tobytes("png")
        except Exception:
            continue
        for r in rects:
            if r.is_empty or r.width < 2 or r.height < 2:
                continue
            yield r.x0, r.y0, r.width, r.height, data


def pdf_to_frames_docx(pdf_bytes: bytes, docx_out: str) -> dict:
    """Write a frame-per-line DOCX for *pdf_bytes* to *docx_out*; return counters."""
    import fitz
    from docx import Document
    from docx.enum.text import WD_BREAK
    from docx.shared import Pt, RGBColor

    src = fitz.open(stream=pdf_bytes, filetype="pdf")
    document = Document()
    # Drop the empty default paragraph so the first page starts clean.
    for p in list(document.paragraphs):
        p._p.getparent().remove(p._p)

    page0 = src[0]
    section = document.sections[0]
    section.page_width = Pt(page0.rect.width)
    section.page_height = Pt(page0.rect.height)
    for attr in ("left_margin", "right_margin", "top_margin", "bottom_margin",
                 "header_distance", "footer_distance"):
        setattr(section, attr, Pt(0))

    stats = {"pages": len(src), "lines": 0, "fills": 0, "images": 0}
    text_flags = fitz.TEXT_PRESERVE_WHITESPACE

    for pi, page in enumerate(src):
        if pi > 0:
            brk = document.add_paragraph()
            _zero_spacing(brk, 1.0)
            brk.add_run().add_break(WD_BREAK.PAGE)

        for x0, y0, w, h, fill in _iter_fills(page):
            p = document.add_paragraph()
            _add_frame_pr(p, x0, y0, w, h)
            # Shading only paints the paragraph's line box, so make that one
            # exact line as tall as the frame.
            _zero_spacing(p, h)
            _add_shading(p, fill)
            stats["fills"] += 1

        for x0, y0, w, h, data in _iter_images(page, src):
            p = document.add_paragraph()
            _add_frame_pr(p, x0, y0, w, h)
            _zero_spacing(p)
            try:
                p.add_run().add_picture(io.BytesIO(data), width=Pt(w), height=Pt(h))
                stats["images"] += 1
            except Exception:
                p._p.getparent().remove(p._p)

        text = page.get_text("dict", flags=text_flags)
        for block in text["blocks"]:
            if block.get("type") != 0:
                continue
            for line in block["lines"]:
                spans = [s for s in line["spans"] if s.get("text")]
                if not spans or not "".join(s["text"] for s in spans).strip():
                    continue
                lx0, ly0, lx1, ly1 = line["bbox"]
                line_h = max(ly1 - ly0, 1.0)
                p = document.add_paragraph()
                # Frame extends to the page edge: lines are left-aligned at
                # their own x0, so a wider frame changes nothing visually but
                # keeps a wider substitute font from wrapping and being clipped.
                _add_frame_pr(p, lx0, ly0, max(page.rect.width - lx0 - 1.0, (lx1 - lx0) + _WIDTH_SLACK_PT), line_h)
                _zero_spacing(p, line_h)
                for s in spans:
                    run = p.add_run(s["text"])
                    f = run.font
                    f.name = _font_family(s.get("font", ""))
                    f.size = Pt(max(1.0, float(s.get("size", 10.0))))
                    flags = int(s.get("flags", 0))
                    fname = (s.get("font") or "").lower()
                    f.bold = bool(flags & 16) or "bold" in fname or "black" in fname
                    f.italic = bool(flags & 2) or "italic" in fname or "oblique" in fname
                    f.color.rgb = RGBColor.from_string(_hex(int(s.get("color", 0))).upper())
                stats["lines"] += 1

    document.save(docx_out)
    return stats
