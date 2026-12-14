"""Line-level injection check: which text must reach the final DOCX and PDF."""
from __future__ import annotations

import glob
import json
from pathlib import Path

import pytest

from tailor.eval.layout_grader.content_injection import check_injected_lines, expected_llm_lines
from tailor.eval.layout_grader.grader import grade_sample
from tailor.eval.layout_grader.report import format_injected_lines

_GEN = Path(__file__).parent / "samples" / "generation"

_LLM = """Jane Doe

Professional Summary
Backend engineer focused on reliable payment platforms.

Experience
Acme Corp, Berlin
Senior Engineer (March 2020 - Present)
Owned the billing platform used by every product team across the whole company.
- Rebuilt the invoice pipeline and cut monthly processing time by half.
- Mentored four engineers through design reviews and pairing sessions.
Tech Stack: Kotlin, Kafka, PostgreSQL

Education
Rewritten University, Doctor of Everything

Technical Skills
Languages: Kotlin, Python
"""

_TEMPLATE = [
    "Jane Doe", "jane.doe@example.com",
    "Summary", "Old summary text about nothing in particular.",
    "Experience", "Senior Engineer | Acme Corp", "March 2020 - Present", "- Did old things.",
    "Education", "Technical University of Munich, Computer Science", "Skills", "Java",
]

_OUTPUT = [
    "Jane Doe", "jane.doe@example.com",
    "Summary", "Backend engineer focused on reliable payment platforms.",
    "Experience", "Senior Engineer | Acme Corp", "March 2020 - Present",
    "Owned the billing platform used by every product team across the whole company.",
    "Rebuilt the invoice pipeline and cut monthly processing time by half.",
    "Mentored four engineers through design reviews and pairing sessions.",
    "Tech Stack: Kotlin, Kafka, PostgreSQL",
    "Education", "Technical University of Munich, Computer Science",
    "Skills", "Languages: Kotlin, Python",
]


def _docx(path: Path, lines: list[str]) -> str:
    from docx import Document

    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    doc.save(str(path))
    return str(path)


def _pdf(path: Path, lines: list[str]) -> str:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    for i, line in enumerate(lines):
        page.insert_text((40, 50 + 16 * i), line, fontsize=9)
    doc.save(str(path))
    return str(path)


def _check(tmp_path, docx_lines, pdf_lines=None):
    return check_injected_lines(
        _LLM,
        _docx(tmp_path / "out.docx", docx_lines),
        _pdf(tmp_path / "out.pdf", docx_lines if pdf_lines is None else pdf_lines),
        _docx(tmp_path / "template.docx", _TEMPLATE),
    )


def test_expected_lines_follow_the_rewrite_rules():
    lines = expected_llm_lines(_LLM)
    assert [(e.section, e.kind) for e in lines] == [
        ("summary", "text"),
        ("experience", "prose"),
        ("experience", "bullet"),
        ("experience", "bullet"),
        ("experience", "labelled"),
        ("skills", "text"),
    ]
    text = " ".join(e.text for e in lines)
    # Titles, companies, dates and locked sections come from the template.
    for template_text in ("Acme Corp", "March 2020", "Rewritten University"):
        assert template_text not in text


def test_letter_spaced_headings_are_recognised():
    spaced = _LLM.replace("Technical Skills", "T E C H N I C A L  S K I L L S")
    assert [e.text for e in expected_llm_lines(spaced)] == [e.text for e in expected_llm_lines(_LLM)]


@pytest.mark.parametrize("number,labelled", [(34, 6), (36, 1)])
def test_complex_experience_keeps_bullets_and_labelled_lines_apart(number, labelled):
    """Real resumes whose roles the parser returns as one flat list."""
    path = glob.glob(str(_GEN / f"{number}-*.json"))[0]
    llm = json.loads(Path(path).read_text(encoding="utf-8"))["llm_response"]["resume"]
    experience = [e for e in expected_llm_lines(llm) if e.section == "experience"]
    assert sum(e.kind == "labelled" for e in experience) == labelled
    assert sum(e.kind == "bullet" for e in experience) >= 25
    assert not any("Present" in e.text for e in experience)


def test_complete_output_passes(tmp_path):
    result = _check(tmp_path, _OUTPUT)
    assert result.passed, result.to_dict()
    assert result.expected == 6
    assert result.template_expected == 2   # education line and email


def test_lost_bullet_is_reported_even_if_its_words_survive_elsewhere(tmp_path):
    bullet = "Mentored four engineers through design reviews and pairing sessions."
    scrambled = "sessions pairing and reviews design through engineers four Mentored"
    result = _check(tmp_path, [scrambled if x == bullet else x for x in _OUTPUT])
    assert [m.text for m in result.missing] == [bullet]


def test_text_cut_off_in_the_pdf_is_missing(tmp_path):
    skills = "Languages: Kotlin, Python"
    result = _check(tmp_path, _OUTPUT, pdf_lines=[x for x in _OUTPUT if x != skills])
    assert [(m.section, m.text) for m in result.missing] == [("skills", skills)]


def test_lost_template_text_is_reported(tmp_path):
    kept = [x for x in _OUTPUT if "Munich" not in x and "@" not in x]
    result = _check(tmp_path, kept + ["Rewritten University, Doctor of Everything"])
    assert result.missing == []
    assert result.template_lost == [
        "Technical University of Munich, Computer Science", "jane.doe@example.com",
    ]


_ROLE_TEMPLATE = [
    "Summary", "Old summary.",
    "Experience",
    "Acme Corp, Berlin", "Senior Engineer", "March 2020 - Present",
    "Joined as the first engineer and grew the team across two European offices.",
    "• Did old things.",
    "Technologies: Java, Oracle, Struts",
    "Education", "Technical University of Munich, Computer Science",
]
_ROLE_LLM = """Professional Summary
Backend engineer.

Experience
Acme Corp, Berlin
{title}
{dates}
- Rebuilt the invoice pipeline and cut monthly processing time by half.

Education
None
"""
_ROLE_OUTPUT = [
    "Summary", "Backend engineer.", "Experience",
    "Acme Corp, Berlin", "Senior Engineer", "March 2020 - Present",
    "Joined as the first engineer and grew the team across two European offices.",
    "• Rebuilt the invoice pipeline and cut monthly processing time by half.",
    "Technologies: Java, Oracle, Struts",
    "Education", "Technical University of Munich, Computer Science",
]


def _check_role(tmp_path, output, title="Senior Engineer", dates="March 2020 - Present"):
    return check_injected_lines(
        _ROLE_LLM.format(title=title, dates=dates),
        _docx(tmp_path / "out.docx", output), _pdf(tmp_path / "out.pdf", output),
        _docx(tmp_path / "template.docx", _ROLE_TEMPLATE),
    )


def test_role_identity_and_dropped_originals_kept(tmp_path):
    result = _check_role(tmp_path, _ROLE_OUTPUT)
    assert result.passed, result.to_dict()
    assert result.identity_expected == 3
    assert result.originals_expected == 2


def test_dated_sub_heading_between_role_bullets_is_not_the_roles_dates(tmp_path):
    template = list(_ROLE_TEMPLATE)
    at = template.index("• Did old things.") + 1
    template[at:at] = ["Platform work (2020)", "• Did more old things for the platform team every single week."]
    result = check_injected_lines(
        _ROLE_LLM.format(title="Senior Engineer", dates="March 2020 - Present"),
        _docx(tmp_path / "out.docx", _ROLE_OUTPUT), _pdf(tmp_path / "out.pdf", _ROLE_OUTPUT),
        _docx(tmp_path / "template.docx", template),
    )
    assert result.identity_lost == [] and result.identity_expected == 3


@pytest.mark.parametrize("line", ["Acme Corp, Berlin", "Senior Engineer", "March 2020 - Present"])
def test_lost_company_title_or_date_is_reported(tmp_path, line):
    result = _check_role(tmp_path, [x for x in _ROLE_OUTPUT if x != line])
    assert result.identity_lost == [line]


@pytest.mark.parametrize("changed", [
    {"title": "Principal Platform Architect"}, {"dates": "March 2016 - Present"},
])
def test_llm_changes_to_title_or_date_must_not_reach_the_output(tmp_path, changed):
    assert _check_role(tmp_path, _ROLE_OUTPUT, **changed).identity_changed == []

    (new,), old = changed.values(), {"title": "Senior Engineer", "dates": "March 2020 - Present"}
    output = [new if x == old[next(iter(changed))] else x for x in _ROLE_OUTPUT]
    assert _check_role(tmp_path, output, **changed).identity_changed == [new]


@pytest.mark.parametrize("start", ["Joined as", "Technologies:"])
def test_original_must_stay_when_the_llm_dropped_it(tmp_path, start):
    result = _check_role(tmp_path, [x for x in _ROLE_OUTPUT if not x.startswith(start)])
    assert [o.startswith(start) for o in result.originals_lost] == [True]


def test_rewritten_tech_line_replaces_the_original(tmp_path):
    llm = _ROLE_LLM.format(title="Senior Engineer", dates="March 2020 - Present").replace(
        "\n\nEducation", "\nTechnologies: Java, Oracle, Kotlin\n\nEducation")
    output = [x.replace("Struts", "Kotlin") for x in _ROLE_OUTPUT]
    result = check_injected_lines(
        llm, _docx(tmp_path / "out.docx", output), _pdf(tmp_path / "out.pdf", output),
        _docx(tmp_path / "template.docx", _ROLE_TEMPLATE),
    )
    assert result.passed, result.to_dict()


_TWO_JOBS_LLM = """Experience
Globex Trading, Hamburg
March 2020 - Present
- Rebuilt the invoice pipeline and cut monthly processing time by half.

Initech Software, Dresden
May 2016 - February 2020
- Migrated the reporting database without any customer facing downtime.
"""
_TWO_JOBS = [
    "Experience",
    "Globex Trading, Hamburg", "March 2020 - Present", "{globex}",
    "Initech Software, Dresden", "May 2016 - February 2020", "{initech}",
]
_GLOBEX = "Rebuilt the invoice pipeline and cut monthly processing time by half."
_INITECH = "Migrated the reporting database without any customer facing downtime."


def _check_jobs(tmp_path, output):
    template = [x.format(globex="Processed invoices by hand for several big clients.",
                         initech="Maintained old reports for the finance department.")
                for x in _TWO_JOBS]
    return check_injected_lines(
        _TWO_JOBS_LLM, _docx(tmp_path / "out.docx", output), _pdf(tmp_path / "out.pdf", output),
        _docx(tmp_path / "template.docx", template),
    )


def test_lines_under_their_own_job_pass(tmp_path):
    result = _check_jobs(tmp_path, [x.format(globex=_GLOBEX, initech=_INITECH) for x in _TWO_JOBS])
    assert result.passed, result.to_dict()
    assert result.placement_checked == 2


def test_line_under_the_wrong_job_is_reported(tmp_path):
    output = [x.format(globex="", initech=_INITECH) for x in _TWO_JOBS] + [_GLOBEX]
    result = _check_jobs(tmp_path, [x for x in output if x])
    assert result.missing == []
    assert result.misplaced == [_GLOBEX]


def test_dates_set_apart_do_not_count_as_misplaced(tmp_path):
    output = [
        "March 2020 - Present", "May 2016 - February 2020", "Experience",
        "Globex Trading, Hamburg", _GLOBEX, "Initech Software, Dresden", _INITECH,
    ]
    assert _check_jobs(tmp_path, output).misplaced == []


def test_replaced_template_text_still_in_the_output_is_reported(tmp_path):
    old = "Maintained old reports for the finance department."
    output = [x.format(globex=_GLOBEX, initech=_INITECH) for x in _TWO_JOBS] + [old]
    result = _check_jobs(tmp_path, output)
    assert result.leftover == [old]


def test_grade_reports_the_check_without_changing_the_composite(tmp_path):
    gen = tmp_path / "gen.json"
    gen.write_text(json.dumps({"llm_response": {"resume": _LLM}}), encoding="utf-8")
    ir = tmp_path / "ir.json"
    ir.write_text(json.dumps({"header_paras": [], "sections": []}), encoding="utf-8")
    broken = [x for x in _OUTPUT if "invoice" not in x]
    template_pdf = _pdf(tmp_path / "template.pdf", _TEMPLATE)
    args = dict(
        sample_id="s", template_docx_path=template_pdf,
        generated_docx_path=_docx(tmp_path / "out.docx", broken),
        template_pdf_path=template_pdf,
        generated_pdf_path=_pdf(tmp_path / "out.pdf", broken),
        ir_path=str(ir), gen_json_path=str(gen), pdf_method="local", origin="pdf",
    )
    without = grade_sample(**args)
    grade = grade_sample(**args, reference_docx_path=_docx(tmp_path / "ref.docx", _TEMPLATE))

    assert without.injected_lines is None
    assert len(grade.injected_lines["missing"]) == 1
    assert "INCOMPLETE  LLM lines missing 1/6 (experience bullet: 1)" in format_injected_lines(
        grade.to_dict()["injected_lines"]
    )
    assert (grade.composite_score, grade.status) == (without.composite_score, without.status)


def test_rerendered_docx_is_not_graded_on_the_old_pdf(tmp_path, monkeypatch):
    import os

    import tailor.docx.pdf
    from tailor.eval.layout_grader.grader import _ensure_pdf

    conversions = []

    def convert(path, method):
        conversions.append(path)
        Path(path).with_suffix(".pdf").write_text(f"pdf {len(conversions)}")

    monkeypatch.setattr(tailor.docx.pdf, "docx_to_pdf", convert)
    docx = tmp_path / "out.docx"
    docx.write_bytes(b"docx")
    pdf = tmp_path / "graded" / "out.pdf"

    assert _ensure_pdf(str(docx), str(pdf), "local")
    assert _ensure_pdf(str(docx), str(pdf), "local")
    assert len(conversions) == 1                       # unchanged: reused

    newer = pdf.stat().st_mtime + 10
    os.utime(docx, (newer, newer))
    assert _ensure_pdf(str(docx), str(pdf), "local")
    assert pdf.read_text() == "pdf 2"


def test_compare_pipelines_joins_hyphens_at_line_breaks():
    import sys
    sys.path.insert(0, str(Path(__file__).parent / "rendering"))
    from compare_pipelines import _normalize

    assert _normalize("high-\nperformance teams") == _normalize("high-performance teams")
