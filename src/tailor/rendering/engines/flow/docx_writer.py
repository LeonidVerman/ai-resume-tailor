"""FlowDocument -> DOCX."""
from __future__ import annotations

import io
from itertools import count

from docx import Document
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Pt, RGBColor

from tailor.rendering.engines.flow.model import (
    iter_flows,
    Art, Columns, Flow, FlowDocument, PageGroup, Paragraph, Run, Style,
)

_EMU = 12700
_SLACK = 3.0             # columns are this much wider than the text, against rounding
_HAIRLINE = 1.0          # height of the empty paragraphs Word requires
_PINNED_Z, _ATTACHED_Z = 1000, 1_000_000
_WPS = 'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"'
_REL_HYPERLINK = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"


def write_docx(document: FlowDocument) -> bytes:
    writer = _Writer(document)
    buffer = io.BytesIO()
    writer.docx.save(buffer)
    return buffer.getvalue()


def _twips(points: float) -> str:
    return str(round(points * 20))


def _element(tag: str, **attributes: str):
    element = OxmlElement(tag)
    for name, value in attributes.items():
        element.set(qn(f"w:{name}"), value)
    return element


class _Writer:
    def __init__(self, document: FlowDocument) -> None:
        self._ids = count(1)
        self._after_table = False
        self._beside: tuple[float, float] | None = None     # main column next to a sidebar
        self.docx = Document()
        for p in list(self.docx.paragraphs):
            p._p.getparent().remove(p._p)
        # No single line of a paragraph alone at the foot or head of a page.
        defaults = self.docx.styles.element.find(qn("w:docDefaults")).find(qn("w:pPrDefault")).find(qn("w:pPr"))
        defaults.insert(0, _element("w:widowControl"))

        first = document.groups[0]
        section = self.docx.sections[0]
        section.page_width, section.page_height = Pt(first.width), Pt(first.height)
        section.left_margin = Pt(document.left)
        section.right_margin = Pt(max(0.0, first.width - document.right - _SLACK))
        section.top_margin, section.bottom_margin = Pt(document.top), Pt(document.bottom)
        section.header_distance = section.footer_distance = Pt(0)

        if first.repeated:
            # Page-high artwork lives in the header, so pages added by longer text have it too.
            header = section.header.paragraphs[0]
            self._hairline(header)
            for art in first.repeated:
                self._anchor(header, art, art.x, art.y, "page", _PINNED_Z)
        for number, group in enumerate(document.groups):
            self._write_group(group, document.left, new_page=number > 0)

    # ── Structure ──────────────────────────────────────────────────────────

    def _write_group(self, group: PageGroup, left: float, new_page: bool) -> None:
        anchor = self.docx.add_paragraph()
        self._hairline(anchor)
        anchor.paragraph_format.page_break_before = new_page
        for art in group.pinned + (group.repeated if new_page else []):
            self._anchor(anchor, art, art.x, art.y, "page", _PINNED_Z)
        for flow in group.fixed:
            for p in flow.paragraphs:
                self._write_fixed(p, left)
        first = group.blocks[0] if group.blocks else None
        if isinstance(first, Flow) and first.paragraphs:
            first.paragraphs[0].gap = max(0.0, first.paragraphs[0].gap - _HAIRLINE)
        self._write_blocks(self.docx, group.blocks, left, group.width)

    def _write_fixed(self, p: Paragraph, left: float) -> None:
        """Text in a frame at its position on the page."""
        start = min(p.text_x, p.bullet_x) if p.bullet else p.text_x
        if p.align == "center":
            start = 2 * p.center_x - p.wrap_x
        paragraph = self.docx.add_paragraph()
        self._write_paragraph(paragraph, p, start, 0.0)
        paragraph._p.pPr.insert(0, _element(
            "w:framePr", w=_twips(p.wrap_x - start + 12), hRule="auto", wrap="none",
            vAnchor="page", hAnchor="page", x=_twips(start), y=_twips(p.top), hSpace="0", vSpace="0",
        ))
        for indent in paragraph._p.pPr.findall(qn("w:ind")):
            indent.attrib.pop(qn("w:right"), None)

    def _write_blocks(self, container, blocks: list, left: float, right: float) -> None:
        for block in blocks:
            if isinstance(block, Columns) and block.sidebar is not None:
                self._write_sidebar(container, block, left, right)
            elif isinstance(block, Columns):
                self._write_columns(container, block, left)
            else:
                self._write_flow(container, block, left, right)

    def _write_flow(self, container, flow: Flow, left: float, right: float) -> None:
        paragraphs = flow.paragraphs
        gap = paragraphs[0].gap - (_HAIRLINE if self._after_table else 0) if paragraphs else 0
        self._after_table = False
        if gap > _HAIRLINE:
            self._hairline(container.add_paragraph(), after=gap - _HAIRLINE)
        for p, following in zip(paragraphs, paragraphs[1:] + [None]):
            # Gaps are written as space after the paragraph above.  Artwork is
            # positioned from the top of its paragraph, which Word and
            # LibreOffice define differently when there is space before it.
            self._write_paragraph(container.add_paragraph(), p, left, following.gap if following else 0.0)

    def _write_sidebar(self, container, block: Columns, left: float, right: float) -> None:
        """The sidebar floats at its place beside the first line of the other column."""
        table = self._write_columns(container, Columns([block.columns[block.sidebar]]), left)
        properties = table._tbl.tblPr
        properties.remove(properties.find(qn("w:tblInd")))
        x = block.columns[block.sidebar].x0
        properties.insert(0, _element(
            "w:tblpPr", leftFromText="0", rightFromText="0", topFromText="0", bottomFromText="0",
            vertAnchor="text", horzAnchor="page", tblpX=_twips(x), tblpY="0",
        ))
        properties.insert(1, _element("w:tblOverlap", val="never"))
        for i, column in enumerate(block.columns):
            if i != block.sidebar:
                self._beside = (column.x0, column.x1)
                self._write_blocks(container, column.blocks, left, right)
                self._beside = None

    def _write_columns(self, container, block: Columns, left: float):
        columns = block.columns
        edges = [c.x0 for c in columns] + [columns[-1].x1 + _SLACK]
        for i, column in enumerate(columns[1:], start=1):      # text left of its cell is cut off
            bullets = [p.bullet_x - 1 for f in iter_flows(column.blocks) for p in f.paragraphs if p.bullet]
            edges[i] = max(edges[i - 1] + 20, min([edges[i], *bullets]))
        table = container.add_table(1, len(columns))
        added = table._tbl.getnext()
        if added is not None and added.tag == qn("w:p"):      # python-docx adds one after a nested table
            added.getparent().remove(added)
        properties = table._tbl.tblPr
        for child in list(properties):
            properties.remove(child)
        properties.append(_element("w:tblW", w=_twips(edges[-1] - edges[0]), type="dxa"))
        properties.append(_element("w:tblInd", w=_twips(edges[0] - left), type="dxa"))
        properties.append(_element("w:tblLayout", type="fixed"))
        margins = OxmlElement("w:tblCellMar")
        margins.append(_element("w:left", w="0", type="dxa"))
        margins.append(_element("w:right", w="0", type="dxa"))
        properties.append(margins)
        widths = [b - a for a, b in zip(edges, edges[1:])]
        for grid, width in zip(table._tbl.tblGrid.findall(qn("w:gridCol")), widths):
            grid.set(qn("w:w"), _twips(width))
        for cell, column, width, x0 in zip(table.rows[0].cells, columns, widths, edges):
            cell.width = Pt(width)
            empty = cell.paragraphs[0]
            self._write_blocks(cell, column.blocks, x0, x0 + width)
            if cell._tc[-1].tag == qn("w:p") and len(cell.paragraphs) > 1:
                empty._p.getparent().remove(empty._p)
            else:  # a cell must end with a paragraph
                self._hairline(empty)
                if cell._tc[-1].tag != qn("w:p"):
                    self._hairline(cell.add_paragraph())
        # Keeps following tables from being merged into this one.
        self._hairline(container.add_paragraph())
        self._after_table = True
        return table

    def _hairline(self, paragraph, after: float = 0.0) -> None:
        self._set_spacing(paragraph, _HAIRLINE, after)

    def _set_spacing(self, paragraph, line: float, after: float) -> None:
        paragraph._p.get_or_add_pPr().append(_element(
            "w:spacing", before="0", after=_twips(after),
            line=str(max(20, round(line * 20))), lineRule="exact",
        ))

    # ── Paragraphs ─────────────────────────────────────────────────────────

    def _write_paragraph(self, paragraph, p: Paragraph, left: float, after: float) -> None:
        properties = paragraph._p.get_or_add_pPr()
        if p.tabs:
            tabs = OxmlElement("w:tabs")
            for tab in sorted(p.tabs, key=lambda t: t.x):
                tabs.append(_element("w:tab", val="right" if tab.right else "left", pos=_twips(tab.x - left)))
            properties.append(tabs)
        self._set_spacing(paragraph, p.line_height, after)

        right = paragraph_right = self._container_right(paragraph, left)
        indent: dict[str, str] = {}
        if p.align in ("left", "both"):
            indent["left"] = _twips(p.text_x - left)
            if p.bullet:
                indent["hanging"] = _twips(p.text_x - p.bullet_x)
            if not any(t.right for t in p.tabs):
                indent["right"] = _twips(max(0.0, paragraph_right - p.wrap_x))
        elif p.align == "center":
            # Beside a sidebar the line must stay within its column, or it wraps below the sidebar.
            x0, x1 = self._bounds(paragraph, left, right)
            offset = 2 * (p.center_x - (x0 + x1) / 2)
            indent["left"] = _twips(x0 - left + max(0.0, offset))
            indent["right"] = _twips(right - x1 + max(0.0, -offset))
        else:
            indent["left"] = _twips(self._bounds(paragraph, left, right)[0] - left)
            indent["right"] = _twips(max(0.0, right - p.wrap_x + 2))
        properties.append(_element("w:ind", **indent))
        properties.append(_element("w:jc", val=p.align))

        if p.keep_next and paragraph._p.getparent().tag != qn("w:tc"):
            # In a table, Word would apply this to the whole row.
            properties.insert(0, _element("w:keepNext"))

        for art in p.art:
            self._anchor(paragraph, art, art.x - left, art.y - p.top, "paragraph", _ATTACHED_Z)
        if p.bullet:
            separator = "\t" if p.text_x > p.bullet_x else " "
            self._add_run(paragraph, Run(p.bullet, p.bullet_style or p.style), rise=p.bullet_rise)
            self._add_run(paragraph, Run(separator, p.style))
        for run in p.runs:
            if run.text:
                self._add_run(paragraph, run)

    def _bounds(self, paragraph, left: float, right: float) -> tuple[float, float]:
        """Left and right edge of the column a paragraph of the page is in."""
        if self._beside and paragraph._p.getparent().tag == qn("w:body"):
            return self._beside
        return left, right

    def _container_right(self, paragraph, left: float) -> float:
        """Right edge of the page text area or table cell holding *paragraph*."""
        parent = paragraph._p.getparent()
        if parent.tag == qn("w:tc"):
            return left + int(parent.tcPr.find(qn("w:tcW")).get(qn("w:w"))) / 20
        section = self.docx.sections[0]
        return (section.page_width - section.right_margin) / _EMU

    def _add_run(self, paragraph, run: Run, rise: float = 0.0) -> None:
        element = paragraph.add_run(run.text)
        if round(2 * rise):
            element._r.get_or_add_rPr().append(_element("w:position", val=str(round(2 * rise))))
        style: Style = run.style
        font = element.font
        font.name = style.font
        for script in ("w:cs", "w:eastAsia"):
            element._r.rPr.rFonts.set(qn(script), style.font)
        font.size, font.bold, font.italic = Pt(style.size), style.bold, style.italic
        font.underline = style.underline
        font.color.rgb = RGBColor.from_string(style.color)
        if round(20 * style.tracking):
            element._r.rPr.insert_element_before(
                _element("w:spacing", val=str(round(20 * style.tracking))),
                "w:w", "w:kern", "w:position", "w:sz", "w:szCs", "w:highlight", "w:u", "w:effect",
            )
        if style.link:
            link = OxmlElement("w:hyperlink")
            link.set(qn("r:id"), paragraph.part.relate_to(style.link, _REL_HYPERLINK, is_external=True))
            element._r.addprevious(link)
            link.append(element._r)

    # ── Artwork ────────────────────────────────────────────────────────────

    def _anchor(self, paragraph, art: Art, x: float, y: float, relative: str, z: int) -> None:
        """Place *art* behind the text, relative to the page or to *paragraph*."""
        number = next(self._ids)
        size = f'cx="{max(1, round(max(art.width, 0.25) * _EMU))}" cy="{max(1, round(max(art.height, 0.25) * _EMU))}"'
        transform = f'<a:xfrm><a:off x="0" y="0"/><a:ext {size}/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
        if art.png:
            relation, _ = paragraph.part.get_or_add_image(io.BytesIO(art.png))
            graphic = (
                '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic>'
                f'<pic:nvPicPr><pic:cNvPr id="{number}" name="Picture {number}"/><pic:cNvPicPr/></pic:nvPicPr>'
                f'<pic:blipFill><a:blip r:embed="{relation}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
                f'<pic:spPr>{transform}</pic:spPr></pic:pic></a:graphicData>'
            )
        else:
            graphic = (
                '<a:graphicData uri="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"><wps:wsp>'
                f'<wps:cNvSpPr/><wps:spPr>{transform}<a:solidFill><a:srgbClr val="{art.fill}"/></a:solidFill>'
                '<a:ln><a:noFill/></a:ln></wps:spPr><wps:bodyPr/></wps:wsp></a:graphicData>'
            )
        horizontal = "page" if relative == "page" else "column"
        paragraph._p.append(parse_xml(
            f'<w:r {nsdecls("w", "wp", "a", "pic", "r")} {_WPS}><w:drawing>'
            '<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
            f'relativeHeight="{z + art.order}" behindDoc="1" locked="0" layoutInCell="1" allowOverlap="1">'
            '<wp:simplePos x="0" y="0"/>'
            f'<wp:positionH relativeFrom="{horizontal}"><wp:posOffset>{round(x * _EMU)}</wp:posOffset></wp:positionH>'
            f'<wp:positionV relativeFrom="{relative}"><wp:posOffset>{round(y * _EMU)}</wp:posOffset></wp:positionV>'
            f'<wp:extent {size}/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
            f'<wp:docPr id="{number}" name="Artwork {number}"/><wp:cNvGraphicFramePr/>'
            f'<a:graphic>{graphic}</a:graphic></wp:anchor></w:drawing></w:r>'
        ))
