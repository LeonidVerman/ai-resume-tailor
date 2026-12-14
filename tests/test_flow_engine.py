"""Flow engine: reading PDF geometry, placing content, and writing a flowing DOCX."""
from __future__ import annotations

import glob
import io
import json
from pathlib import Path

import fitz
import pytest
from docx import Document
from docx.oxml.ns import qn

from tailor.content_translator import translate_resume_text
from tailor.rendering import get_engine
from tailor.rendering.engines.flow.docx_writer import write_docx
from tailor.rendering.engines.flow.fonts import font_family
from tailor.rendering.engines.flow.model import Columns, iter_flows
from tailor.rendering.engines.flow.pdf_reader import BASELINE, read_pdf

_SAMPLES = Path(__file__).parent / "samples"


@pytest.fixture(autouse=True)
def _no_layout(monkeypatch):
    """Rendering does not lay the DOCX out with LibreOffice here; the sidebar tests do it themselves."""
    from tailor.rendering.engines.flow.engine import FlowEngine

    monkeypatch.setattr(FlowEngine, "_lay_out", lambda self, docx: None)


def _sample(number: int) -> bytes:
    return Path(glob.glob(str(_SAMPLES / "resume" / "pfd" / f"{number}-*.pdf"))[0]).read_bytes()


def _llm_text(number: int) -> str:
    path = glob.glob(str(_SAMPLES / "generation" / f"{number}-*.json"))[0]
    return json.loads(Path(path).read_text(encoding="utf-8"))["llm_response"]["resume"]


def _pdf(pages: list[list[tuple]], draw=None) -> bytes:
    """Pages of (x, baseline, text[, size[, font]]) lines."""
    doc = fitz.open()
    for lines in pages:
        page = doc.new_page(width=600, height=800)
        if draw:
            draw(page)
        for x, y, text, *rest in lines:
            size = rest[0] if rest else 10
            page.insert_text((x, y), text, fontsize=size, fontname=rest[1] if len(rest) > 1 else "helv")
    return doc.tobytes()


def _paragraphs(document) -> list:
    return [p for flow in document.flows() for p in flow.paragraphs]


def _texts(document) -> list[str]:
    return [p.text for p in _paragraphs(document)]


def _render(pdf: bytes, text: str) -> Document:
    engine = get_engine("flow")
    result = engine.render(engine.parse(pdf, "pdf"), translate_resume_text(text))
    assert result.engine == "flow"
    return Document(io.BytesIO(result.docx))


def _docx_lines(document) -> list[str]:
    result = []
    for p in document.element.body.iter(qn("w:p")):
        text = "".join((t.text or "") if t.tag == qn("w:t") else " " for t in p.iter(qn("w:t"), qn("w:tab"))
                       if t.getparent().tag == qn("w:r")).strip()
        if text:
            result.append(text)
    return result


# ── Reading ────────────────────────────────────────────────────────────────

def test_lines_are_joined_to_paragraphs_with_exact_geometry():
    pdf = _pdf([[
        (50, 100, "This sentence runs over the whole width of the text column and then continues on", 10),
        (50, 114, "the next line until it ends here.", 10),
        (50, 150, "Another paragraph.", 10),
    ]])
    first, second = _paragraphs(read_pdf(pdf))
    assert first.text.endswith("continues on the next line until it ends here.")
    assert first.line_height == pytest.approx(14, abs=0.1)
    assert first.top + BASELINE * first.line_height == pytest.approx(100, abs=0.1)
    # The gap puts the second paragraph back on its own baseline.
    assert first.bottom + second.gap + BASELINE * second.line_height == pytest.approx(150, abs=0.1)


def test_short_items_and_contacts_stay_separate():
    pdf = _pdf([[
        (50, 100, "Operating Systems"), (50, 112, "Cross-platform software"),
        (50, 124, "909.555.0100"), (50, 136, "jane@example.com"),
    ]])
    assert len(_paragraphs(read_pdf(pdf))) == 4


def test_bullets_are_recognised_as_text_and_as_drawings():
    def draw(page):
        page.draw_circle((53, 127), 1.5, color=(0, 0, 0), fill=(0, 0, 0))

    pdf = _pdf([[(50, 100, "•  First thing done"), (62, 130, "Second thing done")]], draw)
    first, second = _paragraphs(read_pdf(pdf))
    assert (first.bullet, first.text) == ("•", "First thing done") or first.bullet
    assert (second.bullet, second.text) == ("•", "Second thing done")
    assert second.bullet_x < second.text_x


def test_columns_are_separated_but_dates_at_the_end_of_lines_are_not():
    left = [(50, 100 + 14 * i, f"Left column line {i}") for i in range(8)]
    right = [(320, 107 + 14 * i, f"Right column line number {i} with text") for i in range(8)]
    document = read_pdf(_pdf([left + right]))
    assert any(isinstance(b, Columns) for b in document.groups[0].blocks)

    jobs = []
    for i in range(3):
        jobs += [(50, 100 + 60 * i, f"Company number {i}"), (480, 100 + 60 * i, f"201{i} - 202{i}"),
                 (50, 114 + 60 * i, "Did several things that were useful to the company at the time.")]
    document = read_pdf(_pdf([jobs]))
    assert not any(isinstance(b, Columns) for b in document.groups[0].blocks)
    assert "Company number 0 2010 - 2020" in _texts(document)


def test_header_repeated_on_page_two_stays_on_page_one():
    """The legacy parser loses name and contacts here (#197)."""
    header = [(50, 50, "Jane Doe", 18), (350, 50, "jane@example.com")]
    body = [(50, 120 + 20 * i, f"Sentence number {i} on this page of the resume.") for i in range(20)]
    more = [(50, 120 + 20 * i, f"Different text {i} that only the second page has.") for i in range(20)]
    texts = _texts(read_pdf(_pdf([
        header + body + [(280, 780, "Page 1 of 2", 8)], header + more + [(280, 780, "Page 2 of 2", 8)],
    ])))
    joined = " ".join(texts)
    assert joined.count("Jane Doe") == 1
    assert joined.count("jane@example.com") == 1
    assert "Page 1" not in joined


def test_sample_37_keeps_name_and_contacts():
    lines = " ".join(_docx_lines(_render(_sample(37), _llm_text(37))))
    assert "Oli Treadwell" in lines
    assert "olitreadwell@gmail.com" in lines


def test_underline_and_rule_are_told_apart():
    def draw(page):
        page.draw_line((50, 101.5), (50 + fitz.get_text_length("linked", "helv", 10), 101.5), color=(0, 0, 0), width=0.7)
        page.draw_line((50, 140), (550, 140), color=(0, 0, 0), width=1)

    first, second = _paragraphs(read_pdf(_pdf([[(50, 100, "linked"), (50, 130, "Heading")]], draw)))
    assert first.runs[0].style.underline and not first.art
    assert second.art and not second.runs[0].style.underline


def test_scan_is_rejected():
    doc = fitz.open()
    doc.new_page()
    with pytest.raises(RuntimeError, match="no text"):
        read_pdf(doc.tobytes())


@pytest.mark.parametrize("name,flags,ratio,expected", [
    ("ABCDEF+Calibri-Bold", 0, None, "Calibri"),
    ("ABCDEF+Calibri-Light", 0, None, "Calibri Light"),     # a family of its own in Word
    ("CalibriLight", 0, None, "Calibri Light"),
    ("SegoeUI-Semibold", 0, None, "Segoe UI Semibold"),
    ("Lato-Light", 0, 0.9, "Calibri"),
    ("TimesNewRomanPSMT", 4, None, "Times New Roman"),
    ("OpenSans-Regular", 4, 1.0, "Arial"),             # the serif flag is wrong
    ("Lato-Regular", 0, 0.9, "Calibri"),
    ("Merriweather-Regular", 0, 1.1, "Cambria"),
    ("ABCDEF+LMMono10-Regular", 8, 1.0, "Courier New"),
])
def test_fonts_map_to_available_families(name, flags, ratio, expected):
    assert font_family(name, flags, ratio) == expected


# ── Placement ──────────────────────────────────────────────────────────────

_RESUME = [
    (50, 50, "Jane Doe", 20),
    (50, 70, "jane@example.com"),
    (50, 110, "Summary", 14, "hebo"),
    (50, 130, "Old summary that says very little about the candidate."),
    (50, 170, "Experience", 14, "hebo"),
    (50, 190, "Senior Engineer, Globex", 10, "hebo"), (470, 190, "2020 - 2024"),
    (50, 206, "Joined as the first engineer and then built up the whole team."),
    (50, 222, "·  Old bullet about invoices"),
    (50, 238, "·  Old bullet about meetings"),
    (50, 254, "Technologies: Java, Oracle"),
    (50, 280, "Engineer, Initech", 10, "hebo"), (470, 280, "2016 - 2020"),
    (50, 296, "·  Old bullet about reports"),
    (50, 340, "Education", 14, "hebo"),
    (50, 360, "Technical University of Munich"),
]
_TEXT = """Jane Doe

Professional Summary
Backend engineer for payment platforms.

Experience
Engineer, Initech
2016 - 2020
- Migrated the reporting database without downtime.

Principal Architect, Globex
2020 - 2024
- Rebuilt the invoice pipeline.
- Mentored four engineers.
- Cut hosting costs by a third.

Education
Invented University

Technical Skills
Languages: Kotlin, Python
"""


def test_content_replaces_the_right_text_and_nothing_else():
    lines = _docx_lines(_render(_pdf([_RESUME]), _TEXT))
    text = "\n".join(lines)
    assert "Old" not in text
    for kept in ("Jane Doe", "jane@example.com", "Technical University of Munich", "Summary", "Experience"):
        assert kept in text
    assert "Invented University" not in text
    # Titles and dates are the document's own, although the content changed one.
    assert "Senior Engineer, Globex 2020 - 2024" in lines
    assert "Principal Architect" not in text


_WITH_SKILLS = _RESUME + [
    (50, 400, "Skills & Competencies", 14, "hebo"),
    (50, 420, "Old skill about spreadsheets"),
    (50, 436, "Old skill about typing"),
]


@pytest.mark.parametrize("copy", [
    # The copy of the document's section inside the content's own skills ...
    "Skills & Competencies\nOld skill about spreadsheets\nOld skill about typing\n",
    # ... or as a section of its own.
    "\nSkills & Competencies\nOld skill about spreadsheets\nOld skill about typing\n",
])
def test_old_skills_the_content_copies_are_not_kept(copy):
    lines = _docx_lines(_render(_pdf([_WITH_SKILLS]), _TEXT + copy))
    assert lines.count("Skills & Competencies") == 1
    assert lines[lines.index("Skills & Competencies") + 1] == "Languages: Kotlin, Python"
    assert not any("Old skill" in line for line in lines)


def test_qualifications_are_the_skills_when_nothing_else_is():
    resume = _RESUME + [(50, 400, "My Qualifications", 14, "hebo"), (50, 420, "Licensed old engineer")]
    lines = _docx_lines(_render(_pdf([resume]), _TEXT))
    assert lines[lines.index("My Qualifications") + 1] == "Languages: Kotlin, Python"
    assert "Licensed old engineer" not in lines and "Skills" not in lines


def test_jobs_are_matched_although_the_content_reorders_them():
    lines = _docx_lines(_render(_pdf([_RESUME]), _TEXT))
    position = {key: next(i for i, l in enumerate(lines) if key in l) for key in (
        "Globex", "invoice pipeline", "hosting costs", "Initech", "reporting database", "Education",
    )}
    assert list(position) == sorted(position, key=position.get)


def test_intro_and_tech_line_stay_when_the_content_has_none():
    lines = _docx_lines(_render(_pdf([_RESUME]), _TEXT))
    intro = next(i for i, l in enumerate(lines) if l.startswith("Joined as the first engineer"))
    tech = lines.index("Technologies: Java, Oracle")
    assert intro < next(i for i, l in enumerate(lines) if "invoice pipeline" in l) < tech

    replaced = _TEXT.replace("- Cut hosting costs by a third.", "Technologies: Kotlin, Kafka")
    lines = _docx_lines(_render(_pdf([_RESUME]), replaced))
    assert "Technologies: Kotlin, Kafka" in lines
    assert "Technologies: Java, Oracle" not in lines


def test_missing_skills_section_is_added_like_the_other_sections():
    document = _render(_pdf([_RESUME]), _TEXT)
    lines = _docx_lines(document)
    assert lines[lines.index("Skills") + 1] == "Languages: Kotlin, Python"
    heading = next(p for p in document.paragraphs if p.text == "Skills")
    assert heading.runs[0].font.size.pt == 14 and heading.runs[0].font.bold


def test_new_bullets_copy_the_format_of_the_old_ones():
    document = _render(_pdf([_RESUME]), _TEXT)
    bullets = [p for p in document.paragraphs if p.text and p.text[0] in "•▪◦"]
    assert len(bullets) == 4
    assert len({(p.paragraph_format.left_indent, p.runs[-1].font.size) for p in bullets}) == 1


@pytest.mark.parametrize("number", [2, 13, 16, 34, 36, 38])
def test_every_tailored_line_reaches_the_document(number):
    from tailor.eval.layout_grader.content_injection import expected_llm_lines, _line_coverage, _squash

    output = _squash(" ".join(_docx_lines(_render(_sample(number), _llm_text(number)))))
    missing = [e.text for e in expected_llm_lines(_llm_text(number)) if _line_coverage(e.text, output) < 0.8]
    assert missing == []


# ── Fitting and writing ────────────────────────────────────────────────────

def test_longer_text_is_not_shrunk_to_keep_the_page_count():
    long_text = _TEXT.replace(
        "Backend engineer for payment platforms.",
        " ".join(["Backend engineer for payment platforms, with a long record of shipping reliable services."] * 40),
    )
    short, long = (_render(_pdf([_RESUME]), text) for text in (_TEXT, long_text))
    sizes = [{r.font.size for p in d.paragraphs for r in p.runs if r.text.strip()} for d in (short, long)]
    assert sizes[0] == sizes[1]
    spacing = [
        sorted(p.paragraph_format.space_after for p in d.paragraphs if p.text.startswith("Technical University"))
        for d in (short, long)
    ]
    assert spacing[0] == spacing[1]


def test_output_is_flowing_text_not_positioned_lines():
    """The point of this engine: the DOCX can be edited."""
    document = Document(io.BytesIO(write_docx(read_pdf(_sample(40)))))
    body = document.element.body
    assert not list(body.iter(qn("w:framePr")))
    summary = next(p for p in document.paragraphs if p.text.startswith("An analytical"))
    assert len(summary.text) > 250                   # one paragraph, not one per line


def test_only_pdf_sources_are_supported():
    with pytest.raises(ValueError, match="PDF"):
        get_engine("flow").parse(b"", "docx")
    assert get_engine("flow").source_kinds == ("pdf",)


# ── Artwork that belongs to the text ───────────────────────────────────────

def _dot_image(page, x: float, y: float) -> None:
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 8, 8), False)
    pix.set_rect(pix.irect, (200, 0, 0))
    page.insert_image(fitz.Rect(x, y, x + 4, y + 4), pixmap=pix)


def test_bullets_drawn_as_small_images_become_text():
    def draw(page):
        for y in (193, 213):
            _dot_image(page, 60, y)

    document = read_pdf(_pdf([[(50, 100, "EXPERIENCE", 14), (75, 200, "First item"), (75, 220, "Second item")]], draw))
    items = [p for p in _paragraphs(document) if p.text.endswith("item")]
    assert [(p.bullet, p.bullet_style.color, p.art) for p in items] == [("▪", "C80000", [])] * 2


def test_bullets_keep_the_size_shape_and_height_of_the_original():
    def draw(page):
        for y in (196.5, 216.5):          # 4pt dots centred 3.5pt above the baseline
            page.draw_circle((62, y), 2, color=None, fill=(0, 0, 0))

    document = read_pdf(_pdf([[(50, 100, "EXPERIENCE", 14), (75, 200, "First item"), (75, 220, "Second item")]], draw))
    item = next(p for p in _paragraphs(document) if p.text == "First item")
    assert item.bullet == "•" and item.bullet_style.font == "Arial"
    assert item.bullet_style.size * 0.24 == pytest.approx(4, abs=0.3)
    assert item.bullet_rise + 0.347 * item.bullet_style.size == pytest.approx(3.5, abs=0.3)


def test_bullets_drawn_in_one_path_become_text():
    def draw(page):
        shape = page.new_shape()
        for y in (195, 215):
            shape.draw_circle((62, y), 2)
        shape.finish(fill=(0, 0, 0), color=None)
        shape.commit()

    document = read_pdf(_pdf([[(50, 100, "EXPERIENCE", 14), (75, 200, "First item"), (75, 220, "Second item")]], draw))
    assert [p.bullet for p in _paragraphs(document) if p.text.endswith("item")] == ["•", "•"]


def test_bullet_beside_the_middle_of_a_paragraph_belongs_to_all_of_it():
    document = read_pdf(_sample(27))
    job = next(p for p in _paragraphs(document) if p.text.startswith("Worked with a team"))
    assert job.bullet == "•" and job.text.endswith("composite")


def test_symbols_before_contacts_are_icons_not_bullets():
    contacts = [p for p in _paragraphs(read_pdf(_sample(35))) if p.text in ("ifropc", "zegleb")]
    assert len(contacts) == 2
    assert not any(p.bullet for p in contacts)


def test_line_on_white_paper_is_not_a_footer():
    document = read_pdf(_sample(36))
    assert not any(group.fixed for group in document.groups)
    texts = _texts(document)
    company = next(i for i, t in enumerate(texts) if t.startswith("GlobalLogic"))
    assert texts[company + 2].startswith("Developed Java applications")


def test_blanks_inside_addresses_are_removed():
    assert any("www.theladders.com/expert/my-profile" in t for t in _texts(read_pdf(_sample(5))))


# ── Rewrite rules on real samples ──────────────────────────────────────────

def _rendered_texts(number: int) -> list[str]:
    document = _render(_sample(number), _llm_text(number))
    return [
        "".join(t.text or "" for t in p.iter(qn("w:t"))).strip() for p in document.element.body.iter(qn("w:p"))
    ]


def test_title_line_stays_when_the_content_merges_it_with_the_intro():
    texts = _rendered_texts(5)
    at = texts.index("Software Development Leader")
    assert "Custom Software Solutions Design and Development" in texts[at + 1]


def test_projects_the_content_lists_as_jobs_are_not_repeated():
    texts = _rendered_texts(40)
    assert sum(t.startswith("PicoShell") for t in texts) == 1
    assert not any("PROJECTS |" in t for t in texts)


def test_skill_level_bars_go_with_the_old_skills():
    assert "Ruby On Rails" not in _rendered_texts(39)


def test_nested_columns_have_no_extra_paragraphs():
    """python-docx adds a paragraph of default height after a nested table."""
    document = Document(io.BytesIO(write_docx(read_pdf(_sample(39)))))
    for cell in document.element.body.iter(qn("w:tc")):
        for p in cell.findall(qn("w:p")):
            assert p.find(f"{qn('w:pPr')}/{qn('w:spacing')}") is not None


def test_letter_spacing_is_kept():
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 100), "SPACED HEADING", fontsize=14)
    page.insert_text((50, 130), "Plain text that follows the heading.", fontsize=10)
    xref = page.get_contents()[0]
    stream = doc.xref_stream(xref).replace(b"BT", b"BT 2 Tc", 1)
    doc.update_stream(xref, stream)
    heading, text = _paragraphs(read_pdf(doc.tobytes()))[:2]
    assert heading.style.tracking == pytest.approx(2, abs=0.1)
    assert text.style.tracking == 0


# ── Sidebars ───────────────────────────────────────────────────────────────

_TWO_COLUMNS = [
    (50, 50, "Jane Doe", 20),
    (50, 100, "Experience", 14, "hebo"),
    (50, 120, "Senior Engineer, Globex", 10, "hebo"),
    (50, 136, "2020 - 2024"),
    (50, 152, "·  Old bullet about invoices"),
    (50, 168, "·  Old bullet about meetings"),
    (50, 192, "Engineer, Initech", 10, "hebo"),
    (50, 208, "2016 - 2020"),
    (50, 224, "·  Old bullet about reports"),
    (50, 240, "·  Old bullet about audits"),
    (350, 107, "Skills", 14, "hebo"),
    *[(350, 127 + 16 * i, f"Old skill number {i} of the list") for i in range(7)],
]


def _engine(pages: list[int], monkeypatch, fits: bool = True):
    """A flow engine whose layouts have *pages* pages, one count per layout."""
    from tailor.rendering.engines.flow import engine as module

    def lay_out(self, docx):
        doc = fitz.open()
        for _ in range(pages.pop(0)):
            doc.new_page()
        return doc.tobytes()

    monkeypatch.setattr(module.FlowEngine, "_lay_out", lay_out)
    monkeypatch.setattr(module, "_on_one_page", lambda pdf, column: fits)
    return module.FlowEngine()


def _floating(docx: bytes) -> list:
    return Document(io.BytesIO(docx)).element.body.findall(f".//{qn('w:tblpPr')}")


def test_two_columns_stay_a_table_while_the_text_fits(monkeypatch):
    engine = _engine([1], monkeypatch)
    result = engine.render(engine.parse(_pdf([_TWO_COLUMNS]), "pdf"), translate_resume_text(_TEXT))
    assert not _floating(result.docx) and result.pdf is not None


def test_sidebar_floats_when_the_text_needs_another_page(monkeypatch):
    engine = _engine([2, 2], monkeypatch)
    result = engine.render(engine.parse(_pdf([_TWO_COLUMNS]), "pdf"), translate_resume_text(_TEXT))
    [position] = _floating(result.docx)
    assert position.get(qn("w:horzAnchor")) == "page" and position.get(qn("w:vertAnchor")) == "text"
    body = Document(io.BytesIO(result.docx)).element.body
    # The jobs are ordinary paragraphs of the page, so their headings can stay with their text.
    jobs = [p for p in body.findall(qn("w:p")) if "Rebuilt the invoice pipeline" in "".join(t.text or "" for t in p.iter(qn("w:t")))]
    assert jobs
    tables = body.findall(qn("w:tbl"))
    skills = "".join(t.text or "" for t in tables[0].iter(qn("w:t")))
    assert "Languages: Kotlin, Python" in skills and "Rebuilt" not in skills


def test_sidebar_longer_than_a_page_stays_a_table(monkeypatch):
    engine = _engine([2], monkeypatch, fits=False)
    result = engine.render(engine.parse(_pdf([_TWO_COLUMNS]), "pdf"), translate_resume_text(_TEXT))
    assert not _floating(result.docx)


def test_without_libreoffice_columns_stay_a_table():
    engine = get_engine("flow")
    result = engine.render(engine.parse(_pdf([_TWO_COLUMNS]), "pdf"), translate_resume_text(_TEXT))
    assert not _floating(result.docx) and result.pdf is None


def test_a_column_is_on_one_page_when_its_first_and_last_words_are():
    from tailor.rendering.engines.flow.engine import _on_one_page
    from tailor.rendering.engines.flow.model import Column, Flow, Paragraph, Run, Style

    style = Style("Arial", 10, False, False, "000000")
    column = Column(300, 500, [Flow([
        Paragraph([Run(text, style)], 300, 500, 0, 0, 12) for text in ("Skills here", "Kotlin and Python", "the last words")
    ], 300, 500)])
    doc = fitz.open()
    one = doc.new_page()
    one.insert_text((50, 100), "Experience at Globex")
    one.insert_text((320, 100), "Skills here Kotlin and Python")
    one.insert_text((320, 120), "the last words")
    assert _on_one_page(doc.tobytes(), column)
    doc = fitz.open()
    doc.new_page().insert_text((320, 100), "Skills here Kotlin and Python")
    doc.new_page().insert_text((320, 100), "the last words")
    assert not _on_one_page(doc.tobytes(), column)


# ── Skill grids ────────────────────────────────────────────────────────────

_GRID = _RESUME + [
    (50, 400, "Skills", 14, "hebo"),
    (50, 420, "Old skill one"), (250, 420, "Old skill two"), (450, 420, "Old skill three"),
    (50, 434, "Old skill four"), (250, 434, "Old skill five"), (450, 434, "Old skill six"),
]


def test_skills_in_a_grid_stay_in_a_grid():
    text = _TEXT.replace("Languages: Kotlin, Python", "Languages: Kotlin, Python\nCloud: AWS, GCP\nData: Postgres, Kafka\nTools: Git")
    document = _render(_pdf([_GRID]), text)
    body = document.element.body
    [grid] = [t for t in body.iter(qn("w:tbl")) if "Kotlin" in "".join(x.text or "" for x in t.iter(qn("w:t")))]
    cells = ["".join(x.text or "" for x in c.iter(qn("w:t"))) for c in grid.iter(qn("w:tc"))]
    assert len(cells) == 3          # the grid's three columns, filled top to bottom
    assert "Languages" in cells[0] and "Cloud" in cells[0] and "Data" in cells[1] and "Tools" in cells[2]
    assert "Old skill" not in "".join(x.text or "" for x in body.iter(qn("w:t")))


def test_a_long_run_of_blanks_separates_two_cells():
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    page.insert_text((50, 100), "Skills", fontsize=14, fontname="hebo")
    for i, (a, b) in enumerate([("Java and C++", "Testing"), ("SQL databases", "Algorithms")]):
        page.insert_text((60, 120 + 14 * i), a + " " * 12 + b, fontsize=10)
    rows = [p for p in _paragraphs(read_pdf(doc.tobytes())) if "SQL" in p.text or "Java" in p.text]
    assert ["".join(r.text for r in p.runs) for p in rows] == ["Java and C++\tTesting", "SQL databases\tAlgorithms"]


def test_an_added_section_ends_with_a_rule_like_the_others():
    def draw(page):
        for y in (155, 265):
            page.draw_line((50, y), (500, y), width=0.5)

    resume = [
        (50, 50, "Jane Doe", 20),
        (50, 100, "Education", 14, "hebo"), (50, 120, "Technical University of Munich"),
        (50, 140, "Master of Science in Computer Science, 2016"),
        (50, 190, "Experience", 14, "hebo"),
        (50, 210, "Engineer, Initech", 10, "hebo"), (470, 210, "2016 - 2020"),
        (50, 226, "·  Old bullet about reports"), (50, 242, "·  Old bullet about audits"),
        (50, 300, "References", 14, "hebo"), (50, 320, "Available upon request"),
    ]
    from tailor.rendering.engines.flow.placement import place_content

    document = read_pdf(_pdf([resume], draw))
    place_content(document, translate_resume_text(_TEXT))
    order = []
    for p in _paragraphs(document):
        if p.text in ("Education", "Summary", "Experience", "Skills", "References"):
            order.append(p.text)
        if any(a.height < 3 and a.width > 300 for a in p.art):
            order.append("RULE")
    assert order == ["Education", "RULE", "Summary", "RULE", "Experience", "RULE", "Skills", "RULE", "References"]


def test_a_sub_heading_inside_a_job_goes_with_the_old_text():
    resume = [line for line in _RESUME if line[1] < 190 or line[1] > 270] + [
        (50, 190, "Senior Engineer, Globex", 10, "hebo"), (470, 190, "2020 - 2024"),
        (50, 204, "Acquired by Initech in 2023"),
        (50, 220, "Joined as the first engineer and then built up the whole team."),
        (50, 236, "Payments project", 10, "hebo"),
        (50, 252, "·  Old bullet about invoices"),
        (50, 266, "·  Old bullet about meetings"),
    ]
    lines = _docx_lines(_render(_pdf([resume]), _TEXT))
    assert "Payments project" not in lines
    assert "Acquired by Initech in 2023" in lines
    assert lines.index("Acquired by Initech in 2023") < next(i for i, l in enumerate(lines) if "Rebuilt the invoice" in l)


def test_a_page_that_continues_the_main_column_joins_it():
    page_two = [(50, 60 + 16 * i, f"Continued experience line number {i} of the main column") for i in range(4)]
    document = read_pdf(_pdf([_TWO_COLUMNS, page_two]))
    assert len(document.groups) == 1                  # no page break of its own
    [columns] = [b for b in document.groups[0].blocks if isinstance(b, Columns)]
    main = [p.text for f in iter_flows(columns.columns[0].blocks) for p in f.paragraphs]
    assert main[-1].endswith("Continued experience line number 3 of the main column")


def test_a_heading_at_the_top_of_the_next_page_keeps_the_space_of_headings():
    page_one = [(50, 60, "Experience", 14, "hebo")] + [
        (50, 80 + 14 * i, f"Sentence {i} of the first page, long enough to be ordinary text.") for i in range(10)
    ] + [(50, 260, "Projects", 14, "hebo"), (50, 280, "A project that the candidate built on weekends.")]
    page_two = [(50, 60, "Awards", 14, "hebo"), (50, 80, "An award the candidate received for the project.")]
    paragraphs = _paragraphs(read_pdf(_pdf([page_one, page_two])))
    gaps = {p.text: p.gap for p in paragraphs}
    assert gaps["Awards"] == pytest.approx(gaps["Projects"], abs=0.5)
