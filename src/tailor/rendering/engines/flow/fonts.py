"""PDF font names -> font families available in Word and LibreOffice."""
from __future__ import annotations

import re

# Families that Word installs, or for which the production image has a font with
# the same widths (Carlito, Caladea, Liberation).
_KNOWN = (
    "Arial", "Arial Black", "Arial Narrow", "Book Antiqua", "Bookman Old Style", "Calibri",
    "Calibri Light", "Cambria", "Candara", "Century Gothic", "Comic Sans MS", "Consolas",
    "Constantia", "Corbel", "Courier New", "Franklin Gothic", "Garamond", "Georgia", "Impact",
    "Lucida Console", "Lucida Sans", "Microsoft Sans Serif", "Palatino Linotype", "Segoe UI",
    "Segoe UI Light", "Segoe UI Semibold", "Segoe UI Symbol", "Tahoma", "Times New Roman", "Trebuchet MS",
    "Verdana",
)
_BY_KEY = {name.replace(" ", "").lower(): name for name in _KNOWN}
_ALIASES = {
    "times": "Times New Roman", "timesnewromanps": "Times New Roman",
    "liberationserif": "Times New Roman", "liberationsans": "Arial", "liberationmono": "Courier New",
    "helvetica": "Arial", "helveticaneue": "Arial", "carlito": "Calibri", "caladea": "Cambria",
    "courier": "Courier New", "trebuchet": "Trebuchet MS", "palatino": "Palatino Linotype",
}
_SUBSET = re.compile(r"^[A-Z]{6}\+")
_WEIGHTS = re.compile(
    r"(thin|extralight|light|regular|medium|demibold|semibold|extrabold|bold|black|heavy|book|roman|"
    r"italic|oblique)+$"
)
_OWN_FAMILY_WEIGHT = re.compile(r"(light|semibold)")
_MONO_FLAG = 8
# The serif flag of embedded fonts is unreliable, so serif fonts are recognised by name.
_SERIF_NAME = re.compile(
    r"serif|roman|times|garamond|playfair|merriweather|lora|baskerville|crimson|slab|bodoni|didot|"
    r"georgia|cambria|palatino|bookman|century(?!gothic)|minion|caslon|charter|libre|lmr|cmr|nimbusrom"
)
# Text this much narrower than Helvetica is closer to Calibri than to Arial.
_NARROW = 0.94


def font_family(pdf_name: str, flags: int, width_ratio: float | None = None) -> str:
    """Best available family for a PDF font.

    Embedded fonts that cannot be expected on the user's machine are replaced
    by a common family of the same kind.  *width_ratio* is the width of the
    text relative to Helvetica; it picks the substitute that wraps alike.
    """
    base, _, variant = (re.split(r"([-,])", _SUBSET.sub("", pdf_name or ""), maxsplit=1) + ["", ""])[:3]
    key = re.sub(r"(ps)?mt$", "", base.replace(" ", "").lower())
    # Some weights are families of their own in Word: Calibri-Light is "Calibri Light".
    weight = _OWN_FAMILY_WEIGHT.match(variant.replace(" ", "").lower())
    if weight and (name := _BY_KEY.get(key + weight.group(1))):
        return name
    for candidate in (key, _WEIGHTS.sub("", key)):
        name = _ALIASES.get(candidate) or _BY_KEY.get(candidate) or _BY_KEY.get(candidate + "ms")
        if name:
            return name
    if flags & _MONO_FLAG:
        return "Courier New"
    if _SERIF_NAME.search(key.replace("sansserif", "")) and "sans" not in key:
        return "Times New Roman" if (width_ratio or 1) < _NARROW else "Cambria"
    return "Calibri" if width_ratio is not None and width_ratio < _NARROW else "Arial"


def is_bold(pdf_name: str, flags: int) -> bool:
    name = pdf_name.lower()
    return bool(flags & 16) or any(w in name for w in ("bold", "black", "heavy"))


def is_italic(pdf_name: str, flags: int) -> bool:
    name = pdf_name.lower()
    return bool(flags & 2) or "italic" in name or "oblique" in name
