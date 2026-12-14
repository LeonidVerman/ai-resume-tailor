"""Page model shared by the reader, placement and writer.

All coordinates are PDF points from the top left corner of the page.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator


@dataclass(frozen=True)
class Style:
    """Character formatting of a run."""
    font: str
    size: float
    bold: bool
    italic: bool
    color: str            # RRGGBB
    underline: bool = False
    link: str = ""
    tracking: float = 0.0     # extra space after each letter


@dataclass
class Run:
    text: str             # "\t" moves to the next tab stop
    style: Style


@dataclass
class TabStop:
    x: float
    right: bool = False


@dataclass
class Art:
    """A filled rectangle (``fill``) or picture (``png``)."""
    x: float
    y: float
    width: float
    height: float
    order: int            # paint order
    fill: str = ""
    png: bytes = b""


@dataclass
class Paragraph:
    runs: list[Run]
    text_x: float                 # left edge of the text
    wrap_x: float                 # right edge at which lines break
    top: float                    # top of the first line box
    bottom: float                 # bottom of the last line box
    line_height: float
    gap: float = 0.0              # space above
    align: str = "left"           # left | center | right | both
    center_x: float = 0.0
    bullet: str = ""
    bullet_x: float = 0.0
    bullet_style: Style | None = None
    bullet_rise: float = 0.0      # the bullet is raised this much above the baseline
    tabs: list[TabStop] = field(default_factory=list)
    keep_next: bool = False       # stay on the page of the next paragraph
    page: int = 0                 # source page
    art: list[Art] = field(default_factory=list)   # moves with the paragraph

    @property
    def text(self) -> str:
        return " ".join("".join(r.text for r in self.runs).split())

    @property
    def style(self) -> Style:
        """Style of most of the text."""
        return max(self.runs, key=lambda r: len(r.text.strip())).style


    def rule_room(self, line_height: float) -> float:
        """Space that the rules under a heading need below its line."""
        if self.bottom - self.top > 1.6 * self.line_height:
            return 0.0
        return max(
            [a.y + a.height + 1 - self.top - line_height for a in self.art if a.height < 5 and a.width > 40],
            default=0.0,
        )


@dataclass
class Flow:
    """Paragraphs that follow each other in one column."""
    paragraphs: list[Paragraph]
    x0: float
    x1: float


@dataclass
class Column:
    x0: float
    x1: float
    blocks: list["Flow | Columns"]


@dataclass
class Columns:
    columns: list[Column]
    # A column written as a table floating beside the others, which then flow
    # as ordinary text: page breaks keep headings with what follows them.
    sidebar: int | None = None


@dataclass
class PageGroup:
    """One or more source pages whose text flows on continuously."""
    width: float
    height: float
    blocks: list["Flow | Columns"]
    pinned: list[Art]             # fixed to the first page of the group
    repeated: list[Art]           # page-high artwork, on every page
    fixed: list[Flow] = field(default_factory=list)   # text on a band at the foot of the page
    header_bottom: float = 0.0    # lower edge of the artwork behind the header
    foot_room: float = 0.0        # space at the foot of the page that text must leave free


@dataclass
class FlowDocument:
    groups: list[PageGroup]
    left: float                   # text area of the pages
    right: float
    top: float
    bottom: float                 # bottom margin

    def flows(self) -> Iterator[Flow]:
        for group in self.groups:
            yield from iter_flows(group.blocks)


def iter_flows(blocks: "list[Flow | Columns]") -> Iterator[Flow]:
    for block in blocks:
        if isinstance(block, Flow):
            yield block
        else:
            for column in block.columns:
                yield from iter_flows(column.blocks)
