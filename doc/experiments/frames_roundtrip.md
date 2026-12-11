# Experiment: frame-per-line DOCX for PDF-origin resumes

**Date:** 2026-12-10 · **Branch:** `claude/frame-prototype` (stacked on #192 pdf2docx experiment and #193 pipeline unification) · **Status:** hypothesis confirmed; prototype only, not wired into the product.

## Question

`doc/experiments/pdf2docx_roundtrip.md` ended with: pdf2docx does not test the geometry-preserving hypothesis because it emits a flowing DOCX. Would a DOCX that pins every PDF text line into an absolutely positioned Word frame survive the LibreOffice DOCX→PDF round trip on the 40 golden PDFs?

## Method

`src/tailor/eval/frames_renderer.py` (about 250 lines, python-docx + PyMuPDF, no IR, no tailoring) writes, per PDF page and in paint order:

1. filled vector rectangles (sidebar bands, header bands, rules) as empty frame paragraphs with exact size and paragraph shading, clipped to the enclosing clip paths' scissors; rectangle paths are painted item by item; stroke-only axis-aligned segments become thin rectangles in the stroke colour; tiny curved paths (bullet dots) are painted as their bbox; other curves (icons, rings) are skipped;
2. raster images as frame paragraphs holding the picture;
3. every text line as its own frame paragraph (`w:framePr`, `hRule="exact"`, `wrap="none"`, anchored to the page at the line's x0/y0), one run per span with family, size, bold, italic and colour copied from the PDF. The frame extends to the page edge so a wider substitute font cannot wrap and be clipped.

Pages are separated by hard page breaks so page-anchored frames land on the right page. Reachable only through `python -m tailor.eval run --dir tests/samples/resume/pfd --renderer frames --include-all --run-id <id>` (same evaluator, comparator and thresholds as the two earlier runs). Four iterations were needed; the fixes are in the commit message of `c381bd6`.

## Result

| measure (40 golden PDFs, identity text) | current, unified #160 | pdf2docx | frames |
|---|---|---|---|
| pass (evaluator thresholds) | 17 | 13 | 39 |
| crashes | 0 | 0 | 0 |
| overall score | 0.848 | 0.836 | 0.989 |
| token F1 | 0.949 | 0.961 | 1.000 |
| token recall | 0.932 | 0.943 | 1.000 |
| page-1 pixel similarity | 0.919 | 0.936 | 0.974 |
| page-1 ink ratio (output / source) | 0.946 | 0.637 | 0.986 |
| samples that grew in page count | 9 | 24 | 0 |
| multi-column collapsed to one | 4 | 11 | 0 |

"current" is the unified pipeline after #160 (`compile_resume_from_ir` running every stage), not the stage-less run in the pdf2docx report, so its numbers differ slightly from that document (17/40 vs 18/40; see PR #193 for why).

The one frames failure, sample 36, is a structure score of 0.70: the evaluator counts 90 bullet glyphs in the output against 22 in the source because the per-line frames split bullet lines differently from the source's blocks. Its layout score is 0.90 and page-1 pixel similarity 0.97, so it is an evaluator artefact rather than a visual defect.

### Per sample

| sample | overall cur / frames | F1 cur / frames | pix cur / frames | ink cur / frames | pages cur / frames | cols cur / frames |
|---|---|---|---|---|---|---|
| 1-Leonid_Verman_Resume_Template | 0.98 / 1.00 | 0.99 / 1.00 | 0.92 / 0.97 | 1.34 / 1.00 | 2/2 / 2/2 | 1/1 / 1/1 |
| 2-Leonid_Verman_Resume_2 | 0.82 / 0.98 | 1.00 / 1.00 | 0.80 / 0.96 | 0.78 / 0.99 | 1/2 / 2/2 | 2/2 / 2/2 |
| 3-software-engineer-doc-resume-templat | 0.91 / 1.00 | 0.99 / 1.00 | 0.89 / 0.94 | 1.10 / 0.95 | 1/1 / 1/1 | 1/1 / 1/1 |
| 4-software-engineer-resume | 0.77 / 1.00 | 0.86 / 1.00 | 0.91 / 0.97 | 0.73 / 1.00 | 2/2 / 2/2 | 2/1 / 1/1 |
| 5-Software Development Resume | 0.76 / 0.91 | 0.84 / 1.00 | 0.93 / 0.99 | 1.07 / 1.00 | 2/2 / 2/2 | 1/1 / 2/1 |
| 6-Template1 | 0.86 / 1.00 | 1.00 / 1.00 | 0.95 / 0.99 | 1.01 / 0.93 | 1/1 / 1/1 | 2/2 / 2/2 |
| 7-Template2 | 0.88 / 1.00 | 1.00 / 1.00 | 0.95 / 0.98 | 1.02 / 1.01 | 1/1 / 1/1 | 2/2 / 2/2 |
| 8-Template3 | 0.93 / 1.00 | 1.00 / 1.00 | 0.93 / 0.98 | 1.08 / 1.00 | 1/1 / 1/1 | 1/2 / 2/2 |
| 9-Template4 | 0.62 / 1.00 | 0.50 / 1.00 | 0.94 / 0.99 | 0.80 / 0.90 | 2/3 / 3/3 | 2/2 / 2/2 |
| 10-Template5 | 0.84 / 1.00 | 0.94 / 1.00 | 0.94 / 0.99 | 0.86 / 1.00 | 1/1 / 1/1 | 1/2 / 2/2 |
| 11-Nurse-template1 | 0.90 / 1.00 | 1.00 / 1.00 | 0.94 / 0.98 | 0.97 / 1.01 | 1/1 / 1/1 | 2/2 / 2/2 |
| 12-Nurse-template2 | 1.00 / 1.00 | 1.00 / 1.00 | 0.95 / 0.98 | 1.03 / 1.03 | 1/1 / 1/1 | 2/2 / 2/2 |
| 13-Nurse-template3 | 0.70 / 1.00 | 1.00 / 1.00 | 0.93 / 0.95 | 1.20 / 1.16 | 2/1 / 1/1 | 1/2 / 2/2 |
| 14-Nurse-templage4 | 0.84 / 1.00 | 1.00 / 1.00 | 0.94 / 0.98 | 0.91 / 1.00 | 2/1 / 1/1 | 2/2 / 2/2 |
| 15-Nurse-Template5 | 0.92 / 1.00 | 0.84 / 1.00 | 0.95 / 0.98 | 1.00 / 1.00 | 1/1 / 1/1 | 2/1 / 1/1 |
| 16-Devops-Engineer-Editable-Resume-Tem | 0.91 / 1.00 | 1.00 / 1.00 | 0.91 / 0.98 | 1.04 / 0.99 | 1/1 / 1/1 | 2/2 / 2/2 |
| 17-Mechanical-Engineer-Editable-Resume | 0.90 / 1.00 | 0.96 / 1.00 | 0.87 / 0.97 | 1.06 / 0.99 | 1/1 / 1/1 | 2/2 / 2/2 |
| 18-Project-Engineer-Editable-Resume-Te | 0.91 / 1.00 | 0.99 / 1.00 | 0.93 / 0.99 | 0.96 / 1.00 | 1/1 / 1/1 | 2/2 / 2/2 |
| 19-Software-Engineer-Editable-Resume-T | 0.80 / 1.00 | 0.94 / 1.00 | 0.91 / 0.98 | 0.84 / 0.97 | 2/1 / 1/1 | 2/2 / 2/2 |
| 20-Software-Engineer-Editable-Resume-T | 0.91 / 1.00 | 1.00 / 1.00 | 0.94 / 0.99 | 1.09 / 0.95 | 1/1 / 1/1 | 2/2 / 2/2 |
| 21-Software-Engineer-Editable-Resume-T | 0.77 / 1.00 | 0.93 / 1.00 | 0.88 / 0.98 | 0.88 / 1.00 | 1/1 / 1/1 | 2/2 / 2/2 |
| 22-Software-Engineer-Editable-Resume-T | 0.91 / 1.00 | 1.00 / 1.00 | 0.89 / 0.97 | 1.23 / 0.99 | 1/1 / 1/1 | 2/2 / 2/2 |
| 23-Project-Engineer-Editable-Resume-Te | 0.78 / 1.00 | 0.94 / 1.00 | 0.91 / 0.98 | 0.86 / 1.00 | 1/1 / 1/1 | 2/2 / 2/2 |
| 24-Naval-Engineering-Editable-Resume-T | 0.91 / 1.00 | 1.00 / 1.00 | 0.93 / 0.98 | 0.93 / 0.92 | 1/1 / 1/1 | 2/2 / 2/2 |
| 25-Engineer-Editable-Resume-Template-D | 0.90 / 1.00 | 0.98 / 1.00 | 0.89 / 0.99 | 0.84 / 0.98 | 1/1 / 1/1 | 2/1 / 1/1 |
| 26-Engineer-Editable-Resume-Template-D | 0.81 / 1.00 | 0.98 / 1.00 | 0.91 / 0.98 | 1.08 / 0.98 | 2/1 / 1/1 | 2/2 / 2/2 |
| 27-Engineer-Editable-Resume-Template-D | 0.88 / 0.91 | 0.92 / 1.00 | 0.94 / 0.99 | 0.89 / 0.95 | 1/1 / 1/1 | 2/2 / 2/2 |
| 28-Engineer-Editable-Resume-Template-D | 0.89 / 1.00 | 0.98 / 1.00 | 0.93 / 0.99 | 0.94 / 0.94 | 1/1 / 1/1 | 1/1 / 1/1 |
| 29-Programmer-Editable-Resume-Template | 0.91 / 1.00 | 1.00 / 1.00 | 0.94 / 0.97 | 0.82 / 0.98 | 1/1 / 1/1 | 2/2 / 2/2 |
| 30-Software-Engineer-Editable-Resume-T | 0.84 / 1.00 | 0.98 / 1.00 | 0.94 / 0.99 | 0.94 / 0.92 | 1/1 / 1/1 | 2/2 / 2/2 |
| 31-Software-Engineer-Editable-Resume-T | 0.66 / 1.00 | 0.62 / 1.00 | 0.95 / 0.98 | 0.74 / 0.98 | 1/2 / 2/2 | 2/2 / 2/2 |
| 32-Software-Engineer-Editable-Resume-T | 0.82 / 1.00 | 1.00 / 1.00 | 0.94 / 0.97 | 0.60 / 0.98 | 2/1 / 1/1 | 1/2 / 2/2 |
| 33-Software-Engineer-Editable-Resume-T | 0.82 / 0.91 | 0.96 / 1.00 | 0.93 / 0.97 | 0.78 / 0.95 | 2/1 / 1/1 | 2/2 / 2/2 |
| 34-Valerii_Konchin_CV | 0.78 / 1.00 | 0.90 / 1.00 | 0.93 / 0.98 | 1.01 / 1.00 | 6/5 / 5/5 | 1/1 / 1/1 |
| 35-Gleb_Zernov_Resume | 0.82 / 0.95 | 1.00 / 1.00 | 0.91 / 0.93 | 0.70 / 0.98 | 3/2 / 2/2 | 2/2 / 2/2 |
| 36-Asia_Dalakova | 0.74 / 0.88 | 0.98 / 1.00 | 0.92 / 0.97 | 1.35 / 0.90 | 4/5 / 5/5 | 1/1 / 1/1 |
| 37-Oli Treadwell - Senior Software Eng | 0.90 / 1.00 | 0.96 / 1.00 | 0.87 / 0.91 | 0.94 / 1.00 | 2/2 / 2/2 | 1/1 / 1/1 |
| 38-senior-software-engineer-resume-exa | 0.91 / 1.00 | 0.99 / 1.00 | 0.93 / 0.96 | 0.89 / 0.99 | 1/1 / 1/1 | 2/2 / 2/2 |
| 39-backend-developer-1606703830 | 0.82 / 1.00 | 1.00 / 1.00 | 0.90 / 0.95 | 0.64 / 1.08 | 2/1 / 1/1 | 2/2 / 2/2 |
| 40-Resume-Sample-1-Software-Engineer | 0.91 / 1.00 | 1.00 / 1.00 | 0.91 / 0.96 | 0.89 / 1.00 | 1/1 / 1/1 | 1/1 / 1/1 |

## What this means

- **The hypothesis holds.** Nothing re-wraps, nothing spills, no column collapses, token recall is 1.000 on every sample. Page-1 pixel similarity rises from 0.92 to 0.97 on average and no sample drops below 0.91. The remaining visual differences are font substitution (LibreOffice picks a fallback family for embedded fonts, e.g. a stencil face for sample 2's display name), vector icons that the prototype skips, and hairline differences in rule placement.
- **This is the geometry layer the IR path lacks.** The compiler's PDF path re-flows a parsed structure through para_builder and tables; the frame layer reproduces the source geometry directly, so the loss profile moves from "layout rebuilt wrong" to "glyphs look slightly different".
- **It is not a product renderer.** The output has no semantic structure: no sections, roles or bullets a user can edit as such, and the LLM text has nowhere to go. A production design has to tailor first (in the IR, as today) and then place the tailored lines back into frames, which raises the real question: how to lay out text that is longer or shorter than the original line.

## Suggested next step

Prototype "IR-aware frames": keep parse_pdf and the tailoring stages, then render each *section container* (not each line) as a frame at the source container's bbox, with the tailored paragraphs flowing inside the frame. Measure with the same evaluator plus the layout grader on the 40 tailored samples (`tests/grade_layout.py --pdf-only`). The per-line prototype gives the ceiling (above) and the current pipeline the floor (PR #193 comment), so the container variant can be judged against both.

## Changes

- `src/tailor/eval/frames_renderer.py` — new, experiment-only.
- `src/tailor/eval/pipeline.py` — `run_pipeline_frames`, `RENDERERS["frames"]`.
- `src/tailor/eval/__main__.py` — `--renderer frames`.
- No new dependency (python-docx and PyMuPDF are already project dependencies).

Raw runs: `tmp/artefacts/pdf/eval/runs/{current_unified_all,frames_all}` (not committed).
