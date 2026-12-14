"""Top-level compiler pipeline: template + LLM text → output DOCX.

Two entry points:
- compile_resume(template_path, llm_text, output_path) — DOCX template on disk
- compile_resume_from_ir(template_ir, llm_text, output_path) — pre-parsed IR
  (used for PDF-sourced resumes; template_path is the CLI default DOCX for
   page geometry / style inheritance only).
- compile_resume_from_pdf(pdf_path, llm_text, output_path) — parse_pdf +
  compile_resume_from_ir.  All PDF post-parse stages live in
  compile_resume_from_ir so the SaaS path (IR loaded from the DB) and the
  CLI / test path (fresh parse) share one code path (issue #160).

Both entry points accept an optional *classification* (ClassificationOutput)
that constrains how apply_tailored updates section content.  When None the
pipeline behaves identically to before (fully backward-compatible).
"""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from tailor.compiler.docx_parser import parse_docx
from tailor.compiler.docx_renderer import render_docx
from tailor.compiler.layout import apply_layout_fitting
from tailor.compiler.models import ResumeDocument
from tailor.compiler.text_parser import parse_llm_output
from tailor.compiler.updater import apply_tailored

if TYPE_CHECKING:
    from tailor.compiler.classification_models import ClassificationOutput
    from tailor.compiler.models import ResumeSection
    from tailor.compiler.text_parser import LlmSection

log = logging.getLogger(__name__)


def compile_resume(
    template_path: str,
    llm_text: "str | list[LlmSection]",
    output_path: str,
    classification: "ClassificationOutput | None" = None,
) -> None:
    """Parse *template_path*, apply *llm_text*, render to *output_path*.

    Parameters
    ----------
    template_path:
        Path to the master resume DOCX template.
    llm_text:
        LLM output (resume only, not cover letter): plain text, or sections
        already parsed from it.
    output_path:
        Destination path for the rendered DOCX.
    classification:
        Optional upload-time classification (ClassificationOutput).  When
        provided, section update behavior is constrained by rewrite_policy,
        preserve_heading, and preserve_body_structure.  None → existing behavior.

    Raises
    ------
    ValueError
        If section/role anchors in the LLM output don't match the template
        (see updater module).
    """
    original = parse_docx(template_path)
    llm_sections = parse_llm_output(llm_text) if isinstance(llm_text, str) else llm_text
    llm_sections = apply_layout_fitting(original, llm_sections)
    updated = apply_tailored(original, llm_sections, classification=classification)
    render_docx(updated, template_path, output_path)
    log.debug(
        "compile_resume: %d sections, %d total paras → %s",
        len(updated.sections),
        len(updated.all_paras),
        output_path,
    )
    return updated


def compile_resume_from_ir(
    template_ir: ResumeDocument,
    llm_text: "str | list[LlmSection]",
    output_path: str,
    style_template_path: str,
    classification: "ClassificationOutput | None" = None,
) -> ResumeDocument:
    """Apply *llm_text* to a pre-parsed *template_ir* and render to *output_path*.

    Used for PDF-sourced resumes.  The IR may come straight from ``parse_pdf``
    (CLI, rendering harness, evaluator) or from ``ResumeDocument.from_dict``
    on the JSON stored in the database at upload time (SaaS).  Every
    post-parse stage (container semantics, render-mode classification,
    footer capture, colour clearing, bullet/heading normalisation, column
    re-sort, ...) runs here so both origins render identically (issue #160).
    Stages only read fields that survive ``to_dict``/``from_dict``.

    Parameters
    ----------
    template_ir:
        Deserialized ResumeDocument (source_kind='pdf').
    llm_text:
        LLM output (resume only, not cover letter): plain text, or sections
        already parsed from it.
    output_path:
        Destination path for the rendered DOCX.
    style_template_path:
        Path to a DOCX file used only for page geometry / style inheritance
        (e.g. the CLI default resume template).  Content is stripped; PDF-
        sourced paragraphs are rendered via para_builder.
    classification:
        Optional upload-time classification (ClassificationOutput).  When
        provided, section update behavior is constrained by rewrite_policy,
        preserve_heading, and preserve_body_structure.  None → existing behavior.

    Raises
    ------
    ValueError
        If section/role anchors in the LLM output don't match the template IR.
    """
    log.debug(
        "TABLE_LAYOUT_MODE_DETECTED: mode=%r column_split_x=%s section_row_table=%s",
        template_ir.layout.table_layout_mode,
        template_ir.layout.column_split_x,
        template_ir.layout.section_row_table,
    )
    # Infer container semantics: annotates each section with a container_type
    # (rewriteable_region, preserve_region, independent_vertical_stack, etc.)
    # and returns a ContainerTree for renderer + diagnostic consumption.
    from tailor.compiler.container_semantics import infer_container_semantics
    _container_tree = infer_container_semantics(template_ir)
    log.debug(
        "CONTAINER_SEMANTICS: mode=%r containers=%d sections_annotated=%d",
        _container_tree.document_mode,
        len(_container_tree.containers),
        sum(1 for s in template_ir.sections if s.container_type),
    )
    # Remove contact/footer items (phone, email) that landed in role bullets on
    # single-page PDFs — they would otherwise become LLM bullet archetypes and
    # produce wrong size, indent, and italic on generated bullets.
    _strip_template_footer_bullets(template_ir)

    # Capture footer paras BEFORE apply_tailored replaces section content.
    # These are body paragraphs that carry a dark background_color (detected as
    # a footer band via pixel sampling in parse_pdf).  apply_tailored replaces
    # section body content with LLM output, so footer paras would otherwise be lost.
    _footer_bg = template_ir.layout.footer_bg_color
    if _footer_bg:
        _LIGHT = frozenset(("ffffff", "fefefe", "f8f8f8"))
        _footer_paras = []
        for _sec in template_ir.sections:
            for _pm in _sec.body_paras:
                _pp = _pm.paragraph_profile
                if _pp and _pp.background_color and _pp.background_color not in _LIGHT:
                    _footer_paras.append(_pm)
        template_ir.footer_paras = _footer_paras

    # Classify section render modes from template_ir geometry BEFORE apply_tailored
    # replaces body_paras (which carry the column_id and x/width info).
    # Modes: FULL_WIDTH (body spans both columns), PARALLEL_BODY (left+right content),
    # SINGLE_COLUMN (default).
    if template_ir.layout.column_split_x is not None:
        for _sec in template_ir.sections:
            _sec.render_mode = _classify_section_render_mode(_sec, template_ir.layout)
            log.debug(
                "SECTION_RENDER_MODE sec=%r mode=%s body_paras=%d",
                _sec.title, _sec.render_mode, len(_sec.body_paras),
            )

    # Preserve right-column body_paras for PARALLEL_BODY sections so they can be
    # re-injected into updated after apply_tailored replaces section content.
    # apply_tailored clears redistributed right-column body_paras for experience
    # sections (replacing them with LLM content), so this is the only place to
    # capture them before they are lost.
    _parallel_right_paras: "dict[str, list]" = {}
    for _sec in template_ir.sections:
        if _sec.render_mode == "PARALLEL_BODY":
            _rp = [
                pm for pm in _sec.body_paras
                if pm.paragraph_profile and pm.paragraph_profile.column_id == "right"
            ]
            if _rp:
                _parallel_right_paras[_sec.title] = _rp

    # Capture footer items from PARALLEL_BODY sections when footer_bg_color was not
    # detected by pixel-sampling.  Body paras at the very bottom of the page (y > 90%
    # of page height) that were redistributed into section body_paras by the parser
    # belong to the footer band and should be rendered there, not in section content.
    _parallel_footer_items: "list" = []
    _footer_y_thresh = (
        template_ir.layout.page_height_pt * 0.90
        if template_ir.layout.page_height_pt else None
    )
    if (
        _footer_y_thresh is not None
        and template_ir.layout.column_split_x is not None
        and not template_ir.layout.footer_bg_color
        and template_ir.layout.header_bg_color
    ):
        for _sec in template_ir.sections:
            for _pm in _sec.body_paras:
                _pp = _pm.paragraph_profile
                if _pp and _pp.y_pt > _footer_y_thresh:
                    _parallel_footer_items.append(_pm)
        if _parallel_footer_items:
            log.debug(
                "FOOTER_DETECTED items=%d y_thresh=%.1f bg_from_header=%s",
                len(_parallel_footer_items),
                _footer_y_thresh,
                template_ir.layout.header_bg_color,
            )

    llm_sections = parse_llm_output(llm_text) if isinstance(llm_text, str) else llm_text
    llm_sections = apply_layout_fitting(template_ir, llm_sections, skip_compaction=True)
    updated = apply_tailored(template_ir, llm_sections, classification=classification)

    # Catastrophic parse failure guard: when the parser found 0 sections but
    # dumped 30+ paragraphs into header_paras (e.g. date-annotated single-column
    # layouts where section boundaries were not detected), trim header_paras to
    # the true header area (name + contact block near page top) and switch to
    # single-column rendering so LLM-generated sections render cleanly.
    _catastrophic_parse = (
        len(template_ir.sections) == 0
        and len(template_ir.header_paras) > 30
    )
    if _catastrophic_parse:
        _TRUE_HDR_Y_MAX = 150.0  # pt — keeps name + contact, discards section headings
        updated.header_paras = [
            hp for hp in updated.header_paras
            if not hp.paragraph_profile
            or hp.paragraph_profile.y_pt is None
            or hp.paragraph_profile.y_pt < _TRUE_HDR_Y_MAX
        ]
        # Force single-column rendering: two-col path would create a wrong-width
        # left column and duplicate old template content from bloated header_paras.
        updated.layout.column_split_x = None
        log.debug(
            "CATASTROPHIC_PARSE_FALLBACK: trimmed header_paras=%d forced single-col",
            len(updated.header_paras),
        )

    # Re-inject footer paras if they were lost during apply_tailored
    if template_ir.footer_paras and not updated.footer_paras:
        updated.footer_paras = list(template_ir.footer_paras)

    # Copy render modes from template_ir to updated (lost during apply_tailored).
    # Match by normalized title; unmatched sections (LLM-injected) stay None.
    _template_modes = {s.title.strip().lower(): s.render_mode for s in template_ir.sections}
    for _sec in updated.sections:
        if _sec.render_mode is None:
            _sec.render_mode = _template_modes.get(_sec.title.strip().lower())

    # Clear PDF-extracted text colors from all content paragraphs before rendering.
    _clear_pdf_content_colors(updated)
    # For two-column templates with a full-width header: move the LLM-injected
    # Professional Summary body into header_paras so it renders above the table.
    _inject_llm_summary_into_header(updated)
    # Merge extra LLM skills section into an existing section's skills sub-block
    # (e.g. "SKILLS & ABILITIES" inside a CONTACT section body) so the skills
    # content appears in the correct place rather than as a separate banner.
    _inject_skills_into_section_body(updated)
    # Remove orphan sections and clear stale body_paras for sections with roles.
    # NOTE: this clears body_paras for experience sections to avoid double-rendering.
    # The PARALLEL_BODY right-para re-injection runs AFTER this call.
    _remove_orphan_subsections(updated)

    # Re-inject right-column paras for PARALLEL_BODY sections after _remove_orphan_subsections
    # has cleared body_paras for experience sections.  The original right-column content
    # (redistributed by _redistribute_parallel_body in the parser) is re-attached so the
    # renderer can place it in the right cell of the two-column body row.
    # Footer items (y > 90% of page) are excluded — they go into footer_paras instead.
    _footer_ids: "frozenset[int]" = frozenset(id(pm) for pm in _parallel_footer_items)
    for _sec in updated.sections:
        if _sec.render_mode == "PARALLEL_BODY" and _sec.title in _parallel_right_paras:
            _has_right = any(
                pm.paragraph_profile and pm.paragraph_profile.column_id == "right"
                for pm in _sec.body_paras
            )
            if not _has_right:
                _non_footer = [
                    pm for pm in _parallel_right_paras[_sec.title]
                    if id(pm) not in _footer_ids
                ]
                _sec.body_paras.extend(_non_footer)

    # Restore footer band: store captured footer items in footer_paras and set the
    # footer background color using the header dark color as a fallback.
    if _parallel_footer_items and not updated.footer_paras:
        updated.footer_paras = _parallel_footer_items
        if not updated.layout.footer_bg_color and updated.layout.header_bg_color:
            updated.layout.footer_bg_color = updated.layout.header_bg_color
    # Move extra LLM sections (e.g. Professional Summary) out of the left sidebar
    # column for two-column PDF templates that have no matching left-column section.
    _fix_extra_left_sections(template_ir, updated)
    # Normalize bullet font size and italic within each section so all bullets
    # share the same style regardless of which archetype was used for cloning.
    _normalize_bullet_styles(updated)
    # Apply the template's section-heading capitalisation convention to LLM-injected
    # sections (e.g. 'Technical Skills' → 'TECHNICAL SKILLS' when all template
    # section headings are ALL-CAPS).
    _apply_heading_case_convention(updated)
    # Apply the template's role-header capitalisation to LLM-updated role entries
    # (e.g. if template uses ALL CAPS roles, keep that convention in the output).
    _apply_role_header_case_convention(template_ir, updated)

    # Re-sort sections by column for PDF two-column documents.
    # Done AFTER _fix_extra_left_sections so LLM-injected extra sections (e.g.
    # Technical Skills) already have col_id="right" and sort correctly after
    # the template's left-column sections rather than interleaving with them.
    #
    # We use a STABLE sort on col_order only (left=1 before right=2) so that
    # the within-column order from apply_tailored is preserved.  Sorting by
    # y_top_pt was incorrect for multi-page PDFs where page-relative y values
    # are not monotone across the full document (a section at the top of page 2
    # has a smaller y than a section at the bottom of page 1, causing page 2
    # sections to sort before page 1 sections in the same column).
    if (
        updated.source_kind == "pdf"
        and updated.layout.column_split_x is not None
    ):
        from tailor.compiler.models import ParaModel as _ParaModel  # local import

        def _sec_col_key(sec) -> int:
            pp = sec.heading.paragraph_profile
            return (
                1 if (pp and pp.column_id == "left")
                else 2 if (pp and pp.column_id == "right")
                else 0
            )

        updated.sections.sort(key=_sec_col_key)  # Python sort is stable

        if not updated.layout.section_row_table:
            # Re-order all_paras to reflect the new section order while preserving
            # each para's existing position within its section.  Rebuilding from
            # scratch would add body_paras that apply_tailored excluded, causing
            # duplicate content.  Instead we map each existing para to its section
            # index (post-sort) and use its original all_paras position as tiebreaker.
            sec_order: "dict[int, int]" = {}
            for si, sec in enumerate(updated.sections):
                sec_order[id(sec.heading)] = si
                for pm in sec.body_paras:
                    sec_order[id(pm)] = si
                for role in sec.roles:
                    for pm in [role.header, *role.header_extra, *role.meta_lines, *role.bullets]:
                        sec_order[id(pm)] = si

            # Use first-occurrence position: if the same PM object appears twice
            # (aliased role headers), the later occurrence must not overwrite the
            # earlier position, which would place the header after its own bullets.
            orig_pos: "dict[int, int]" = {}
            for _i, _pm in enumerate(updated.all_paras):
                if id(_pm) not in orig_pos:
                    orig_pos[id(_pm)] = _i

            updated.all_paras.sort(
                key=lambda pm: (sec_order.get(id(pm), -1), orig_pos.get(id(pm), 0))
            )

    render_docx(updated, style_template_path, output_path)
    log.debug(
        "compile_resume_from_ir: %d sections, %d total paras → %s",
        len(updated.sections),
        len(updated.all_paras),
        output_path,
    )
    return updated


def _lum_hex(h: str) -> float:
    """Return average RGB luminance (0–255) for a hex color string."""
    h = (h or "").lstrip("#").lower()
    if len(h) != 6:
        return -1.0
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (r + g + b) / 3.0


def _is_dark_hex(h: str) -> bool:
    """Return True if hex color has average luminance < 128 (i.e. is visually dark)."""
    l = _lum_hex(h)
    return l >= 0 and l < 128


def _contrast_score(fg: str | None, bg: str | None) -> float:
    """Return a simple contrast score (0–255) between two hex colors.

    Higher is better.  Values below ~50 indicate poor readability.
    """
    if not fg or not bg:
        return 255.0  # unknown — assume OK
    return abs(_lum_hex(fg) - _lum_hex(bg))


def _clear_pdf_content_colors(doc: ResumeDocument) -> None:
    """Normalize styling on LLM-generated content paragraphs in a PDF-sourced doc.

    Three problems are fixed here:

    1. Color bleed: PDF-extracted text_color (hyperlink blue, author styling)
       bleeds onto new content via clone_as when the updater copies it from a
       colored archetype.  Bullets and body paragraphs are reset to the DOCX
       default (no explicit color).  Section headings and role_headers keep their
       accent color — they are structural design elements, not replaced content.

    2. Heading-style bleed (oversized): when a section has no body paragraphs,
       the updater falls back to the section heading as clone archetype.  The
       heading carries bold=True and an elevated font_size_pt.  Any paragraph/
       bullet whose font_size_pt is more than 10% above the document default AND
       is bold is treated as a heading-clone artefact and normalized to body-text
       styling (bold=False, font_size_pt=default).

    3. Role-header bold bleed (same-size): when a role has no bullets, the updater
       uses orig.header as the bullet archetype.  Role headers are bold even when
       their font_size equals the document default, so new bullets inherit bold.
       Bullets are never legitimately bold in a resume, so bold is unconditionally
       cleared from all bullet semantics regardless of font size.
    """
    default_size = (doc.layout.default_font_size_pt if doc.layout else None) or 11.0

    def _fix(paras):
        for pm in paras:
            pp = pm.paragraph_profile
            if pp is None:
                continue
            if pm.semantic in ("section_heading", "role_header"):
                continue  # keep template accent colors on structural headings
            # Keep text_color only for truly dark backgrounds (e.g. white text on a
            # dark header band).  Light-tinted backgrounds (beige, pale-blue) must
            # NOT be treated as dark — use luminance < 128 as the threshold.
            bg = pp.background_color
            if bg and _is_dark_hex(bg):
                continue
            # Strip color from LLM-replaced content (bullets, body paragraphs, meta).
            # PDF-extracted colors bleed onto new content via clone_as; clearing them
            # ensures body text renders in the default DOCX color.
            # Original template paragraphs carry a non-empty para_id (e.g. 'para_1');
            # they are structural design elements whose accent colors must be preserved
            # (e.g. KRISTI LARR name in dark-red #943613).  Only LLM-injected clones
            # (para_id="" or None) get their color stripped.
            if not pm.para_id:
                pp.text_color = None
            if pm.semantic == "bullet":
                # Bullets are never bold — clear unconditionally (fixes role-header
                # bold bleed when the role header is the only archetype available).
                pp.bold = False
            elif pm.semantic == "paragraph":
                # Normalize heading-style bleed: bold + oversized font on
                # LLM-injected body content (para_id="") means the paragraph
                # was cloned from a heading or all-bold archetype.
                # Original template paragraphs (non-empty para_id) keep their
                # font so that candidate names (e.g. 42pt "Alexander") are
                # not reduced to body-text size.
                if not pm.para_id:
                    # LLM-injected: clear bold unconditionally
                    pp.bold = False
                    if pp.font_size_pt and pp.font_size_pt > default_size * 1.1:
                        pp.font_size_pt = default_size

    _fix(doc.header_paras)
    _fix(doc.all_paras)

    # Fix 22: Apply white text ONLY on genuinely dark backgrounds (luminance < 128).
    # Previous code used a hardcoded _LIGHT_BG_SET of 3 pure-white values; any
    # light-tinted background (beige fdf3eb, pale-blue d9e4ec) fell through and
    # incorrectly received white text.  The luminance threshold is consistent with
    # _is_dark_bg in docx_renderer.py.
    #
    # Two triggers for dark-background detection on header paragraphs:
    #   (a) per-paragraph background_color (explicit in PDF extraction)
    #   (b) layout.header_bg_color as fallback — covers vector-shape backgrounds
    #       not captured as per-para fills.
    _layout_header_bg = (doc.layout.header_bg_color if doc.layout else None) or ""
    for _pm in doc.header_paras:
        _pp = _pm.paragraph_profile
        if _pp is None:
            continue
        _bg = _pp.background_color or _layout_header_bg
        if _bg and _is_dark_hex(_bg):
            if _pp.font_size_pt and _pp.font_size_pt >= 20.0:
                _pp.alignment = "center"
            if _pp.text_color is None:
                _pp.text_color = "ffffff"

    for sec in doc.sections:
        _fix(sec.body_paras)
        for role in sec.roles:
            _fix([role.header] + list(role.header_extra) + role.meta_lines + role.bullets)
        # Fix 22 (section extension): white text only on dark per-paragraph backgrounds.
        for _pm in [sec.heading, *sec.body_paras]:
            _pp = _pm.paragraph_profile
            if _pp and _pp.background_color and _is_dark_hex(_pp.background_color):
                if _pp.text_color is None:
                    _pp.text_color = "ffffff"
        for _role in sec.roles:
            for _pm in [_role.header, *_role.header_extra, *_role.meta_lines, *_role.bullets]:
                _pp = _pm.paragraph_profile
                if _pp and _pp.background_color and _is_dark_hex(_pp.background_color):
                    if _pp.text_color is None:
                        _pp.text_color = "ffffff"

    # Full-page dark background (sample 15 style): single-column + dark header_bg +
    # full_page_bg image → apply white to all section content.
    # Two-column templates with full_page_bg (e.g. sample 22) use cell shading and
    # must NOT have body text forced to white.
    _has_full_page_bg = (
        doc.layout.column_split_x is None
        and _layout_header_bg
        and _is_dark_hex(_layout_header_bg)
        and any(
            getattr(_img, "category", None) == "full_page_bg"
            for _img in (getattr(doc, "page_images", None) or [])
        )
    )
    if _has_full_page_bg:
        for sec in doc.sections:
            for _pm in [sec.heading, *sec.body_paras]:
                _pp = _pm.paragraph_profile
                if _pp and _pp.text_color is None:
                    _pp.text_color = "ffffff"
            for _role in sec.roles:
                for _pm in [_role.header, *_role.header_extra, *_role.meta_lines, *_role.bullets]:
                    _pp = _pm.paragraph_profile
                    if _pp and _pp.text_color is None:
                        _pp.text_color = "ffffff"

    # Contrast diagnostics: log any paragraph where text and background produce
    # poor contrast (score < 50 out of 255).  Pure informational — no correction.
    import logging as _logging
    _clog = _logging.getLogger("tailor.contrast")
    _default_fg = "000000"
    for _pm in [*doc.header_paras, *doc.all_paras]:
        _pp = _pm.paragraph_profile
        if _pp is None:
            continue
        _fg = _pp.text_color or _default_fg
        _bg = _pp.background_color or _layout_header_bg or ""
        if not _bg:
            continue
        _score = _contrast_score(_fg, _bg)
        if _score < 50:
            _clog.debug(
                "LOW_CONTRAST para=%r TEXT_COLOR=#%s BG_COLOR=#%s CONTRAST=%.0f",
                (_pm.text or "")[:40],
                _fg,
                _bg,
                _score,
            )


def _estimate_col_section_height(
    sec: "ResumeSection",
    col_width_pt: float,
    default_font_size_pt: float = 10.0,
) -> float:
    """Rough height estimate for *sec* rendered in a column *col_width_pt* wide.

    Uses a simple character-count wrapping model: chars_per_line ≈ col_width /
    (font_size × 0.55).  Each wrapped line costs font_size × 1.3 pt.
    """
    import math as _math
    total = 0.0
    for pm in [sec.heading, *sec.body_paras]:
        txt = pm.text or ""
        if not txt.strip():
            continue
        pp = pm.paragraph_profile
        fs = (pp.font_size_pt if pp and pp.font_size_pt else default_font_size_pt) or default_font_size_pt
        sp = pp.space_before_pt if pp else 0.0
        chars_per_line = max(1.0, col_width_pt / (fs * 0.55))
        n_lines = _math.ceil(len(txt) / chars_per_line)
        total += sp + fs * 1.3 * max(1, n_lines)
    return total


def _sidebar_overflow_check(
    sec: "ResumeSection",
    col_width_pt: float,
    default_font_size_pt: float = 10.0,
    max_wrap_lines: int = 3,
) -> bool:
    """Return True if any body_para of *sec* wraps more than *max_wrap_lines*.

    Used to detect skills sections that are too verbose for a narrow sidebar.
    A skills item wrapping more than max_wrap_lines lines in the given column
    width is a sign of a content/layout mismatch that warrants moving the
    section to the main content (right) column.
    """
    import math as _math
    for bp in sec.body_paras:
        txt = bp.text or ""
        if not txt.strip():
            continue
        pp = bp.paragraph_profile
        fs = (pp.font_size_pt if pp and pp.font_size_pt else default_font_size_pt) or default_font_size_pt
        chars_per_line = max(1.0, col_width_pt / (fs * 0.55))
        n_lines = _math.ceil(len(txt) / chars_per_line)
        if n_lines > max_wrap_lines:
            return True
    return False


def _fix_extra_left_sections(template_ir: ResumeDocument, updated: ResumeDocument) -> None:
    """Reassign extra LLM sections from left column to right column.

    When apply_tailored creates sections not present in the template (e.g. a
    Professional Summary for a template that has none), it uses the first
    template section as an archetype.  For sidebar-layout templates the first
    section is in the left column, so all new section content inherits
    column_id='left' and left-column indents — placing it inside the narrow
    sidebar instead of the main content area.

    This function moves any section whose heading has column_id='left' but
    whose normalised title is absent from the template's left-column section
    titles into the right column, resetting indents to match the template's
    first right-column section.
    """
    if template_ir.layout.column_split_x is None:
        return

    def _norm(s: str) -> str:
        return s.lower().strip()

    template_left_titles = {
        _norm(sec.title)
        for sec in template_ir.sections
        if sec.heading.paragraph_profile
        and sec.heading.paragraph_profile.column_id == "left"
    }
    # Also keep sections that were originally left-column by section_id even
    # when apply_tailored changed the heading title (e.g. "Skill" → "Technical
    # Skills").  Without this, _fix_extra_left_sections would move the updated
    # left-column section to the right because its new title is not in
    # template_left_titles.
    template_left_section_ids = {
        sec.section_id
        for sec in template_ir.sections
        if sec.heading.paragraph_profile
        and sec.heading.paragraph_profile.column_id == "left"
        and sec.section_id
    }

    # Reference indents from the template's first right-column section.
    right_heading_indent = 0.0
    right_body_indent = 0.0
    for sec in template_ir.sections:
        h_pp = sec.heading.paragraph_profile
        if h_pp and h_pp.column_id == "right":
            right_heading_indent = h_pp.indent_left_pt
            for bp in sec.body_paras:
                if bp.paragraph_profile:
                    right_body_indent = bp.paragraph_profile.indent_left_pt
                    break
            if right_body_indent == 0.0 and sec.roles:
                rpp = sec.roles[0].header.paragraph_profile
                if rpp:
                    right_body_indent = rpp.indent_left_pt
            break

    def _move(pm, indent: float) -> None:
        pp = pm.paragraph_profile
        if pp is not None and pp.column_id == "left":
            pp.column_id = "right"
            pp.indent_left_pt = indent

    # Semantic types that belong in the sidebar (left column) are only kept
    # there when the template ITSELF already has sidebar-type (non-main-content)
    # sections in the left column.  If the left column holds main content
    # (experience, education) rather than a sidebar, skills-type extras are
    # moved to the right column just like other unmatched extras.
    _template_has_left_sidebar = any(
        sec.semantic_type in ("skills", "other", "certifications", "languages")
        for sec in template_ir.sections
        if sec.heading.paragraph_profile
        and sec.heading.paragraph_profile.column_id == "left"
    )
    _SIDEBAR_SEMANTIC_TYPES = (
        frozenset({"skills", "certifications", "languages"})
        if _template_has_left_sidebar
        else frozenset()
    )

    # Column widths for capacity estimation.
    left_col_width_pt: float = template_ir.layout.column_split_x or 0.0
    default_fs_pt: float = template_ir.layout.default_font_size_pt or 10.0

    for sec in updated.sections:
        h_pp = sec.heading.paragraph_profile
        if not (h_pp and h_pp.column_id == "left"):
            continue
        if _norm(sec.title) in template_left_titles:
            continue
        if sec.section_id and sec.section_id in template_left_section_ids:
            continue  # originally a left-column section — keep it there
        if sec.semantic_type in _SIDEBAR_SEMANTIC_TYPES:
            # Capacity guard: if any skill item wraps too many lines in the
            # narrow sidebar, move the section to the right column.
            if left_col_width_pt > 0.0:
                overflows = _sidebar_overflow_check(
                    sec, left_col_width_pt, default_fs_pt, max_wrap_lines=3
                )
                sec_h = _estimate_col_section_height(sec, left_col_width_pt, default_fs_pt)
                if overflows:
                    log.debug(
                        "SIDEBAR_CAPACITY: section=%r target=right_column "
                        "col_width=%.0fpt sec_height_est=%.0fpt "
                        "fallback=overflow_too_verbose",
                        sec.title, left_col_width_pt, sec_h,
                    )
                    # Fall through to _move() calls below.
                else:
                    log.debug(
                        "SIDEBAR_CAPACITY: section=%r target=left_sidebar "
                        "col_width=%.0fpt sec_height_est=%.0fpt fallback=none",
                        sec.title, left_col_width_pt, sec_h,
                    )
                    continue  # fits without excessive wrapping — keep in sidebar
            else:
                continue  # no column-width info — keep in sidebar
        _move(sec.heading, right_heading_indent)
        for bp in sec.body_paras:
            _move(bp, right_body_indent)
        for role in sec.roles:
            _move(role.header, right_body_indent)
            for pm in list(role.header_extra) + role.meta_lines + role.bullets:
                _move(pm, right_body_indent)


def _inject_llm_summary_into_header(doc: ResumeDocument) -> None:
    """Promote LLM-injected Professional Summary into the merged header area.

    Templates like sample 18/19 have a full-width header (name, title, contact,
    summary) above the two-column body.  pdf_parser places the original summary
    lines in header_paras.  apply_tailored then injects the LLM's "Professional
    Summary" as a left-column section (archetype = first left-column section).

    This function:
    - Identifies original template summary lines in header_paras using a
      heuristic: long descriptive sentences that are NOT contact info (email,
      phone, url, address digits, license labels, all-caps short headers).
    - Removes those lines and adds the LLM summary body (col_id=None) so the
      renderer places it above the two-column table.
    - Removes the injected section so its heading is not rendered as a banner.

    Only runs for two-column PDF docs that have a LLM-injected summary section
    AND at least one original summary line in header_paras.
    """
    import re

    # Match by semantic_type first so section titles like "GENERAL INFO" that
    # carry semantic_type="summary" are found even when not in SUMMARY_TITLES.
    _SUMMARY_TITLES = frozenset({"professional summary", "summary", "profile", "objective"})
    summary_idx: int | None = None
    for i, sec in enumerate(doc.sections):
        is_summary = (
            sec.semantic_type == "summary"
            or sec.title.lower().strip() in _SUMMARY_TITLES
        )
        # Only inject LLM-extra sections (no section_id).  Original template
        # sections (section_id set) already occupy their correct body position
        # and must not be promoted into the header band.
        if is_summary and sec.body_paras and not sec.section_id:
            summary_idx = i
            break
    if summary_idx is None:
        return

    def _is_original_summary_line(text: str) -> bool:
        """Return True if this header_para looks like a template summary line.

        Rejects contact info (email, phone digits, url, address numbers,
        license-label lines) and very short lines — those should stay in the
        header.  Long descriptive sentences about the candidate's experience
        are treated as the original summary that the LLM should replace.
        """
        t = text.strip()
        if len(t) < 25:
            return False
        if "@" in t:                                          # email address
            return False
        if re.match(r"^\d", t):                               # street address (house number)
            return False
        if re.search(r"\d[\d\s.()\-]{5,}", t):               # phone-like digit run
            return False
        if re.search(r"\b\d{4}\b", t):                       # 4-digit year/zip/id
            return False
        if any(k in t.lower() for k in ("linkedin", "http", "www.", ".com", ".net", ".org")):
            return False
        if re.match(r"[A-Z][A-Z\s]+NO\.?\s", t):             # "LICENSE NO." style label
            return False
        if re.match(r"^[A-Z\s]+$", t) and len(t) < 40:      # short all-caps heading
            return False
        # Placeholder address field: "Address - City - State - Zip Code"
        if re.search(r"\baddress\b", t, re.IGNORECASE):
            return False
        # Decorative separator lines (mostly non-alphabetic characters)
        alpha_ratio = sum(1 for c in t if c.isalpha()) / max(len(t), 1)
        if alpha_ratio < 0.3:
            return False
        return True

    # Build column-aware summary index sets.  For sidebar layouts the original
    # summary text lives in the left column; for merged-header layouts it lives
    # in the right column (below the candidate name).  Prefer the left-column
    # match so that sidebar templates (e.g. sample 25) inject the LLM summary
    # into the sidebar and clean up old template placeholder text there, rather
    # than mixing left and right columns and producing an ambiguous target_col.

    # For the LEFT column use CONTIGUOUS block detection: find the first run of
    # consecutive left-col lines that look like summary prose and stop at the
    # first gap.  Scanning all left-col lines would misidentify role bullets as
    # summary text when the PDF parser places experience sections in header_paras
    # alongside the summary (e.g. templates where the whole left column is parsed
    # as a header region).  Contiguous detection limits the match to the actual
    # profile paragraph at the start of the left column, not scattered bullets.
    _left_col_idxs = [
        j for j, hp in enumerate(doc.header_paras)
        if hp.paragraph_profile and hp.paragraph_profile.column_id == "left"
    ]
    _sum_left: set[int] = set()
    _in_block = False
    for _j in _left_col_idxs:
        _hp = doc.header_paras[_j]
        if _is_original_summary_line(_hp.text):
            _sum_left.add(_j)
            _in_block = True
        elif _in_block:
            break  # first non-summary line after block started → stop

    _sum_right = {
        j for j, hp in enumerate(doc.header_paras)
        if hp.paragraph_profile and hp.paragraph_profile.column_id == "right"
        and _is_original_summary_line(hp.text)
    }
    # Also detect full-width (col=None) original summary lines that appear in
    # templates where the header is above the two-column body or single-column.
    _sum_none = {
        j for j, hp in enumerate(doc.header_paras)
        if hp.paragraph_profile and hp.paragraph_profile.column_id is None
        and _is_original_summary_line(hp.text)
    }

    if _sum_left:
        summary_indices: set[int] = _sum_left
        _target_col: "str | None" = "left"
        log.debug(
            "SUMMARY_ANCHOR_SELECTED: col=left summary_lines=%d "
            "rejected=[right:%d, none:%d]",
            len(_sum_left), len(_sum_right), len(_sum_none),
        )
    elif _sum_right:
        summary_indices = _sum_right
        _target_col = "right"
        log.debug(
            "SUMMARY_ANCHOR_SELECTED: col=right summary_lines=%d "
            "rejected=[left:0, none:%d]",
            len(_sum_right), len(_sum_none),
        )
    elif _sum_none:
        summary_indices = _sum_none
        _target_col = None  # full-width above table or single-column
        log.debug(
            "SUMMARY_ANCHOR_SELECTED: col=None summary_lines=%d "
            "rejected=[left:0, right:0]",
            len(_sum_none),
        )
    else:
        summary_indices = set()
        _target_col = None  # determined below
        log.debug(
            "SUMMARY_ANCHOR_SELECTED: no-match — will append to header "
            "using existing-col heuristic",
        )

    summary_sec = doc.sections[summary_idx]

    if not summary_indices:
        if doc.layout.column_split_x is None:
            # Single-col PDF with no original summary placeholder.
            # Inject the LLM summary into header_paras BEFORE the first
            # contact-like para (email/phone/LinkedIn) so it renders above
            # the contact row rather than as a body section below it.
            _contact_start: "int | None" = None
            for _ci, _hp in enumerate(doc.header_paras):
                _t = _hp.text.strip()
                if (
                    "@" in _t
                    or re.search(r"\d[\d\s.()\-]{3,}", _t)
                    or any(k in _t.lower() for k in ("linkedin", "http", "www."))
                ):
                    _contact_start = _ci
                    break
            if _contact_start is None:
                return  # no contacts; keep summary as body section
            for bp in summary_sec.body_paras:
                if bp.paragraph_profile:
                    bp.paragraph_profile.column_id = None
                    bp.paragraph_profile.bold = False
            doc.header_paras = (
                list(doc.header_paras[:_contact_start])
                + list(summary_sec.body_paras)
                + list(doc.header_paras[_contact_start:])
            )
            doc.sections = [s for i, s in enumerate(doc.sections) if i != summary_idx]
        else:
            # Two-column: no pre-existing summary → append LLM summary BELOW the
            # name/title block so it renders above the two-column table.
            if not doc.header_paras:
                return
            # Inherit the column from existing header content so the summary lands
            # in the right cell when the name/title are in the right column (e.g.
            # sidebar templates where name is right-aligned, like sample 2 & 3),
            # or above the table when the header is truly full-width (like sample 14).
            # Exclude dark-background paras: those render in above_paras (the merged
            # header row) regardless of their column_id, so inheriting their column
            # would misplace the summary in a body cell instead of the header band.
            _existing_cols = [
                hp.paragraph_profile.column_id
                for hp in doc.header_paras
                if hp.paragraph_profile and hp.paragraph_profile.column_id in ("left", "right")
            ]
            if "right" in _existing_cols:
                _target_col = "right"
            elif "left" in _existing_cols:
                _target_col = "left"
            else:
                _target_col = None  # place above the two-column table

            log.debug(
                "SUMMARY_ANCHOR_SELECTED: no-match append col=%r "
                "existing_col_counts=left:%d right:%d",
                _target_col,
                _existing_cols.count("left"),
                _existing_cols.count("right"),
            )
            for bp in summary_sec.body_paras:
                if bp.paragraph_profile:
                    bp.paragraph_profile.column_id = _target_col
                    bp.paragraph_profile.bold = False
                    if _target_col == "right":
                        bp.paragraph_profile.indent_left_pt = 0.0
            doc.header_paras = list(doc.header_paras) + list(summary_sec.body_paras)
            doc.sections = [s for i, s in enumerate(doc.sections) if i != summary_idx]
    else:

        # Lift LLM summary body paragraphs into the header area.
        # When placing in the right column, normalise indent_left_pt to 0 so the
        # summary starts flush with the right-column content below it (matching the
        # indentation of WORK EXPERIENCE body text) rather than inheriting a deeper
        # indent from the heading archetype used to clone the body paragraphs.
        for bp in summary_sec.body_paras:
            if bp.paragraph_profile:
                bp.paragraph_profile.column_id = _target_col
                bp.paragraph_profile.bold = False  # summary text is never bold
                if _target_col == "right":
                    # Flush with the right-column content and centre-align to
                    # match the typical template style for summary paragraphs.
                    bp.paragraph_profile.indent_left_pt = 0.0
                    bp.paragraph_profile.alignment = "center"

        if _target_col == "left":
            # Sidebar layout: replace the original summary lines with the LLM
            # summary IN PLACE (at the same position), so the summary still
            # appears near the top of the left column rather than at the end.
            # Only items in summary_indices are removed; all other header content
            # — contact labels, section headings, role content placed in
            # header_paras by the PDF parser — is preserved.
            _first_sum_pos = min(summary_indices)
            # Count how many non-summary items fall before the first summary line.
            _n_before = sum(
                1 for j in range(_first_sum_pos)
                if j not in summary_indices
            )
            _kept_hp = [
                hp for j, hp in enumerate(doc.header_paras)
                if j not in summary_indices
            ]
            # Splice the LLM summary body_paras at the original summary position.
            _with_summary = (
                _kept_hp[:_n_before]
                + list(summary_sec.body_paras)
                + _kept_hp[_n_before:]
            )
            log.debug(
                "SUMMARY_ANCHOR_SELECTED: col=left injection summary_lines=%d "
                "preserved_hp=%d llm_body_paras=%d insert_at=%d",
                len(summary_indices), len(_kept_hp),
                len(summary_sec.body_paras), _n_before,
            )
            doc.header_paras = _with_summary
            doc.sections = [s for i, s in enumerate(doc.sections) if i != summary_idx]
        elif _target_col == "right":
            # Right-column injection.
            # After removing the matched summary lines, also drop any remaining
            # col=right original items that are very short and look like leftover
            # sentence fragments from the template summary (e.g. "experiences.").
            # Keep: the first non-empty col=right item (the candidate name) and
            # any item that is col=None (above-table) or LLM-generated (para_id='').
            _first_right_kept = False
            kept: list = []
            _kept_orig_idx: list[int] = []
            for j, hp in enumerate(doc.header_paras):
                if j in summary_indices:
                    continue
                pp = hp.paragraph_profile
                col = pp.column_id if pp else None
                if col == "right" and hp.para_id:
                    _t = hp.text.strip()
                    _is_contact_item = (
                        "@" in _t
                        or re.search(r"\d[\d\s.()\-]{5,}", _t)
                        or any(k in _t.lower() for k in ("linkedin", "http", "www."))
                    )
                    if not _first_right_kept and _t:
                        _first_right_kept = True
                        kept.append(hp)
                        _kept_orig_idx.append(j)
                    elif len(_t) >= 25 or _is_contact_item:
                        kept.append(hp)
                        _kept_orig_idx.append(j)
                    # else: short col=right original fragment — drop (leftover)
                else:
                    kept.append(hp)
                    _kept_orig_idx.append(j)
            _first_sum_pos = min(summary_indices)
            _n_before = sum(1 for idx in _kept_orig_idx if idx < _first_sum_pos)
            doc.header_paras = (
                kept[:_n_before]
                + list(summary_sec.body_paras)
                + kept[_n_before:]
            )
            doc.sections = [s for i, s in enumerate(doc.sections) if i != summary_idx]
        else:
            # _target_col is None: full-width header above the two-column body
            # (samples 18, 38) or single-column template (sample 6).
            # Splice the LLM summary IN PLACE at the position of the first removed
            # original summary line so it appears before contact info / other header
            # items that follow the original placeholder — not appended at the end.
            _first_sum_pos = min(summary_indices)
            _n_before = sum(
                1 for j in range(_first_sum_pos)
                if j not in summary_indices
            )
            _kept_hp = [hp for j, hp in enumerate(doc.header_paras) if j not in summary_indices]
            doc.header_paras = (
                _kept_hp[:_n_before]
                + list(summary_sec.body_paras)
                + _kept_hp[_n_before:]
            )
            doc.sections = [s for i, s in enumerate(doc.sections) if i != summary_idx]

    # Rebuild all_paras so the renderer sees the updated structure.
    from tailor.compiler.models import ParaModel
    new_all: list[ParaModel] = list(doc.header_paras)
    for sec in doc.sections:
        if sec.section_id:  # only emit heading for template-origin sections
            new_all.append(sec.heading)
        new_all.extend(sec.body_paras)
        for role in sec.roles:
            new_all.append(role.header)
            new_all.extend(role.header_extra)
            new_all.extend(role.meta_lines)
            new_all.extend(role.bullets)

    def _col_order(pm) -> int:
        col = pm.paragraph_profile.column_id if pm.paragraph_profile else None
        # left < right < None so LLM-injected None-column bullets don't
        # displace right-column template paras (role headers) before them.
        return 0 if col == "left" else (1 if col == "right" else 2)

    new_all.sort(key=_col_order)
    doc.all_paras = new_all


def _remove_orphan_subsections(doc: ResumeDocument) -> None:
    """Clean up PDF-parser sub-entry sections misclassified as top-level sections.

    The PDF parser classifies bold role/affiliation headings (e.g. "Back-End
    Developer", "Yellow Tree Organization") as section headings, creating orphan
    sections separate from their parent (WORK EXPERIENCE, AFFILIATIONS).

    Identification heuristic — a section is an orphan when:
    - Its title is NOT predominantly upper-case (ratio < 0.70).
    - At least one body_para is bold (original template sub-entries have bold
      company/date lines; LLM-injected sections do not).
    - Its column contains at least one ALL-CAPS category section.

    Treatment by column:
    - LEFT-column orphans (experience sub-entries such as "Back-End Developer"):
      removed.  The LLM-injected roles in WORK EXPERIENCE already carry the
      correct content.
    - RIGHT-column orphans (affiliation/reference sub-entries such as "Yellow
      Tree Organization"): absorbed into the LAST ALL-CAPS right-column section
      (typically AFFILIATIONS).  Their bold org-name headings are preserved as
      body_paras, restoring the original formatting and replacing the LLM-
      overwritten body content with the original template entries.

    Additionally:
    - For sections with roles, all body_paras are cleared (original role-header
      lines and bullets already encoded in role objects cause double-rendering).
      This runs for ALL PDF docs (single- and two-column) to prevent duplication
      in experience sections where the updater preserves orig.body_paras verbatim.
    - Stale cloned meta_lines are cleared for pipe-format role headers (company
      and dates are already in the header; the meta_line copy is redundant).
    """
    # Phase 2 Priority 2: clear body_paras for any PDF section that has roles.
    # _update_experience_section returns body_paras=orig.body_paras in non-layout-
    # bound mode (all PDF paths), so original role text duplicates the LLM roles.
    # Run unconditionally before the two-column guard so single-column PDFs benefit.
    _body_cleared = False
    for sec in doc.sections:
        if sec.roles and sec.body_paras:
            sec.body_paras = []
            _body_cleared = True
            for role in sec.roles:
                if role.header.text and "|" in role.header.text:
                    # Clear only meta_lines whose text is already present in the
                    # pipe-format header (stale/redundant duplicates like a date
                    # segment that the PDF parser extracted both as part of the
                    # header and as a separate paragraph).  Keep meta_lines that
                    # carry new content absent from the header, e.g. a date line
                    # injected from the LLM output when the template had none.
                    h_lower = role.header.text.lower()
                    role.meta_lines = [
                        m for m in role.meta_lines
                        if m.text.strip() and m.text.strip().lower() not in h_lower
                    ]

    if doc.layout.column_split_x is None:
        if _body_cleared:
            from tailor.compiler.models import ParaModel as _PM
            new_all: "list[_PM]" = list(doc.header_paras)
            for sec in doc.sections:
                if sec.section_id:  # only emit heading for template-origin sections
                    new_all.append(sec.heading)
                new_all.extend(sec.body_paras)
                for role in sec.roles:
                    new_all.append(role.header)
                    new_all.extend(role.header_extra)
                    new_all.extend(role.meta_lines)
                    new_all.extend(role.bullets)
            doc.all_paras = new_all
        return

    def _is_category_heading(title: str) -> bool:
        t = title.strip()
        if not t:
            return True
        alpha = [c for c in t if c.isalpha()]
        if not alpha:
            return True
        return sum(1 for c in alpha if c.isupper()) / len(alpha) >= 0.70

    def _col_of(sec) -> "str | None":
        pp = sec.heading.paragraph_profile
        return pp.column_id if pp else None

    # Which columns have at least one ALL-CAPS category section?
    cols_with_category: "set[str | None]" = {
        _col_of(s) for s in doc.sections if _is_category_heading(s.title)
    }

    def _is_orphan(sec) -> bool:
        if _is_category_heading(sec.title):
            return False
        if _col_of(sec) not in cols_with_category:
            return False
        # Only remove if at least one body_para is bold — template sub-entries
        # have bold company/date lines; LLM-injected sections do not.
        return any(
            bp.paragraph_profile and bp.paragraph_profile.bold
            for bp in sec.body_paras
        )

    left_orphan_idxs = {
        i for i, s in enumerate(doc.sections)
        if _is_orphan(s) and _col_of(s) == "left"
    }
    right_orphan_idxs = {
        i for i, s in enumerate(doc.sections)
        if _is_orphan(s) and _col_of(s) == "right"
    }
    orphan_idxs = left_orphan_idxs | right_orphan_idxs

    if not orphan_idxs:
        if _body_cleared:
            # Rebuild all_paras to reflect the cleared body_paras.
            from tailor.compiler.models import ParaModel as _PM
            _seen_ids: "set[int]" = set()
            new_all: "list[_PM]" = []
            for pm in doc.header_paras:
                if id(pm) not in _seen_ids:
                    _seen_ids.add(id(pm))
                    new_all.append(pm)
            for sec in doc.sections:
                for pm in ([sec.heading] if sec.section_id else []) + sec.body_paras:
                    if id(pm) not in _seen_ids:
                        _seen_ids.add(id(pm))
                        new_all.append(pm)
                for role in sec.roles:
                    for pm in [role.header, *role.header_extra, *role.meta_lines, *role.bullets]:
                        if id(pm) not in _seen_ids:
                            _seen_ids.add(id(pm))
                            new_all.append(pm)

            def _col_ord(pm: "_PM") -> int:
                col = pm.paragraph_profile.column_id if pm.paragraph_profile else None
                return 0 if col == "left" else (1 if col == "right" else 2)

            new_all.sort(key=_col_ord)
            doc.all_paras = new_all
        return

    # Right-column orphans are affiliation/reference sub-entries with bold
    # org-name headings (e.g. "Yellow Tree Organization").  Rather than
    # discarding them, absorb them into the LAST ALL-CAPS right-column section
    # (typically AFFILIATIONS), restoring the bold org-name headers and the
    # original template content instead of the LLM-overwritten version.
    if right_orphan_idxs:
        right_cat_secs = [
            (i, s) for i, s in enumerate(doc.sections)
            if _col_of(s) == "right"
            and _is_category_heading(s.title)
            and i not in orphan_idxs
        ]
        if right_cat_secs:
            _, parent_sec = right_cat_secs[-1]   # last ALL-CAPS right section
            absorbed: list = []
            for i in sorted(right_orphan_idxs):
                orphan = doc.sections[i]
                absorbed.append(orphan.heading)  # bold org-name heading
                absorbed.extend(orphan.body_paras)
            # Replace LLM-injected content with the original template sub-entries.
            parent_sec.body_paras = absorbed

    doc.sections = [s for i, s in enumerate(doc.sections) if i not in orphan_idxs]

    # Rebuild all_paras to reflect removed sections and cleared content.
    # Deduplicate by Python id to guard against role objects sharing the same
    # PM instance as their header (can occur when _rebuild_roles_from_classification
    # maps two cls_roles to the same para_id in body_paras).
    from tailor.compiler.models import ParaModel
    _seen_pm_ids: set[int] = set()
    new_all: list[ParaModel] = []
    for pm in doc.header_paras:
        if id(pm) not in _seen_pm_ids:
            _seen_pm_ids.add(id(pm))
            new_all.append(pm)
    for sec in doc.sections:
        for pm in ([sec.heading] if sec.section_id else []) + sec.body_paras:
            if id(pm) not in _seen_pm_ids:
                _seen_pm_ids.add(id(pm))
                new_all.append(pm)
        for role in sec.roles:
            for pm in [role.header, *role.header_extra, *role.meta_lines, *role.bullets]:
                if id(pm) not in _seen_pm_ids:
                    _seen_pm_ids.add(id(pm))
                    new_all.append(pm)

    def _col_order(pm: ParaModel) -> int:
        col = pm.paragraph_profile.column_id if pm.paragraph_profile else None
        return 0 if col == "left" else (1 if col == "right" else 2)

    new_all.sort(key=_col_order)
    doc.all_paras = new_all


_CONTACT_FOOTER_RE = re.compile(
    r"[@]|\d{7,}|https?://|www\.", re.IGNORECASE
)


def _strip_template_footer_bullets(template_ir: ResumeDocument) -> None:
    """Remove contact/footer items that ended up as role bullets in template IR.

    Single-page PDFs don't trigger the header/footer deduplication pass, so
    phone numbers, emails, and addresses at the page bottom can land inside the
    last role's bullet list.  Keeping them pollutes bullet archetypes for the
    LLM-generated content (wrong size, indent, and italic).
    """
    for sec in template_ir.sections:
        for role in sec.roles:
            cleaned = [b for b in role.bullets if not _CONTACT_FOOTER_RE.search(b.text)]
            if len(cleaned) < len(role.bullets):
                role.bullets = cleaned


def _normalize_bullet_styles(doc: ResumeDocument) -> None:
    """Make bullet font size and italic consistent within each section.

    For PDF-sourced documents, bullets may have mixed styling depending on
    which template paragraph was used as the clone archetype:
    - Roles with original bullets: bullets inherit the template bullet's size/italic.
    - Roles with NO original bullets: bullets inherit the role-header size (larger)
      and non-italic, giving them a visually inconsistent appearance.

    Fix: per-section, compute the canonical bullet size (mode of sizes ≤ document
    default × 1.1) and canonical italic (majority vote among normally-sized bullets),
    then apply to all bullets in that section.
    """
    if doc.source_kind != "pdf":
        return
    default_size = (doc.layout.default_font_size_pt if doc.layout else None) or 11.0
    _size_ceil = default_size * 1.1

    from collections import Counter

    for sec in doc.sections:
        all_bullets = [b for role in sec.roles for b in role.bullets if b.paragraph_profile]
        if not all_bullets:
            continue

        # Canonical size: most common size among normally-sized bullets.
        normal_sizes = [
            b.paragraph_profile.font_size_pt for b in all_bullets
            if b.paragraph_profile.font_size_pt and b.paragraph_profile.font_size_pt <= _size_ceil
        ]
        canonical_size = (
            Counter(normal_sizes).most_common(1)[0][0] if normal_sizes else default_size
        )

        # Canonical italic: majority vote from normally-sized bullets.
        normal_italics = [
            b.paragraph_profile.italic for b in all_bullets
            if b.paragraph_profile.font_size_pt and b.paragraph_profile.font_size_pt <= _size_ceil
        ]
        canonical_italic = (
            bool(sum(normal_italics) > len(normal_italics) / 2) if normal_italics else False
        )

        for b in all_bullets:
            pp = b.paragraph_profile
            if pp is None:
                continue
            if pp.font_size_pt and pp.font_size_pt > _size_ceil:
                pp.font_size_pt = canonical_size
            pp.italic = canonical_italic

        # Per-role bullet indent normalization: align each role's bullets to
        # that role's own header indent.  Template roles may have bullets at
        # different x-positions in the source PDF (e.g. one role at 27 pt,
        # another at 43 pt), causing visual inconsistency after cloning.
        for role in sec.roles:
            header_pp = role.header.paragraph_profile
            if header_pp is None:
                continue
            target_indent = header_pp.indent_left_pt
            for b in role.bullets:
                bpp = b.paragraph_profile
                if bpp is not None and abs(bpp.indent_left_pt - target_indent) > 2.0:
                    bpp.indent_left_pt = target_indent


def _apply_heading_case_convention(doc: ResumeDocument) -> None:
    """Apply the template's section-heading capitalisation style to LLM-injected sections.

    For two-column PDF layouts, the convention is determined from the left-column
    (template) sections and applied only to right-column (LLM-injected) sections.
    This prevents verbatim template sub-entries (e.g. 'Samira Hadid' in REFERENCES)
    from being incorrectly uppercased while still normalising extra LLM sections
    ('Technical Skills' → 'TECHNICAL SKILLS', 'Additional' → 'ADDITIONAL').
    """
    if doc.source_kind != "pdf":
        return
    if doc.layout.column_split_x is None:
        return  # only meaningful for two-column PDF layouts

    def _col(sec) -> "str | None":
        pp = sec.heading.paragraph_profile
        return pp.column_id if pp else None

    # Determine convention from left-column (template) section headings.
    left_titles = [s.title.strip() for s in doc.sections if _col(s) == "left" and s.title.strip()]
    if not left_titles:
        return

    all_caps = sum(1 for t in left_titles if t == t.upper())
    if all_caps / len(left_titles) < 0.5:
        return

    # Apply ONLY to right-column (LLM-injected extra) sections.
    for sec in doc.sections:
        if _col(sec) != "right":
            continue
        t = sec.title.strip()
        if t and t != t.upper():
            sec.title = t.upper()
            sec.heading = sec.heading.with_text(t.upper())


def _apply_role_header_case_convention(
    template_ir: ResumeDocument, doc: ResumeDocument
) -> None:
    """Apply the template's role-header capitalisation to LLM-updated role entries.

    Detects whether the original template uses ALL CAPS for role headers
    (e.g. "RESTAURANT MANAGER | COMPANY | DATE") and if so, uppercases the
    LLM-provided role header text.  This reproduces the visual style of
    templates like sample 8 (May Riley) where every role title is in ALL CAPS.

    Only applies to PDF-sourced documents.  Looks at the ORIGINAL template's
    role headers to detect the convention (updated headers may already be mixed
    case due to the LLM output).
    """
    if doc.source_kind != "pdf":
        return

    # Collect original template role header texts (before LLM updates).
    orig_role_headers: list[str] = [
        role.header.text.strip()
        for sec in template_ir.sections
        if sec.semantic_type == "experience"
        for role in sec.roles
        if role.header.text.strip()
    ]
    if not orig_role_headers:
        return

    # Check if ALL CAPS is the predominant convention.
    all_caps_count = sum(
        1 for t in orig_role_headers
        if t and t.replace("|", "").replace(" ", "").isupper() and any(c.isalpha() for c in t)
    )
    if all_caps_count < len(orig_role_headers) * 0.6:
        return  # not predominantly ALL CAPS

    # Apply ALL CAPS to updated role headers.
    # Mutate .text in-place so the same ParaModel object referenced in all_paras
    # reflects the change (with_text() creates a new object that all_paras won't see).
    for sec in doc.sections:
        if sec.semantic_type != "experience":
            continue
        for role in sec.roles:
            t = role.header.text.strip()
            if t and t != t.upper():
                role.header.text = t.upper()


def _inject_skills_into_section_body(doc: ResumeDocument) -> None:
    """Replace a skills sub-block inside a section's body_paras with LLM skills.

    Some templates embed a "SKILLS & ABILITIES" sub-section inside another
    section's body (e.g. within a CONTACT section).  The PDF parser cannot split
    it off as a standalone section because there is no clear section break, so the
    skills content lands in the parent section's body_paras.

    When apply_tailored creates a separate extra "Technical Skills" section because
    there is no top-level skills section to match, the result is a redundant heading
    ("TECHNICAL SKILLS") appearing in the rendered output AND the original SKILLS &
    ABILITIES content remaining unchanged in the parent section body.

    This function detects that pattern and:
    1. Finds a body section with a skills-like sub-heading inside its body_paras.
    2. Finds the extra skills section added by the LLM.
    3. Replaces the original skills bullets with the LLM skill lines.
    4. Removes the extra skills section so its heading doesn't render separately.
    """
    if doc.layout.column_split_x is None:
        return

    # Find the extra skills section (has section_id absent from any template
    # section, meaning it's a new/extra section without an original counterpart).
    extra_skills: "ResumeSection | None" = None
    extra_skills_idx: int | None = None
    for i, sec in enumerate(doc.sections):
        if sec.semantic_type == "skills" and not sec.section_id:
            extra_skills = sec
            extra_skills_idx = i
            break
    if extra_skills is None:
        return

    # Find a parent section whose body_paras contain a skills sub-heading.
    # "proficien" handles "Proficiency" / "Proficiencies" headings.
    _SKILL_KEYWORDS = ("skill", "abilit", "competenc", "expertise", "proficien")
    parent_sec = None
    skill_start_idx: int | None = None
    for sec in doc.sections:
        for j, bp in enumerate(sec.body_paras):
            txt_lower = bp.text.lower()
            if any(k in txt_lower for k in _SKILL_KEYWORDS) and len(bp.text) < 30:
                parent_sec = sec
                skill_start_idx = j
                break
        if parent_sec is not None:
            break

    if parent_sec is None or skill_start_idx is None:
        return

    # Replace body_paras from skill_start_idx onwards with the LLM skill lines.
    # Keep the heading paragraph (the sub-section label like "SKILLS &", "ABILITIES")
    # and any immediately following paragraph that is also part of the heading.
    heading_end = skill_start_idx + 1
    while heading_end < len(parent_sec.body_paras):
        bp = parent_sec.body_paras[heading_end]
        txt = bp.text.strip().lower()
        if any(k in txt for k in _SKILL_KEYWORDS) and len(bp.text) < 15:
            heading_end += 1  # multi-line heading (e.g. "SKILLS &" + "ABILITIES")
        else:
            break

    # Scan for non-skills sub-sections embedded after the skills block (e.g.
    # "Language", "Interests").  Preserve those trailing paragraphs so they are
    # not silently dropped when we replace the skills content.
    _END_MARKERS = (
        "language", "interest", "hobby", "hobbies",
        "reference", "award", "honor", "honour",
    )
    skill_block_end = len(parent_sec.body_paras)
    for j in range(heading_end, len(parent_sec.body_paras)):
        bp_txt = parent_sec.body_paras[j].text.strip()
        if (
            len(bp_txt) < 25
            and any(m in bp_txt.lower() for m in _END_MARKERS)
        ):
            skill_block_end = j
            break

    # Use the first non-heading body_para as clone archetype for the skill lines.
    archetype = (
        parent_sec.body_paras[heading_end]
        if heading_end < len(parent_sec.body_paras)
        else parent_sec.body_paras[skill_start_idx]
    )

    skill_lines = [line for line in extra_skills.body_paras if line.text.strip()]
    new_skill_paras = [
        archetype.clone_as(line.text, "paragraph") for line in skill_lines
    ]

    parent_sec.body_paras = (
        list(parent_sec.body_paras[:heading_end])
        + new_skill_paras
        + list(parent_sec.body_paras[skill_block_end:])
    )

    # Remove the extra skills section so its heading doesn't appear twice.
    doc.sections = [s for i, s in enumerate(doc.sections) if i != extra_skills_idx]


def _classify_section_render_mode(sec, layout) -> str:
    """Classify a template_ir section's render mode from body_para geometry.

    Must be called BEFORE apply_tailored() while paragraph_profile is still set.
    Returns 'PARALLEL_BODY', 'FULL_WIDTH', or 'SINGLE_COLUMN'.
    """
    split_x = layout.column_split_x or 0.0
    has_left = any(
        pm.paragraph_profile and pm.paragraph_profile.column_id == "left"
        for pm in sec.body_paras
    )
    has_right = any(
        pm.paragraph_profile and pm.paragraph_profile.column_id == "right"
        for pm in sec.body_paras
    )
    if has_left and has_right:
        return "PARALLEL_BODY"
    # Full-width: body paras classified as left but their right edge extends past split_x,
    # meaning the content visually spans both columns even though x0 is in the left zone.
    # Use split_x as the threshold (not 0.8*split_x) to avoid misclassifying narrow sidebar
    # content whose right edge lands in the left zone but doesn't cross into the right column.
    if split_x > 0 and has_left and not has_right:
        for pm in sec.body_paras:
            pp = pm.paragraph_profile
            if pp and pp.column_id == "left" and pp.x_pt + pp.width_pt > split_x:
                return "FULL_WIDTH"
    # Sections whose body_paras are unassigned (col=None) but geometrically span
    # the full width (right edge past split_x) are truly full-width — e.g. a
    # PROFESSIONAL SUMMARY block that sits above the two-column body in the PDF.
    # Without this check they fall to SINGLE_COLUMN and the renderer drops their
    # col=None content entirely (parallel mode only collects col=left / col=right).
    if split_x > 0 and not has_left and not has_right:
        for pm in sec.body_paras:
            pp = pm.paragraph_profile
            if (
                pp
                and pp.column_id is None
                and pp.x_pt is not None
                and pp.width_pt is not None
                and pp.x_pt + pp.width_pt > split_x
            ):
                return "FULL_WIDTH"
    return "SINGLE_COLUMN"


def compile_resume_from_pdf(
    pdf_path: str,
    llm_text: "str | list[LlmSection]",
    output_path: str,
    style_template_path: str,
    classification: "ClassificationOutput | None" = None,
) -> ResumeDocument:
    """Parse *pdf_path* directly into IR, apply *llm_text*, render to *output_path*.

    Thin wrapper: ``parse_pdf`` + :func:`compile_resume_from_ir`.  Every
    post-parse stage lives in ``compile_resume_from_ir`` so the CLI, the
    rendering harness and the SaaS path (which loads the IR from the database)
    execute one code path by construction (issue #160).

    *style_template_path* must be a DOCX file used only for page geometry.
    """
    from tailor.compiler.pdf_parser import parse_pdf

    with open(pdf_path, "rb") as f:
        template_ir = parse_pdf(f.read())
    return compile_resume_from_ir(
        template_ir=template_ir,
        llm_text=llm_text,
        output_path=output_path,
        style_template_path=style_template_path,
        classification=classification,
    )
