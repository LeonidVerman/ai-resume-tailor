"""Filled shapes, rules, pictures and icons of a PDF page."""
from __future__ import annotations

from tailor.rendering.engines.flow.baked_art import lift_details
from tailor.rendering.engines.flow.model import Art

_MIN_SIDE = 0.3
_MIN_AREA = 0.5
_DOT_SIZE = 6.0                # larger shapes are not bullet dots
_PICTURE_DPI = 200
_LARGE_CURVE = 0.25            # share of the page above which a curved shape is background


def _hex(color, opacity: float | None = None) -> str:
    """RRGGBB of a colour, blended with white when it is transparent."""
    alpha = 1.0 if opacity is None else opacity
    return "".join(
        f"{round((alpha * max(0.0, min(1.0, float(c))) + 1 - alpha) * 255):02X}" for c in color[:3]
    )


def read_artwork(page, text_free_page, lines: list[tuple[float, float, float, float]]) -> tuple[list[Art], list[Art]]:
    """Return (artwork in paint order, bullet dots).

    *lines* are the text lines as (x0, x1, baseline, font size).

    Curved shapes and pictures are rendered from *text_free_page*, a copy of the
    page without text, so masks and transparency come out right.
    """
    fills = _filled_rectangles(page)
    dots = [f for f in fills if 1 < f.width <= _DOT_SIZE and f.height <= _DOT_SIZE]
    pictures = _pictures(page, text_free_page)

    page_area = page.rect.width * page.rect.height
    background = [p for p in pictures if p.width * p.height > 0.25 * page_area]
    details: list[Art] = []
    for picture in background:
        if picture.width * picture.height > 0.5 * page_area:
            rect = (picture.x, picture.y, picture.x + picture.width, picture.y + picture.height)
            picture.png, baked_dots, baked = lift_details(text_free_page, rect, lines)
            dots += baked_dots
            details += baked
    ordered = background + fills + details + [p for p in pictures if p not in background]
    for order, art in enumerate(ordered, start=1):
        art.order = order
    return ordered, dots


def _filled_rectangles(page) -> list[Art]:
    """Rectangles and axis-aligned strokes, clipped to the clip paths around them."""
    import fitz

    result: list[Art] = []

    def add(rect, color: str, clips) -> None:
        for _, scissor in clips:
            rect = rect & scissor
        rect = rect & page.rect
        if (
            not rect.is_empty and min(rect.width, rect.height) >= _MIN_SIDE
            and rect.width * rect.height >= _MIN_AREA
        ):
            result.append(Art(rect.x0, rect.y0, rect.width, rect.height, 0, fill=color))

    clips: list[tuple[int, object]] = []
    for drawing in page.get_drawings(extended=True):
        level = int(drawing.get("level", 0))
        while clips and clips[-1][0] >= level:
            clips.pop()
        if drawing.get("type") == "clip":
            if drawing.get("scissor") is not None:
                clips.append((level, fitz.Rect(drawing["scissor"])))
            continue
        items = drawing.get("items") or []
        if drawing.get("fill"):
            color, kinds = _hex(drawing["fill"], drawing.get("fill_opacity")), {item[0] for item in items}
            box = fitz.Rect(drawing["rect"])
            if kinds == {"re"}:
                for item in items:
                    add(fitz.Rect(item[1]), color, clips)
            elif (box.width <= _DOT_SIZE and box.height <= _DOT_SIZE) or (
                kinds <= {"l", "qu"} and len(items) <= 5
            ):
                add(box, color, clips)
        elif drawing.get("color") and (drawing.get("width") or 0) > 0:
            color, half = _hex(drawing["color"], drawing.get("stroke_opacity")), max(drawing["width"], 0.5) / 2
            for x0, y0, x1, y1 in _segments(items):
                if abs(y1 - y0) < 0.5:
                    add(fitz.Rect(min(x0, x1), y0 - half, max(x0, x1), y0 + half), color, clips)
                elif abs(x1 - x0) < 0.5:
                    add(fitz.Rect(x0 - half, min(y0, y1), x0 + half, max(y0, y1)), color, clips)
    return result


def _segments(items):
    for item in items:
        if item[0] == "l":
            yield item[1].x, item[1].y, item[2].x, item[2].y
        elif item[0] == "re":
            r = item[1]
            yield r.x0, r.y0, r.x1, r.y0
            yield r.x0, r.y1, r.x1, r.y1
            yield r.x0, r.y0, r.x0, r.y1
            yield r.x1, r.y0, r.x1, r.y1


def _pictures(page, text_free_page) -> list[Art]:
    import fitz

    boxes = [r for info in page.get_images(full=True) for r in page.get_image_rects(info[0])]
    page_area = page.rect.width * page.rect.height
    for drawing in page.get_drawings():
        box = fitz.Rect(drawing["rect"])
        curved = any(item[0] == "c" for item in drawing["items"])
        if curved and max(box.width, box.height) > _DOT_SIZE and (
            box.width * box.height < _LARGE_CURVE * page_area
        ):
            boxes.append(box)

    merged: list = []
    for box in boxes:
        box = fitz.Rect(box) & page.rect
        if box.is_empty or min(box.width, box.height) < _MIN_SIDE:
            continue
        overlapping = [m for m in merged if (m + (-1, -1, 1, 1)).intersects(box)]
        for m in overlapping:
            box |= m
            merged.remove(m)
        merged.append(box)
    return [
        Art(b.x0, b.y0, b.width, b.height, 0,
            png=text_free_page.get_pixmap(clip=b, dpi=_PICTURE_DPI).tobytes("png"))
        for b in merged
    ]
