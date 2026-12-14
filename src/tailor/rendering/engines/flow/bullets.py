"""Bullets drawn like the PDF's: the same size, shape and height above the baseline.

A PDF bullet can be a glyph of any font, a vector dot or a tiny picture.  Each
one is measured from the rendered page and replaced by an Arial glyph whose ink
has the same diameter and centre, so it does not depend on the font of the text.
"""
from __future__ import annotations

from dataclasses import replace

from tailor.rendering.engines.flow.model import Paragraph

FONT = "Arial"
# Ink of Arial glyphs as LibreOffice draws them, relative to the font size:
# (diameter, height of the centre above the baseline).
_GLYPHS = {
    "round": ("•", 0.240, 0.347),
    "square": ("▪", 0.220, 0.328),
    "hollow": ("◦", 0.240, 0.330),
}
_MEASURED = set("•●▪■◦○∙·⁃") | {chr(c) for c in range(0xF000, 0xF100)}
_ZOOM = 8
_INK = 90                 # summed RGB distance from the background
_SIZE_RANGE = (0.5, 3.0)  # bullet font size relative to the text


def measure_bullets(page, paragraphs: list[Paragraph]) -> None:
    """Size and lift the bullets of *paragraphs*, whose ``top`` is still the first baseline."""
    unmeasured: list[Paragraph] = []
    measured: list[tuple[str, Paragraph]] = []
    for p in paragraphs:
        if not p.bullet or p.bullet not in _MEASURED or p.bullet_style is None:
            continue
        original = p.bullet
        ink = _ink(page, p)
        if ink is None:
            unmeasured.append(p)
            continue
        diameter, centre, shape = ink
        glyph, ratio, rise = _GLYPHS[shape]
        text = p.style.size
        size = min(max(diameter / ratio, _SIZE_RANGE[0] * text), _SIZE_RANGE[1] * text)
        p.bullet = glyph
        p.bullet_style = replace(p.bullet_style, font=FONT, size=round(2 * size) / 2, bold=False, italic=False)
        p.bullet_rise = round(centre - rise * p.bullet_style.size, 1)
        measured.append((original, p))
    # Text can cover a bullet's ink; it looks like the others of its list.
    for p in unmeasured:
        like = next((m for original, m in measured if original == p.bullet and abs(m.bullet_x - p.bullet_x) < 2), None)
        if like is not None:
            p.bullet, p.bullet_rise = like.bullet, like.bullet_rise
            p.bullet_style = replace(like.bullet_style, color=p.bullet_style.color)


def _ink(page, p: Paragraph) -> tuple[float, float, str] | None:
    """(diameter, centre above the baseline, shape) of the bullet in front of *p*."""
    import fitz

    size, baseline = p.style.size, p.top
    right = p.text_x - 0.5 if p.text_x > p.bullet_x + 2 else p.bullet_x + size
    clip = fitz.Rect(p.bullet_x - 1, baseline - 1.1 * size, right, baseline + 0.35 * size)
    if clip.is_empty or clip.width < 1:
        return None
    pix = page.get_pixmap(clip=clip, matrix=fitz.Matrix(_ZOOM, _ZOOM), alpha=False)
    width, height = pix.width, pix.height
    samples = pix.samples
    n = pix.n
    background = tuple(samples[0:3])

    def is_ink(x: int, y: int) -> bool:
        i = (y * width + x) * n
        return sum(abs(samples[i + k] - background[k]) for k in range(3)) > _INK

    # The bullet is the first column of ink from the left, up to the next gap.
    columns = [any(is_ink(x, y) for y in range(height)) for x in range(width)]
    start = next((x for x, filled in enumerate(columns) if filled), None)
    if start is None:
        return None
    end = start
    while end + 1 < width and columns[end + 1]:
        end += 1
    rows = [y for y in range(height) if any(is_ink(x, y) for x in range(start, end + 1))]
    top, bottom = rows[0], rows[-1]
    box_width, box_height = end - start + 1, bottom - top + 1
    if box_height > 2.5 * box_width or box_width > 2.5 * box_height:
        return None                  # a dash or a rule, not a dot
    filled = sum(is_ink(x, y) for x in range(start, end + 1) for y in range(top, bottom + 1))
    share = filled / (box_width * box_height)
    shape = "square" if share > 0.9 else "round" if share > 0.55 else "hollow"
    diameter = max(box_width, box_height) / _ZOOM
    centre = baseline - (clip.y0 + (top + bottom + 1) / 2 / _ZOOM)
    return diameter, centre, shape
