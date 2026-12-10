"""Bullets, rules, icons and heading bands that are part of a page-size background picture.

They would stay behind when the text moves.  This module finds them next to the
text, paints them over in the picture, and returns them as separate artwork.
"""
from __future__ import annotations

from collections import Counter

from tailor.rendering.engines.flow.model import Art

_DPI = 200
_LEFT_REACH = 40.0             # bullets and icons are at most this far left of the text
_DOT_REACH = 28.0
_RULE_REACH = 60.0             # rules are at most this far below the text
_DIFFERENT = 60                # summed RGB distance of a visible detail
_DOT = (1.2, 6.0)
_ICON_MAX = 22.0
_RULE_MIN_LENGTH = 40.0
_RULE_MAX_HEIGHT = 3.5
_BAND_HEIGHT = (11.0, 42.0)
_BUSY = 60                     # more colours than this in a coarse grid: a photo or gradient

Box = tuple[int, int, int, int]        # pixels: x0, y0, x1, y1 (exclusive)


class _Picture:
    def __init__(self, page, rect) -> None:
        import fitz

        self.pix = page.get_pixmap(clip=rect, dpi=_DPI, colorspace=fitz.csRGB, alpha=False)
        self.scale = _DPI / 72
        self.width, self.height = self.pix.width, self.pix.height

    def is_busy(self) -> bool:
        colors = {
            tuple(v >> 4 for v in self.color(x * (self.width - 1) // 30, y * (self.height - 1) // 30))
            for x in range(31) for y in range(31)
        }
        return len(colors) > _BUSY

    def to_pixel(self, x: float, y: float) -> tuple[int, int]:
        return round(x * self.scale) - self.pix.x, round(y * self.scale) - self.pix.y

    def color(self, x: int, y: int) -> tuple[int, int, int]:
        i = y * self.pix.stride + 3 * x
        samples = self.pix.samples_mv
        return samples[i], samples[i + 1], samples[i + 2]

    def clamp(self, box: Box) -> Box:
        return max(0, box[0]), max(0, box[1]), min(self.width, box[2]), min(self.height, box[3])

    def art(self, box: Box, fill: str = "", png: bytes = b"") -> Art:
        x0, y0 = (box[0] + self.pix.x) / self.scale, (box[1] + self.pix.y) / self.scale
        return Art(
            x0, y0, (box[2] - box[0]) / self.scale, (box[3] - box[1]) / self.scale, 0, fill=fill, png=png,
        )

    def crop(self, box: Box) -> bytes:
        import fitz

        target = fitz.Pixmap(fitz.csRGB, self._irect(box), False)
        target.copy(self.pix, self._irect(box))
        return target.tobytes("png")

    def erase(self, box: Box, color: tuple[int, int, int], margin: int = 1) -> None:
        grown = self.clamp((box[0] - margin, box[1] - margin, box[2] + margin, box[3] + margin))
        self.pix.set_rect(self._irect(grown), color)

    def _irect(self, box: Box):
        import fitz

        return fitz.IRect(box[0] + self.pix.x, box[1] + self.pix.y, box[2] + self.pix.x, box[3] + self.pix.y)


def _distance(a, b) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])


def lift_details(
    page, rect, lines: list[tuple[float, float, float, float]], known: list[Art],
) -> tuple[bytes, list[Art], list[Art]]:
    """Return (cleaned picture, bullet dots, rules and icons).

    *page* is the page without text, *rect* the area of the picture, and *lines*
    are the text lines as (x0, x1, baseline, font size).  *known* dots are artwork
    of their own and only have to disappear from the picture.
    """
    picture = _Picture(page, rect)
    dots: list[Art] = []
    details: list[Art] = []
    if picture.is_busy():
        return picture.pix.tobytes("png"), dots, details
    for dot in known:
        box = picture.clamp((*picture.to_pixel(dot.x, dot.y), *picture.to_pixel(dot.x + dot.width, dot.y + dot.height)))
        if box[0] < box[2] and box[1] < box[3]:
            picture.erase(box, picture.color(max(0, box[0] - 4), (box[1] + box[3]) // 2), margin=2)
    for line in lines:
        _lift_band_behind(picture, *line, details)
    for x0, _, baseline, size in lines:
        left, top = picture.to_pixel(x0 - _LEFT_REACH, baseline - 1.3 * size)
        right, bottom = picture.to_pixel(x0 - 1.5, baseline + 0.7 * size)
        _lift_left_of_line(picture, picture.clamp((left, top, right, bottom)), dots, details)
    for x0, x1, baseline, size in lines:
        _lift_rule(picture, min(x0 + 8, (x0 + x1) / 2), baseline + 0.25 * size, _RULE_REACH, details)
        _lift_rule(picture, x1 + 12, baseline - 0.9 * size, 1.3 * size, details)      # beside a heading
    return picture.pix.tobytes("png"), dots, details


def _lift_left_of_line(picture: _Picture, window: Box, dots: list[Art], details: list[Art]) -> None:
    x0, y0, x1, y1 = window
    if x1 - x0 < 6 or y1 - y0 < 6:
        return
    colors = {(x, y): picture.color(x, y) for y in range(y0, y1) for x in range(x0, x1)}
    background, _ = Counter(colors.values()).most_common(1)[0]
    different = {p for p, c in colors.items() if _distance(c, background) > _DIFFERENT}
    if not different or len(different) > 0.4 * len(colors):
        return
    components = _components(different)
    if len(components) > 2:
        return  # a pattern
    for box, count in components:
        if 0 < box[0] <= x0 or 0 < box[1] <= y0 or x1 <= box[2] < picture.width or y1 <= box[3] < picture.height:
            continue  # part of something larger, such as a divider
        width, height = ((box[2] - box[0]) / picture.scale, (box[3] - box[1]) / picture.scale)
        filled = count / ((box[2] - box[0]) * (box[3] - box[1]))
        near = (x1 - box[0]) / picture.scale <= _DOT_REACH
        if near and _DOT[0] <= min(width, height) and max(width, height) <= _DOT[1] and filled > 0.5:
            middle = colors[(box[0] + box[2]) // 2, (box[1] + box[3]) // 2]
            dots.append(picture.art(box, fill="".join(f"{v:02X}" for v in middle)))
        elif _DOT[1] < max(width, height) <= _ICON_MAX:
            details.append(picture.art(box, png=picture.crop(box)))
        else:
            continue
        picture.erase(box, background)


def _components(pixels: set[tuple[int, int]]) -> list[tuple[Box, int]]:
    """Bounding boxes and sizes of the connected areas, joined when they are close."""
    result = []
    open_pixels = set(pixels)
    while open_pixels:
        stack = [open_pixels.pop()]
        x0 = x1 = stack[0][0]
        y0 = y1 = stack[0][1]
        count = 0
        while stack:
            x, y = stack.pop()
            count += 1
            x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
            for dx in (-2, -1, 0, 1, 2):
                for dy in (-2, -1, 0, 1, 2):
                    neighbour = (x + dx, y + dy)
                    if neighbour in open_pixels:
                        open_pixels.remove(neighbour)
                        stack.append(neighbour)
        result.append(((x0, y0, x1 + 1, y1 + 1), count))
    return result


def _lift_band_behind(
    picture: _Picture, x0: float, x1: float, baseline: float, size: float, details: list[Art],
) -> None:
    """Find a filled rectangle that is little higher than the text on it."""
    x, y = picture.to_pixel((x0 + x1) / 2, baseline - 0.35 * size)
    if not (0 < x < picture.width - 1 and 0 < y < picture.height - 1):
        return
    color = picture.color(x, y)
    limit = round(_BAND_HEIGHT[1] * picture.scale)

    def reach(dx: int, dy: int, most: int) -> int:
        steps, px, py = 0, x, y
        while steps < most and 0 <= px + dx < picture.width and 0 <= py + dy < picture.height and (
            _distance(picture.color(px + dx, py + dy), color) < _DIFFERENT // 2
        ):
            px, py, steps = px + dx, py + dy, steps + 1
        return steps

    up, down = reach(0, -1, limit), reach(0, 1, limit)
    height = (up + down + 1) / picture.scale
    if not _BAND_HEIGHT[0] <= height <= _BAND_HEIGHT[1]:
        return
    left, right = reach(-1, 0, picture.width), reach(1, 0, picture.width)
    box = (x - left, y - up, x + right + 1, y + down + 1)
    width = (box[2] - box[0]) / picture.scale
    if width < x1 - x0 or width > 0.9 * picture.width / picture.scale:
        return
    corners = [(box[0] + 2, box[1] + 2), (box[2] - 3, box[1] + 2), (box[0] + 2, box[3] - 3), (box[2] - 3, box[3] - 3)]
    if any(_distance(picture.color(*c), color) >= _DIFFERENT for c in corners):
        return
    above, below = picture.color(x, max(0, box[1] - 4)), picture.color(x, min(picture.height - 1, box[3] + 3))
    if _distance(above, below) >= _DIFFERENT:
        return  # the edge of a larger area
    details.append(picture.art(box, fill="".join(f"{v:02X}" for v in color)))
    picture.erase(box, above, margin=3)


def _lift_rule(picture: _Picture, x: float, y: float, reach: float, details: list[Art]) -> None:
    """Find a thin horizontal line that passes *x* between *y* and *y* + *reach*."""
    column, top = picture.to_pixel(x, y)
    _, bottom = picture.to_pixel(0, y + reach)
    if not 0 <= column < picture.width:
        return
    top, bottom = max(2, top), min(picture.height - 2, bottom)
    limit = round(_RULE_MAX_HEIGHT * picture.scale)
    row = top
    while row < bottom:
        background = picture.color(column, row - 1)
        if _distance(picture.color(column, row), background) <= _DIFFERENT:
            row += 1
            continue
        end = row
        while end < bottom and _distance(picture.color(column, end), background) > _DIFFERENT // 2:
            end += 1
        if end - row > limit or end == bottom:
            return  # a filled area, not a line
        middle = (row + end) // 2
        color = picture.color(column, middle)
        left = right = column
        while left > 0 and _distance(picture.color(left - 1, middle), color) < _DIFFERENT:
            left -= 1
        while right < picture.width - 1 and _distance(picture.color(right + 1, middle), color) < _DIFFERENT:
            right += 1
        length = (right - left) / picture.scale
        if _RULE_MIN_LENGTH <= length < 0.97 * picture.width / picture.scale:
            box = (left, row, right + 1, end)
            details.append(picture.art(box, fill="".join(f"{v:02X}" for v in color)))
            picture.erase(box, background)
        return
