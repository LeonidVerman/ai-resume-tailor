"""Content injection check — verifies that LLM output was applied to the template.

Two independent metrics:

  sim_llm      Jaccard(rendered LLM-target sections, LLM output text)
               Measures whether the LLM-rewritten content (Professional
               Summary, Experience, Skills) is faithfully present in the
               rendered output.  HIGH is good (≥ 0.60 → PASS).

  sim_template Jaccard(rendered non-target sections, template text)
               Measures whether sections the LLM does NOT rewrite
               (Education, Languages, References, header contact) were
               preserved verbatim from the template.  HIGH is good
               (1.0 = perfect carry-over).  LOW means those sections were
               unexpectedly modified.

Section classification:
  LLM-targeted:      headings containing "summary", "profile", "objective",
                     "experience", "employment", "skill", "competenc",
                     "technolog", "expertise" (case-insensitive substring).
  Template-preserved: header_paras + all other sections.

Scoring (contribution to composite):
  PERFECT (100): sim_llm = 1.0 (all LLM vocabulary reflected)
  NOTE (100):    sim_llm 0.80–1.0 (minor gap, no penalty)
  WARNING (85):  sim_llm 0.50–0.80 (partial injection, -15)
  FAIL (70):     sim_llm 0.25–0.50 (significant gap, -30)
  HARD FAIL:     sim_llm < 0.25 or lorem ipsum detected

Line-level check (``check_injected_lines``)
-------------------------------------------
The vocabulary metrics above read the output through the compiler's IR and can
miss lost lines that share words with surviving ones.  ``check_injected_lines``
applies the same section rules line by line to the final DOCX and PDF, so it
works for both origins and for any rendering engine.  It is reported next to
the composite score and does not change it.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable

# Common short words that appear in any resume regardless of content
_STOPWORDS: frozenset[str] = frozenset({
    "have", "from", "with", "that", "this", "will", "been", "were",
    "they", "them", "their", "your", "when", "what", "where", "which",
    "also", "more", "both", "into", "over", "each", "than", "then",
    "such", "well", "able", "work", "lead", "team", "role", "year",
    "company", "position", "resume", "section", "summary",
})

# Keywords that identify LLM-targeted sections (case-insensitive substring match)
_LLM_SECTION_KEYWORDS: tuple[str, ...] = (
    "summary", "profile", "objective", "about",
    "experience", "employment", "history",
    "skill", "competenc", "technolog", "expertise",
)

# Maps heading keywords to canonical per-section comparison keys.
# Order matters: earlier entries win on multi-keyword headings (e.g. "EMPLOYMENT SUMMARY"
# → "employment" must beat "summary" so it maps to experience, not summary).
_LLM_SECTION_TYPE_MAP: tuple[tuple[str, str], ...] = (
    ("experience", "experience"), ("employment", "experience"), ("history", "experience"),
    ("summary", "summary"), ("profile", "summary"), ("objective", "summary"), ("about", "summary"),
    ("skill", "skills"), ("competenc", "skills"), ("technolog", "skills"), ("expertise", "skills"),
)

# Non-target section keywords that stop content collection (LLM section boundaries).
# Stop keywords take priority over _LLM_SECTION_TYPE_MAP — checked first in _parse_llm_sections.
_STOP_SECTION_KEYWORDS: frozenset[str] = frozenset((
    "education", "certif", "reference", "award", "language", "volunteer",
    "project", "publication", "additional", "interest", "achievement", "honor",
    "affiliation", "contact",
))

# Per-section recall thresholds below which a HARD FAIL is raised.
# Experience: 45% vocabulary gap tolerated — compaction may remove 2-3 bullets/role.
# Skills: 65% vocabulary gap tolerated — table_sidebar templates keep only 3 of 7+ cells.
# Summary: perfect recall required (short section, any gap is significant).
_SECTION_HARD_FAIL_THRESHOLD: dict[str, float] = {
    "summary": 1.0,
    "experience": 0.55,
    "skills": 0.35,
}

# Jaccard similarity between a rendered section and the original template section
# above which the section is considered unchanged (LLM content not injected).
# 0.95 allows for minor rendering normalisation differences while reliably catching
# cases where the template text was preserved verbatim despite similar LLM vocabulary.
_TEMPLATE_UNCHANGED_THRESHOLD = 0.95

# When the summary section is not detected as a dedicated IR section (e.g. the
# template uses a job-title heading like "SENIOR SOFTWARE DEVELOPER" which parses
# as semantic_type='other'), we fall back to checking LLM summary vocabulary
# against the full rendered document.  Summary is injected verbatim, so nearly
# all of its vocabulary must appear somewhere in the output; 0.95 is tight
# enough to catch a missed injection while tolerating minor rendering differences.
_SUMMARY_FALLBACK_RECALL_THRESHOLD = 0.95

# When rendered section looks like the template (sim_to_orig >= threshold above),
# also require that the rendered section fails to reflect the LLM's own vocabulary
# before raising a HARD FAIL.  This avoids false positives for the case where the
# LLM produced content identical to the template (e.g. same company, same bullets).
# recall_llm >= this value means the LLM content IS reflected → injection succeeded.
_TEMPLATE_UNCHANGED_MAX_LLM_RECALL = 0.80


@dataclass
class ContentInjectionResult:
    score: float                          # 0–100
    hard_fail: bool
    sim_llm: float       # Jaccard(rendered LLM-target sections, LLM output)
    sim_template: float  # Jaccard(rendered non-target sections, template) — 1.0 = good
    evidence: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _tokenize(text: str) -> set[str]:
    """Extract meaningful tokens: length >= 4, not a stopword.

    Pre-splits concatenated digit+letter strings (e.g. "2023Ginyard" →
    "2023 Ginyard") so company names embedded in year-prefixed headers
    produce the same tokens in both the IR and the LLM output.
    """
    # Insert a space between a run of digits and the following letter so
    # "2023Ginyard" tokenizes to "ginyard" the same way "Ginyard" does.
    text = re.sub(r"(?<=\d)(?=[A-Za-z])", " ", text)
    words = re.findall(r"\b[a-z]{4,}\b", text.lower())
    return {w for w in words if w not in _STOPWORDS}


def _jaccard(a: set, b: set) -> float:
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _recall(rendered: set, reference: set) -> float:
    """Fraction of *reference* tokens that appear in *rendered*.

    Used for sim_llm: measures LLM-token coverage in the rendered output.
    Returns 1.0 when all reference tokens are present (regardless of extra
    tokens in rendered), 0.0 when none are present.
    """
    if not reference:
        return 0.0
    return len(rendered & reference) / len(reference)


def _is_llm_section(heading: str) -> bool:
    """Return True if this section is typically rewritten by the LLM."""
    h = heading.lower().strip()
    return any(kw in h for kw in _LLM_SECTION_KEYWORDS)


def _parse_llm_target_text(llm_text: str) -> str:
    """Extract only the target-section content from the raw LLM output string.

    The LLM output is free text that may include header contact info, Education,
    Languages, References, and other non-target sections alongside the rewritten
    Summary, Experience, and Skills content.  Including all of it in the Jaccard
    denominator dilutes sim_llm with tokens that should never appear in the
    rendered target sections.

    This function splits the output by candidate section headings (short
    alphabetic lines that match _LLM_SECTION_KEYWORDS) and collects content
    only from target sections.

    Heuristic heading detection:
      - 1–5 words, all alphabetic characters (plus /, space)
      - Does NOT look like a bullet, date, or contact line
    """
    lines = llm_text.splitlines()
    current_is_target = False
    parts: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue

        # Detect section heading: short, mostly alphabetic, no digits or @ or |
        words = stripped.split()
        _alpha_only = re.sub(r"[^a-zA-Z ]", "", stripped).strip()
        is_heading = (
            1 <= len(words) <= 5
            and len(_alpha_only) >= len(stripped) * 0.80  # ≥ 80% alphabetic
            and not any(ch in stripped for ch in "@|0123456789+,:/")
        )
        if is_heading:
            current_is_target = _is_llm_section(stripped)
            # Do NOT append the heading itself: template headings replace LLM headings
            # in the rendered output, so including LLM heading words (e.g. "Technical"
            # from "Technical Skills" when the template uses "Skill") would add tokens
            # to llm_target_tokens that can never appear in the rendered IR, causing a
            # spurious gap in sim_llm even when content is fully injected.
        elif current_is_target:
            parts.append(stripped)

    return " ".join(parts)


def _parse_llm_sections(llm_text: str) -> dict[str, str]:
    """Split LLM output into per-section text keyed by canonical type.

    Returns a subset of {"summary", "experience", "skills"} — only keys for
    which content was found.  Uses the same heading-detection heuristic as
    _parse_llm_target_text.
    """
    lines = llm_text.splitlines()
    current_key: str | None = None
    parts: dict[str, list[str]] = {}

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        words = stripped.split()
        _alpha_only = re.sub(r"[^a-zA-Z ]", "", stripped).strip()
        is_heading = (
            1 <= len(words) <= 5
            and len(_alpha_only) >= len(stripped) * 0.80
            and not any(ch in stripped for ch in "@|0123456789+,:/")
        )
        if is_heading:
            heading_lower = stripped.lower()
            # Stop keywords take priority — "EDUCATIONAL HISTORY" must stop on
            # "education" before "history" maps it to experience.
            if any(kw in heading_lower for kw in _STOP_SECTION_KEYWORDS):
                current_key = None          # explicit stop at a non-target section
            else:
                matched_key = None
                for kw, key in _LLM_SECTION_TYPE_MAP:
                    if kw in heading_lower:
                        matched_key = key
                        break
                if matched_key is not None:
                    current_key = matched_key  # switch to a known target section
                # else: unrecognised heading (role title, company name, short bullet
                # fragment) — keep collecting into the current section
        elif current_key is not None:
            parts.setdefault(current_key, []).append(stripped)

    return {k: " ".join(v) for k, v in parts.items()}


def _ir_text_by_section_type(ir: dict) -> dict[str, str]:
    """Return rendered IR body text keyed by canonical section type.

    Only covers sections with unambiguous semantic types:
      "summary"    → semantic_type in {"summary", "profile"} or
                     section_id contains "summary_inserted"
      "experience" → semantic_type == "experience"
      "skills"     → semantic_type in {"skills", "competencies"} or
                     heading matches a skill keyword
    """
    _SUMMARY_TYPES = frozenset({"summary", "profile"})
    _SKILLS_TYPES = frozenset({"skills", "competencies", "competency"})
    _SKILLS_KEYWORDS = ("skill", "competenc", "technolog", "expertise")

    parts: dict[str, list[str]] = {}

    for sec in ir.get("sections", []):
        sec_type = (sec.get("semantic_type") or "").lower()
        sec_id = sec.get("section_id") or ""
        heading_obj = sec.get("heading") or {}
        heading = heading_obj.get("text", "").strip().lower() if heading_obj else ""

        if sec_type in _SUMMARY_TYPES or "summary_inserted" in sec_id:
            key = "summary"
        elif sec_type == "experience":
            key = "experience"
        elif sec_type in _SKILLS_TYPES or any(kw in heading for kw in _SKILLS_KEYWORDS):
            key = "skills"
        else:
            continue

        bucket = parts.setdefault(key, [])

        for p in sec.get("body_paras", []):
            t = (p.get("text", "") if isinstance(p, dict) else str(p)).strip()
            if t:
                bucket.append(t)

        for role in sec.get("roles", []):
            rh = role.get("header")
            if rh:
                t = rh.get("text", "").strip()
                if t:
                    bucket.append(t)
            for list_key in ("meta_lines", "bullets"):
                for p in role.get(list_key, []):
                    t = (p.get("text", "") if isinstance(p, dict) else str(p)).strip()
                    if t:
                        bucket.append(t)

    return {k: " ".join(v) for k, v in parts.items()}


def _ir_split_text(ir: dict) -> tuple[str, str]:
    """Split IR text into (llm_target_text, template_preserved_text).

    llm_target_text        — text from Summary / Experience / Skills sections
    template_preserved_text — text from header_paras + all other sections
                              (Education, Languages, References, etc.)
    """
    llm_parts: list[str] = []
    tmpl_parts: list[str] = []

    # header_paras = contact info → always template-preserved
    for p in ir.get("header_paras", []):
        t = p.get("text", "").strip()
        if t:
            tmpl_parts.append(t)

    for sec in ir.get("sections", []):
        heading_obj = sec.get("heading") or {}
        heading = heading_obj.get("text", "").strip() if heading_obj else ""

        # sec_summary_inserted is a synthesised LLM section regardless of heading
        sec_id = sec.get("section_id", "")
        is_llm = _is_llm_section(heading) or "summary_inserted" in sec_id

        target = llm_parts if is_llm else tmpl_parts

        if heading:
            target.append(heading)

        for p in sec.get("body_paras", []):
            t = p.get("text", "").strip()
            if t:
                target.append(t)

        for role in sec.get("roles", []):
            rh = role.get("header")
            if rh:
                t = rh.get("text", "").strip()
                if t:
                    target.append(t)
            for list_key in ("meta_lines", "bullets"):
                for p in role.get(list_key, []):
                    t = p.get("text", "").strip()
                    if t:
                        target.append(t)

    return " ".join(llm_parts), " ".join(tmpl_parts)


def _original_template_sections(template_docx_path: str) -> dict[str, str]:
    """Parse the original template DOCX and return per-section text for each target type.

    Used to detect sections whose rendered content is unchanged from the template,
    indicating that LLM injection was silently skipped.  Returns an empty dict on
    any failure so the caller can safely skip the check.
    """
    try:
        from tailor.compiler.docx_parser import parse_docx
        original_ir = parse_docx(template_docx_path)
        return _ir_text_by_section_type(original_ir.to_dict())
    except Exception:
        return {}


def _docx_to_text(docx_path: str) -> str:
    """Extract flat text from a DOCX template."""
    try:
        from docx import Document
        doc = Document(docx_path)
        return " ".join(p.text for p in doc.paragraphs if p.text.strip())
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def check_content_injection(
    llm_text: str,
    ir_dict: dict,
    template_docx_path: str,
) -> ContentInjectionResult:
    """Check whether the LLM output was applied to the template.

    Parameters
    ----------
    llm_text:             Raw LLM resume text (from generation JSON).
    ir_dict:              Rendered IR (already loaded, from *_IR.json).
    template_docx_path:   Original template DOCX path.
    """
    llm_target_text, tmpl_preserved_text = _ir_split_text(ir_dict)
    template_text = _docx_to_text(template_docx_path)

    ir_full_lower = (llm_target_text + " " + tmpl_preserved_text).lower()
    evidence: list[str] = []
    hard_fail = False

    # ── Hard check: placeholder / lorem ipsum ────────────────────────────────
    if "lorem ipsum" in ir_full_lower or (
        "lorem" in ir_full_lower.split() and "ipsum" in ir_full_lower.split()
    ):
        return ContentInjectionResult(
            score=0.0,
            hard_fail=True,
            sim_llm=0.0,
            sim_template=0.0,
            evidence=["Lorem ipsum placeholder text detected in rendered output"],
        )

    has_placeholder = any(
        ph in ir_full_lower
        for ph in ("[firstname]", "[lastname]", "[name]", "firstname lastname")
    )
    if has_placeholder:
        evidence.append("Template placeholder text still present in rendered output")

    # ── sim_llm: rendered target sections vs LLM target sections ─────────────
    # Both sides are filtered to Summary/Experience/Skills only.
    # Jaccard(rendered_target, llm_target) answers: "of the unique vocabulary
    # that appeared in the LLM's rewritten sections, what fraction also appears
    # in the rendered output's corresponding sections?"  This avoids dilution
    # from non-target LLM content (Education, Languages, References, header).
    llm_target_portion = _parse_llm_target_text(llm_text)
    llm_target_tokens = _tokenize(llm_target_portion) if llm_target_portion else _tokenize(llm_text)

    if llm_target_tokens:
        # Use recall (coverage) not Jaccard: measures what fraction of the LLM's
        # target-section vocabulary appears anywhere in the rendered output.
        # We use the FULL rendered IR text (not just LLM-keyword sections) because
        # some templates inject the summary into a non-standard section heading
        # (e.g. "OFFICE MANAGER" in template 7) which _ir_split_text classifies as
        # template-preserved even though it actually holds LLM content.  Searching
        # the full rendered text avoids that false-negative.
        sim_llm = _recall(_tokenize(ir_full_lower), llm_target_tokens)
    else:
        sim_llm = 0.0

    # ── Per-section breakdown ─────────────────────────────────────────────────
    # Whole-doc recall can mask a completely unreplaced section when another
    # section shares vocabulary (e.g. summary tokens covering experience tokens).
    # Compare each LLM section against its corresponding rendered IR section
    # independently and surface per-section gaps in evidence.
    _section_ev: list[str] = []
    _llm_sections = _parse_llm_sections(llm_text)
    _ir_sections = _ir_text_by_section_type(ir_dict)
    _orig_sections = _original_template_sections(template_docx_path)
    for _sec_key, _sec_name in (("summary", "Summary"), ("experience", "Experience"), ("skills", "Skills")):
        _llm_sec = _llm_sections.get(_sec_key, "")
        _ir_sec = _ir_sections.get(_sec_key, "")
        if not _llm_sec:
            continue
        if not _ir_sec:
            # No dedicated rendered section found — fall back to checking whether the
            # LLM section vocabulary appears anywhere in the full rendered document.
            # For experience/skills: a section-less template may carry the content in
            # body_paras of another section; use the per-section threshold.
            # For summary: the section is always injected verbatim, so nearly all its
            # vocabulary must appear in the output; use the tighter fallback threshold.
            _llm_sec_tokens = _tokenize(_llm_sec)
            _full_ir_tokens = _tokenize(ir_full_lower)
            _fallback_recall = _recall(_full_ir_tokens, _llm_sec_tokens) if _llm_sec_tokens else 0.0
            if _sec_key == "summary":
                _fallback_threshold = _SUMMARY_FALLBACK_RECALL_THRESHOLD
            else:
                _fallback_threshold = _SECTION_HARD_FAIL_THRESHOLD[_sec_key]
            if _fallback_recall < _fallback_threshold:
                hard_fail = True
                _section_ev.append(
                    f"{_sec_name} section: no rendered {_sec_name.lower()} section found; "
                    f"fallback recall={_fallback_recall:.2f} "
                    f"({round((1 - _fallback_recall) * 100)}% of LLM {_sec_name.lower()} "
                    f"vocabulary absent from rendered output) -- HARD FAIL"
                )
            continue
        _sec_recall = _recall(_tokenize(_ir_sec), _tokenize(_llm_sec))
        _sec_threshold = _SECTION_HARD_FAIL_THRESHOLD[_sec_key]
        if _sec_recall < _sec_threshold:
            hard_fail = True
            _section_ev.append(
                f"{_sec_name} section: sim={_sec_recall:.2f} "
                f"({round((1 - _sec_recall) * 100)}% of LLM {_sec_name.lower()} "
                f"vocabulary not reflected in rendered output) -- HARD FAIL"
            )

        # Check whether the rendered section is unchanged from the original template.
        # A high Jaccard with the template means LLM content was not injected — even
        # when the recall check above passes because the LLM happened to use similar
        # vocabulary (e.g. same company, past-tense rewrite of same bullets).
        # Second guard: if recall_llm is already high the LLM content IS present in
        # the rendered output, so "looks like template" means the LLM genuinely
        # reproduced the template text — not an injection failure.
        _orig_sec = _orig_sections.get(_sec_key, "")
        if _orig_sec:
            _orig_tok = _tokenize(_orig_sec)
            _ir_tok = _tokenize(_ir_sec)
            if _orig_tok and _ir_tok:
                _sim_to_orig = _jaccard(_ir_tok, _orig_tok)
                if (
                    _sim_to_orig >= _TEMPLATE_UNCHANGED_THRESHOLD
                    and _sec_recall < _TEMPLATE_UNCHANGED_MAX_LLM_RECALL
                ):
                    hard_fail = True
                    _section_ev.append(
                        f"{_sec_name} section content unchanged from template "
                        f"(sim_to_original={_sim_to_orig:.2f}, "
                        f"llm_recall={_sec_recall:.2f}) -- HARD FAIL"
                    )

    # ── sim_template: non-target sections vs original template ────────────────
    # Measures whether Education / Languages / References were preserved verbatim.
    # 1.0 = perfect carry-over (desired). Low = unexpected modification.
    tmpl_preserved_tokens = _tokenize(tmpl_preserved_text)
    template_tokens = _tokenize(template_text)

    if tmpl_preserved_tokens and template_tokens:
        sim_template = _jaccard(tmpl_preserved_tokens, template_tokens)
    else:
        sim_template = 0.0

    # ── Scoring ───────────────────────────────────────────────────────────────
    score = 100.0

    if has_placeholder:
        score -= 25.0

    # Primary signal: LLM injection quality in target sections.
    # Ideal is sim_llm = 1.0 (all LLM target-section vocabulary reflected in rendered output).
    # Any deviation from 1.0 is reported as a warning. Score penalty applies only when
    # the shortfall is significant.
    if not llm_target_tokens:
        evidence.append("No Summary/Experience/Skills sections found to assess injection")
    elif sim_llm >= 1.0:
        pass  # Perfect — all target-section LLM content is reflected
    elif sim_llm >= 0.80:
        # Suppress aggregate note when per-section items already explain the gap —
        # showing both would be redundant and confusing.
        if not _section_ev:
            evidence.append(
                f"Minor content gap in target sections: sim_llm={sim_llm:.2f} "
                f"(~{round((1.0 - sim_llm) * 100)}% of LLM target vocabulary not reflected)"
            )
    elif sim_llm >= 0.50:
        score -= 15.0
        evidence.append(
            f"Partial content injection in target sections: sim_llm={sim_llm:.2f}, "
            f"sim_template={sim_template:.2f}"
        )
    elif sim_llm >= 0.25:
        score -= 30.0
        evidence.append(
            f"Significant content injection gap: sim_llm={sim_llm:.2f}, "
            f"sim_template={sim_template:.2f}"
        )
    else:
        score -= 50.0
        evidence.append(
            f"Weak content injection in target sections: sim_llm={sim_llm:.2f}, "
            f"sim_template={sim_template:.2f}"
        )
        if sim_llm < 0.10 and llm_target_tokens:
            hard_fail = True
            evidence.append("LLM content appears absent from Summary/Experience/Skills")

    # Informational: template preservation for non-target sections.
    # sim_template close to 1.0 means Education/Languages/References were preserved.
    # Reported in evidence but does NOT affect the score.
    if tmpl_preserved_tokens and sim_template >= 0.70 and sim_template < 1.0:
        evidence.append(
            f"Non-target sections well-preserved from template: sim_template={sim_template:.2f}"
        )

    return ContentInjectionResult(
        score=max(0.0, min(100.0, score)),
        hard_fail=hard_fail,
        sim_llm=round(sim_llm, 3),
        sim_template=round(sim_template, 3),
        evidence=_section_ev + evidence,
    )


# ---------------------------------------------------------------------------
# Line-level injection check (reads only the final DOCX and PDF)
# ---------------------------------------------------------------------------

# Sections the LLM never rewrites, as typed by the template parser.  Sections
# typed "other" are left out: they can hold a summary or skills under an
# unusual heading, which the LLM does rewrite.
_SKILLS_HEADING_RE = re.compile(r"\bskills?\b|competenc|proficienc|\babilities\b|expertise", re.IGNORECASE)

_TEMPLATE_VERBATIM_TYPES: frozenset[str] = frozenset({
    "education", "certifications", "languages", "websites", "contact",
})

# A line counts as present when this share of its word triples is found.
# Below 1.0 because a triple is lost wherever PDF text wraps between columns.
_LINE_PRESENT_THRESHOLD = 0.60

_BULLET_LINE_RE = re.compile(r"^\s*[-*•●▪–]\s*(?=\S)")
_LABELLED_LINE_RE = re.compile(r"^[A-Z][\w &/-]{2,28}:\s")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+\w")
_LETTER_SPACED_RE = re.compile(r"(?:\S\s{1,3}){3,}\S")
_PROSE_MIN_WORDS = 9
_IDENTITY_MAX_WORDS = 14
_TECH_LINE_RE = re.compile(
    r"^\s*(?:[\w ]{0,14}\b)?(?:tech(?:nical|nology)?\s*stack|technologies|tools|stack|environment)"
    r"\b[^:]{0,12}:\s*\S", re.IGNORECASE,
)
_HIGHLIGHTS_LINE_RE = re.compile(r"^\s*highlights?\s*:\s*\S", re.IGNORECASE)
_MONTHS: frozenset[str] = frozenset(
    "jan january feb february mar march apr april may jun june jul july aug august sep sept "
    "september oct october nov november dec december present current ongoing now".split()
)
_CITY_LINE_RE = re.compile(r"^[A-Z][\w .'-]+,\s*[A-Z]{2}$")
_PLACEHOLDER_RE = re.compile(
    r"lorem ipsum|summarize your|key responsibilities|add your|describe your", re.IGNORECASE,
)


@dataclass
class ExpectedLine:
    section: str   # summary | experience | skills
    kind: str      # text | bullet | labelled | prose
    text: str
    role: int | None = None   # index of the LLM role the line belongs to


@dataclass
class InjectedLinesResult:
    expected: int = 0
    missing: list[ExpectedLine] = field(default_factory=list)
    template_expected: int = 0
    template_lost: list[str] = field(default_factory=list)
    # Role titles, companies and dates of the template.
    identity_expected: int = 0
    identity_lost: list[str] = field(default_factory=list)
    # Titles, companies or dates taken from the LLM although they differ from the template.
    identity_changed: list[str] = field(default_factory=list)
    # Role intros and tech stack lines the LLM dropped, so the original must stay.
    originals_expected: int = 0
    originals_lost: list[str] = field(default_factory=list)
    # Experience lines found under another job than in the LLM output.  Only
    # lines whose job can be located in the document are checked.
    placement_checked: int = 0
    misplaced: list[str] = field(default_factory=list)
    # Template text of rewritten sections that is still in the output.
    leftover: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not (
            self.missing or self.template_lost or self.identity_lost
            or self.identity_changed or self.originals_lost
            or self.misplaced or self.leftover
        )

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "expected": self.expected,
            "missing": [vars(m) for m in self.missing],
            "template_expected": self.template_expected,
            "template_lost": self.template_lost,
            "identity_expected": self.identity_expected,
            "identity_lost": self.identity_lost,
            "identity_changed": self.identity_changed,
            "originals_expected": self.originals_expected,
            "originals_lost": self.originals_lost,
            "placement_checked": self.placement_checked,
            "misplaced": self.misplaced,
            "leftover": self.leftover,
        }


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9+#]", "", unicodedata.normalize("NFKC", text).lower())


def _line_coverage(line: str, squashed_output: str) -> float:
    """Share of the line's word triples found in the output text."""
    words = [w for w in map(_squash, re.split(r"[\s\-\u2010-\u2015/]+", line)) if w]
    if not words:
        return 1.0
    triples = ["".join(words[i:i + 3]) for i in range(max(1, len(words) - 2))]
    return sum(t in squashed_output for t in triples) / len(triples)


def _has_all_words(line: str, squashed_output: str) -> bool:
    return all(w in squashed_output for w in map(_squash, line.split()) if len(w) >= 3)


def _collapse_letter_spacing(line: str) -> str:
    """'W O R K  H I S T O R Y' -> 'WORK HISTORY'; other lines unchanged."""
    stripped = line.strip()
    if not _LETTER_SPACED_RE.fullmatch(stripped):
        return line
    return " ".join(re.sub(r"\s", "", part) for part in re.split(r"\s{2,}", stripped))


def expected_llm_lines(llm_text: str, template_headings: Iterable[str] = ()) -> list[ExpectedLine]:
    """Lines of the LLM output that must reach the document."""
    return _split_llm_lines(llm_text, template_headings)[0]


def _split_llm_lines(
    llm_text: str, template_headings: Iterable[str] = (),
) -> tuple[list[ExpectedLine], list[list[str]]]:
    """Return (lines that must reach the document, identity lines per role).

    Only Summary, Experience and Skills are rewritten.  Inside Experience, role
    titles, companies and dates come from the template; bullets, role intros
    and labelled lines ("Tech Stack: ...") come from the LLM.  Section headings
    always come from the template.

    The LLM copies the rest of the template after its own sections.  A later
    section of a kind it already wrote, or a skills line, that repeats one of
    *template_headings* starts such a copy: old text, not tailored text.
    """
    headings = {_letters(h) for h in template_headings}
    from tailor.compiler.text_parser import parse_llm_output

    lines = [_collapse_letter_spacing(line) for line in llm_text.splitlines()]
    # The parser strips bullet marks and may return a role's lines as one flat
    # list, so bullets are recognised from the original text.
    bullets = {_squash(line) for line in lines if _BULLET_LINE_RE.match(line)}

    expected: list[ExpectedLine] = []
    roles: list[list[str]] = []
    written: set[str] = set()
    for section in parse_llm_output("\n".join(lines)):
        if section.semantic_type not in ("summary", "experience", "skills"):
            continue
        if section.semantic_type in written and _letters(section.heading) in headings:
            continue
        written.add(section.semantic_type)
        # (text, starts a new role) in document order
        content = [(text, False) for text in section.body_lines]
        for role in section.roles:
            content.append((role.header, True))
            content += [(text, False) for text in role.meta_lines + role.bullets]
        in_identity = False
        for text, is_header in content:
            if section.semantic_type == "skills" and _letters(text) in headings:
                break
            if len(_squash(text)) < 4:
                continue
            if section.semantic_type != "experience":
                kind = "text"
            elif is_header:
                kind = None
            elif _squash(text) in bullets:
                kind = "bullet"
            elif _LABELLED_LINE_RE.match(text) and not _YEAR_RE.search(text[:40]):
                kind = "labelled"
            elif len(text.split()) >= _PROSE_MIN_WORDS and not _YEAR_RE.search(text):
                kind = "prose"
            else:
                kind = None
            if kind is None:  # role title, company or dates: template text
                if is_header or not in_identity:
                    roles.append([])
                roles[-1].append(text)
                in_identity = True
                continue
            in_identity = False
            role_index = len(roles) - 1 if section.semantic_type == "experience" and roles else None
            expected.append(ExpectedLine(section.semantic_type, kind, text.strip(), role_index))
    return expected, roles


def _word_set(text: str) -> set[str]:
    """Words for comparing two wordings of the same line; numbers are excluded."""
    words = map(_squash, re.split(r"[\s|,;:/()\u2010-\u2015●•-]+", text))
    return {w for w in words if len(w) > 2 and not w.isdigit()}


def _docx_paragraphs(docx_path: str) -> list[tuple[str, bool]]:
    """(text, is_bullet) of every paragraph, with tabs and line breaks as newlines."""
    from docx import Document
    from docx.oxml.ns import qn

    result: list[tuple[str, bool]] = []
    for p in Document(docx_path).element.body.iter(qn("w:p")):
        if any(a.tag.endswith("}Fallback") for a in p.iterancestors()):
            continue
        text = ""
        for el in p.iter(qn("w:t"), qn("w:tab"), qn("w:br")):
            if next(el.iterancestors(qn("w:p"))) is not p:
                continue  # belongs to a text box nested in this paragraph
            if el.tag == qn("w:t"):
                text += el.text or ""
            elif el.getparent().tag == qn("w:r"):
                text += "\n"
        if text.strip():
            is_bullet = p.find(".//" + qn("w:numPr")) is not None or bool(_BULLET_LINE_RE.match(text))
            result.append((text, is_bullet))
    return result


def _template_role_lines(
    template_docx_path: str, llm_identity: list[str],
) -> tuple[list[str], list[str]]:
    """Return (identity lines, role intros and tech stack lines) of the template.

    Identity lines are short template lines that match a title, company or date
    line of the LLM output.  An intro is prose between a role's identity lines
    and its first bullet.
    """
    llm_words = [_word_set(line) for line in llm_identity]
    llm_years = [set(_YEAR_RE.findall(line)) for line in llm_identity]

    def matches(line: str) -> tuple[bool, bool]:
        """(same words, same years) as a title, company or date line of the LLM."""
        words, years = _word_set(line), set(_YEAR_RE.findall(line))
        return (
            bool(words) and any(len(words & w) / len(words) >= 0.75 for w in llm_words),
            bool(years) and any(years <= y for y in llm_years),
        )

    def is_role_text(line: tuple[str, bool] | None) -> bool:
        """A bullet or prose of a role, not one of its title, company or date lines."""
        if line is None:
            return False
        text, is_bullet = line
        return is_bullet or (len(text.split()) >= _PROSE_MIN_WORDS and not any(matches(text)))

    identity: list[str] = []
    adjuncts: list[str] = []
    paragraphs = _docx_paragraphs(template_docx_path)
    last_identity = None
    for i, (text, is_bullet) in enumerate(paragraphs):
        if _PLACEHOLDER_RE.search(text):
            continue
        lines = [line for line in map(str.strip, text.split("\n")) if line]
        for j, line in enumerate(lines):
            if is_bullet or len(line.split()) > _IDENTITY_MAX_WORDS or len(_squash(line)) < 4:
                continue
            same_words, same_years = matches(line)
            # A dated line between a role's bullets or prose is a sub-heading of
            # the old text, which the LLM rewrites, not the role's dates.
            above = (lines[j - 1], False) if j else _paragraph(paragraphs, i - 1)
            below = (lines[j + 1], False) if j + 1 < len(lines) else _paragraph(paragraphs, i + 1)
            if same_years and not same_words and is_role_text(above) and is_role_text(below):
                continue
            if same_words or same_years:
                identity.append(line)
                last_identity = i
        if last_identity is None or is_bullet or last_identity == i:
            continue
        is_intro = (
            i - last_identity == 1
            and len(text.split()) >= _PROSE_MIN_WORDS
            and i + 1 < len(paragraphs)
            and paragraphs[i + 1][1]
        )
        # A tech stack line belongs to a role when bullets precede it.
        if is_intro or _HIGHLIGHTS_LINE_RE.match(text) or (_TECH_LINE_RE.match(text) and paragraphs[i - 1][1]):
            adjuncts.append(" ".join(text.split()))
    return list(dict.fromkeys(identity)), list(dict.fromkeys(adjuncts))


def _paragraph(paragraphs: list[tuple[str, bool]], i: int) -> tuple[str, bool] | None:
    """The line of paragraph *i* next to the paragraph before or after it."""
    if not 0 <= i < len(paragraphs):
        return None
    return paragraphs[i]


def _all_docx_text(docx_path: str) -> str:
    """Text of every run in the body, including tables and text boxes."""
    from docx import Document
    from docx.oxml.ns import qn

    body = Document(docx_path).element.body
    return " ".join(t.text or "" for t in body.iter(qn("w:t")))


def _pdf_text(pdf_path: str) -> str:
    import fitz

    with fitz.open(pdf_path) as doc:
        return " ".join(page.get_text() for page in doc)


def _letters(text: str) -> str:
    return re.sub(r"[^a-z]", "", (text or "").lower())


def _is_skills_heading(text: str) -> bool:
    """A short line that names a skills section, such as "Skills & Competencies"."""
    words = text.split()
    return 0 < len(words) <= 8 and not text.rstrip().endswith((".", ",", ":")) and bool(
        _SKILLS_HEADING_RE.search(text)
    )


def _template_sections(template_docx_path: str) -> list[tuple[str, str, list[str]]]:
    """(type, heading, body lines) of the template's sections.

    The parser misses some headings and files their text under the section
    above, or types a skills section as "other"; a skills heading found by its
    words starts a skills section of its own.
    """
    from tailor.compiler.docx_parser import parse_docx

    result: list[tuple[str, str, list[str]]] = []
    for section in parse_docx(template_docx_path).sections:
        kind = "skills" if _is_skills_heading(section.title or "") else section.semantic_type
        result.append((kind, section.title or "", []))
        for p in section.body_paras:
            if _is_skills_heading(p.text):
                result.append(("skills", p.text.strip(), []))
            else:
                result[-1][2].append(p.text)
    return result


def _template_verbatim_lines(template_docx_path: str) -> list[str]:
    """Lines of the template that must survive unchanged."""
    lines: list[str] = []
    for kind, _, body in _template_sections(template_docx_path):
        if kind in _TEMPLATE_VERBATIM_TYPES:
            lines += [line.strip() for line in body]
    lines += sorted(set(_EMAIL_RE.findall(_all_docx_text(template_docx_path))))
    return [line for line in dict.fromkeys(lines) if len(_squash(line)) >= 8]


def _misplaced_lines(
    expected: list[ExpectedLine], roles: list[list[str]],
    identity: list[str], squashed_docx: str,
) -> tuple[int, list[str]]:
    """Return (lines checked, lines that follow the heading of another job).

    A job is located by its most specific title or company line: one that
    matches exactly one LLM role and occurs once in the document.  Dates and
    cities are not used, because templates often set them apart from the job.  Unless every job
    is located nothing is checked.
    """
    role_words = [_word_set(" ".join(lines)) for lines in roles]
    role_years = [set(_YEAR_RE.findall(" ".join(lines))) for lines in roles]
    anchors: dict[int, str] = {}
    for line in identity:
        words, years, needle = _word_set(line), set(_YEAR_RE.findall(line)), _squash(line)
        matches = [
            i for i in range(len(roles))
            if years <= role_years[i] and len(words & role_words[i]) >= 0.75 * len(words)
        ]
        if (
            words - _MONTHS and not _CITY_LINE_RE.match(line) and len(matches) == 1 and len(needle) >= 6
            and squashed_docx.count(needle) == 1
            and len(needle) > len(anchors.get(matches[0], ""))
        ):
            anchors[matches[0]] = needle
    # An unlocated job would make its lines look like the previous job's.
    if len(anchors) < 2 or len(anchors) < len(roles):
        return 0, []

    ordered = sorted((squashed_docx.index(needle), role) for role, needle in anchors.items())
    checked, misplaced = 0, []
    for line in expected:
        needle = _squash(line.text)
        if line.role is None or len(needle) < 20 or squashed_docx.count(needle) != 1:
            continue
        checked += 1
        position = squashed_docx.index(needle)
        owner = next((role for start, role in reversed(ordered) if start < position), None)
        if owner != line.role:
            misplaced.append(line.text)
    return checked, misplaced


def _rewritten_template_lines(template_docx_path: str) -> list[str]:
    """Summary, experience and skills text of the template, which the LLM replaces."""
    from tailor.compiler.docx_parser import parse_docx

    lines: list[str] = []
    for section in parse_docx(template_docx_path).sections:
        if section.semantic_type in ("summary", "experience"):
            lines += [p.text for p in section.body_paras]
            lines += [p.text for role in section.roles for p in role.bullets]
    # Skills are often short items, so shorter lines count there.
    skills = [line for kind, _, body in _template_sections(template_docx_path) if kind == "skills" for line in body]
    return list(dict.fromkeys(
        " ".join(line.split()) for line in lines + skills
        if len(line.split()) >= 6 or (line in skills and len(line.split()) >= 3)
    ))


def check_injected_lines(
    llm_text: str,
    output_docx_path: str,
    output_pdf_path: str,
    template_docx_path: str,
    template_pdf_path: str | None = None,
) -> InjectedLinesResult:
    """Check line by line that the right text is in the final DOCX and PDF.

    A line must be in both files.  ``template_docx_path`` is the reference for
    the sections the LLM must not change.  For PDF-origin samples pass the
    companion DOCX and, as ``template_pdf_path``, the PDF that was rendered:
    only lines found in that PDF are required.
    """
    outputs = [_squash(_all_docx_text(output_docx_path)), _squash(_pdf_text(output_pdf_path))]

    def present(line: str) -> bool:
        return min(_line_coverage(line, o) for o in outputs) >= _LINE_PRESENT_THRESHOLD

    def template_line_present(line: str) -> bool:
        # Short template lines may be split across table cells, so finding all
        # their words (and years) is enough.
        return present(line) or all(
            _has_all_words(line, o) and all(y in o for y in _YEAR_RE.findall(line))
            for o in outputs
        )

    sections = _template_sections(template_docx_path)
    expected, llm_roles = _split_llm_lines(llm_text, [heading for _, heading, _ in sections])
    llm_identity = [line for role in llm_roles for line in role]
    identity, adjuncts = _template_role_lines(template_docx_path, llm_identity)
    verbatim = _template_verbatim_lines(template_docx_path)
    if template_pdf_path:
        source = _squash(_pdf_text(template_pdf_path))
        verbatim, identity, adjuncts = (
            [v for v in lines if _line_coverage(v, source) >= _LINE_PRESENT_THRESHOLD]
            for lines in (verbatim, identity, adjuncts)
        )
    # The template parser can file job bullets under another section; text the
    # LLM rewrote is checked as an LLM line, not as template text.
    rewritten = [_tokenize(e.text) for e in expected if e.section == "experience"]
    verbatim = [
        v for v in verbatim
        if not any(_recall(tokens, _tokenize(v)) >= 0.5 for tokens in rewritten)
    ]

    # A dropped intro or tech stack line is one no LLM line of the section rewrites.
    rewritten_words = [_word_set(e.text) for e in expected if e.section == "experience"]
    dropped = [
        a for a in adjuncts
        if not any(len(_word_set(a) & w) >= 0.4 * len(_word_set(a)) for w in rewritten_words)
    ]
    # Words of an LLM title, company or date line that the template does not have.
    template_text = _squash(_all_docx_text(template_docx_path))
    identity_changed = []
    for line in llm_identity:
        new_words = [w for w in _word_set(line) if w not in template_text]
        new_words += [y for y in _YEAR_RE.findall(line) if y not in template_text]
        if new_words and present(line):
            identity_changed.append(line)

    # Replaced text must be gone.  Text the LLM kept, or that must stay by one
    # of the rules above, is not a leftover.
    # Old text the LLM repeats is not a leftover, except old skills: the LLM
    # copies the rest of the template, and Skills are always rewritten.
    llm_squashed = _squash(llm_text)
    tailored_squashed = _squash("\n".join([e.text for e in expected] + llm_identity))
    old_skills = {
        " ".join(line.split()) for kind, _, body in sections if kind == "skills" for line in body
    }
    new_skills = any(e.section == "skills" for e in expected)
    kept = {_squash(line) for line in identity + adjuncts + verbatim}
    leftover = [
        line for line in _rewritten_template_lines(template_docx_path)
        if _squash(line) not in kept
        and (new_skills or line not in old_skills)      # without new skills the old ones stay
        and _line_coverage(line, tailored_squashed if line in old_skills else llm_squashed) < 0.5
        and min(_line_coverage(line, o) for o in outputs) >= 0.9
    ]
    placement_checked, misplaced = _misplaced_lines(expected, llm_roles, identity, outputs[0])

    return InjectedLinesResult(
        expected=len(expected),
        missing=[e for e in expected if not present(e.text)],
        template_expected=len(verbatim),
        template_lost=[v for v in verbatim if not template_line_present(v)],
        identity_expected=len(identity),
        identity_lost=[v for v in identity if not template_line_present(v)],
        identity_changed=identity_changed,
        originals_expected=len(dropped),
        originals_lost=[a for a in dropped if not present(a)],
        placement_checked=placement_checked,
        misplaced=misplaced,
        leftover=leftover,
    )
