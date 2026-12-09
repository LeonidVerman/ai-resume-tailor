# Experiment: pdf2docx as the PDF-origin DOCX renderer

**Date:** 2026-12-09 · **Branch:** `claude/pdf2docx-experiment` · **Status:** concluded, not adopted

## Question

The PDF-origin path rebuilds a DOCX from parsed geometry (`parse_pdf` → IR → `compile_resume_from_ir`), then converts it with LibreOffice. Its dominant golden-set failures are layout reconstruction, not text injection. Would a geometry-preserving PDF→DOCX converter produce a more faithful DOCX, so that "DOCX first" (one editable artifact, PDF derived from it) could keep its consistency guarantee while PDF fidelity improves?

[pdf2docx](https://github.com/ArtifexSoftware/pdf2docx) 0.5.13 was the cheapest candidate to test. Note up front: pdf2docx does **not** produce absolutely positioned frames. It reconstructs flow paragraphs, tables and floating images from PyMuPDF blocks, so this experiment tests *a second flow reconstruction*, not the frame-based hypothesis.

## Method

`python -m tailor.eval` (the March 2026 round-trip evaluator) gained a `--renderer {current,pdf2docx}` flag and `--include-all`. Both renderers ran the identity round trip on all 40 golden PDFs in `tests/samples/resume/pfd/` with no tailoring: PDF → DOCX → PDF via LibreOffice, then the evaluator's extractor and comparator on source vs output. Two measures were added in the analysis step (`tmp/experiments/analyze_pdf2docx.py`, not committed): page-1 pixel similarity and **ink ratio**, the share of dark pixels on output page 1 relative to source page 1 (1.0 = same amount of content on the first page; 0.2 = most of the page is empty, content spilled or lost).

```
pip install pdf2docx
PYTHONPATH=src python -m tailor.eval --dir tests/samples/resume/pfd --include-all --run-id current_all  --renderer current  --dpi 100
PYTHONPATH=src python -m tailor.eval --dir tests/samples/resume/pfd --include-all --run-id pdf2docx_all --renderer pdf2docx --dpi 100
```

Artefacts (side-by-side PNGs, diff images, DOCX and PDF per sample) are under `tmp/artefacts/pdf/eval/runs/<run_id>/<sample>/` and can be regenerated with the commands above.

## Results

| Measure (40 samples) | current | pdf2docx |
|---|---|---|
| crashes | 1 | 0 |
| pass by evaluator thresholds | 18 | 13 |
| overall score, mean | 0.86 | 0.84 |
| text score / token F1 | 0.94 / 0.94 | 0.94 / 0.96 |
| token recall, mean | 0.96 | 0.94 |
| layout score, mean | 0.86 | 0.76 |
| samples with recall < 0.90 | 3 | 5 |
| samples that grew in page count | 8 | 24 |
| samples where a multi-column layout collapsed to one | 2 | 11 |
| samples losing ≥ 50 % of bullets | 3 | 6 |
| page-1 ink ratio, mean | 0.99 | 0.64 |
| page-1 pixel similarity, mean | 0.92 | 0.94 |
| head-to-head on overall score (margin 0.02) | better on 21 | better on 13 |

Pixel similarity favours pdf2docx on 31 of 39 samples, but that number is an artefact: a mostly empty first page is "similar" to a sparse source page. The ink ratio tells the real story. The current renderer keeps the same amount of content on page 1 (mean 0.99); pdf2docx keeps 64 % on average, with 17 samples below 0.5, because paragraphs are split line by line and pushed onto following pages (24 samples grew, several from one page to four or five).

### Per sample

| Sample | overall cur | overall p2d | recall cur | recall p2d | ink cur | ink p2d | pages cur | pages p2d | cols cur | cols p2d |
|---|---|---|---|---|---|---|---|---|---|---|
| 1-Leonid_Verman_Resume_Template | 0.95 | 0.95 | 0.97 | 0.97 | 1.35 | 0.92 | 2/2 | 2/2 | 1/1 | 1/1 |
| 2-Leonid_Verman_Resume_2 | 0.82 | 0.91 | 0.99 | 0.99 | 0.81 | 0.99 | 1/2 | 2/2 | 2/2 | 2/2 |
| 3-software-engineer-doc-resume-template | 0.91 | 0.99 | 1.00 | 0.93 | 0.99 | 0.95 | 1/1 | 1/1 | 1/1 | 1/1 |
| 4-software-engineer-resume | 0.00 | 0.98 | 0 | 0.91 | - | 0.89 | 0/0 | 2/2 | 0/0 | 2/1 |
| 5-Software Development Resume | 0.82 | 0.73 | 1.00 | 0.99 | 1.06 | 0.37 | 2/2 | 5/2 | 1/1 | 2/1 |
| 6-Template1 | 0.86 | 0.78 | 1.00 | 1.00 | 1.00 | 0.19 | 1/1 | 2/1 | 2/2 | 1/2 |
| 7-Template2 | 0.79 | 0.91 | 1.00 | 1.00 | 1.31 | 0.99 | 1/1 | 2/1 | 2/2 | 2/2 |
| 8-Template3 | 0.93 | 0.76 | 1.00 | 1.00 | 1.11 | 0.92 | 1/1 | 2/1 | 1/2 | 1/2 |
| 9-Template4 | 0.62 | 0.82 | 0.33 | 0.99 | 0.83 | 0.83 | 2/3 | 3/3 | 2/2 | 2/2 |
| 10-Template5 | 0.84 | 0.83 | 0.97 | 0.90 | 0.97 | 0.97 | 1/1 | 1/1 | 1/2 | 1/2 |
| 11-Nurse-template1 | 0.90 | 0.53 | 1.00 | 0.86 | 1.00 | 0.27 | 1/1 | 3/1 | 2/2 | 2/2 |
| 12-Nurse-template2 | 0.99 | 1.00 | 1.00 | 0.99 | 1.06 | 0.75 | 1/1 | 1/1 | 2/2 | 2/2 |
| 13-Nurse-template3 | 1.00 | 0.81 | 1.00 | 0.99 | 1.15 | 0.41 | 1/1 | 4/1 | 2/2 | 2/2 |
| 14-Nurse-templage4 | 0.84 | 0.66 | 1.00 | 0.91 | 0.92 | 0.36 | 2/1 | 4/1 | 2/2 | 1/2 |
| 15-Nurse-Template5 | 0.99 | 0.91 | 0.96 | 0.99 | 1.00 | 0.20 | 1/1 | 2/1 | 1/1 | 1/1 |
| 16-Devops-Engineer-Editable-Resume-Templ | 0.97 | 0.82 | 1.00 | 0.99 | 1.10 | 0.17 | 1/1 | 5/1 | 2/2 | 2/2 |
| 17-Mechanical-Engineer-Editable-Resume-T | 0.89 | 0.79 | 1.00 | 1.00 | 1.02 | 0.98 | 1/1 | 2/1 | 2/2 | 2/2 |
| 18-Project-Engineer-Editable-Resume-Temp | 0.91 | 0.81 | 1.00 | 0.95 | 0.99 | 0.40 | 1/1 | 4/1 | 2/2 | 2/2 |
| 19-Software-Engineer-Editable-Resume-Tem | 0.90 | 0.83 | 1.00 | 1.00 | 0.81 | 0.51 | 1/1 | 5/1 | 2/2 | 1/2 |
| 20-Software-Engineer-Editable-Resume-Tem | 0.91 | 0.82 | 1.00 | 1.00 | 1.07 | 0.10 | 1/1 | 2/1 | 2/2 | 1/2 |
| 21-Software-Engineer-Editable-Resume-Tem | 0.80 | 0.76 | 0.92 | 0.99 | 0.95 | 0.27 | 1/1 | 3/1 | 2/2 | 1/2 |
| 22-Software-Engineer-Editable-Resume-Tem | 0.91 | 0.82 | 1.00 | 1.00 | 1.25 | 0.80 | 1/1 | 4/1 | 2/2 | 2/2 |
| 23-Project-Engineer-Editable-Resume-Temp | 0.86 | 0.82 | 0.92 | 1.00 | 0.90 | 0.39 | 1/1 | 4/1 | 2/2 | 2/2 |
| 24-Naval-Engineering-Editable-Resume-Tem | 0.77 | 0.91 | 1.00 | 1.00 | 1.08 | 0.88 | 2/1 | 2/1 | 2/2 | 2/2 |
| 25-Engineer-Editable-Resume-Template-Dow | 0.79 | 0.90 | 1.00 | 0.97 | 0.89 | 0.92 | 2/1 | 4/1 | 2/1 | 1/1 |
| 26-Engineer-Editable-Resume-Template-Dow | 0.72 | 0.90 | 0.98 | 0.95 | 1.08 | 0.98 | 2/1 | 1/1 | 2/2 | 2/2 |
| 27-Engineer-Editable-Resume-Template-Dow | 0.86 | 0.78 | 1.00 | 0.89 | 1.08 | 0.46 | 1/1 | 4/1 | 2/2 | 1/2 |
| 28-Engineer-Editable-Resume-Template-Dow | 0.87 | 0.67 | 0.98 | 0.98 | 1.13 | 0.11 | 1/1 | 2/1 | 1/1 | 1/1 |
| 29-Programmer-Editable-Resume-Template-D | 0.91 | 0.89 | 1.00 | 0.97 | 0.84 | 0.57 | 1/1 | 2/1 | 2/2 | 2/2 |
| 30-Software-Engineer-Editable-Resume-Tem | 0.92 | 0.82 | 0.99 | 0.99 | 0.97 | 0.45 | 1/1 | 4/1 | 2/2 | 2/2 |
| 31-Software-Engineer-Editable-Resume-Tem | 0.78 | 0.97 | 0.82 | 0.93 | 0.99 | 0.92 | 2/2 | 2/2 | 2/2 | 2/2 |
| 32-Software-Engineer-Editable-Resume-Tem | 0.83 | 0.58 | 1.00 | 0.97 | 0.85 | 0.17 | 1/1 | 5/1 | 2/2 | 1/2 |
| 33-Software-Engineer-Editable-Resume-Tem | 0.78 | 0.79 | 1.00 | 0.81 | 0.80 | 0.85 | 2/1 | 1/1 | 2/2 | 1/2 |
| 34-Valerii_Konchin_CV | 0.73 | 1.00 | 1.00 | 1.00 | 1.01 | 1.00 | 9/5 | 5/5 | 1/1 | 1/1 |
| 35-Gleb_Zernov_Resume | 0.83 | 0.52 | 1.00 | 0.28 | 0.46 | 0.04 | 4/2 | 3/2 | 2/2 | 1/2 |
| 36-Asia_Dalakova | 0.74 | 0.90 | 1.00 | 0.96 | 1.34 | 0.84 | 4/5 | 5/5 | 1/1 | 1/1 |
| 37-Oli Treadwell - Senior Software Engin | 0.90 | 0.89 | 0.93 | 0.92 | 0.98 | 1.02 | 2/2 | 2/2 | 1/1 | 2/1 |
| 38-senior-software-engineer-resume-examp | 0.91 | 0.95 | 0.99 | 0.86 | 0.89 | 0.98 | 1/1 | 1/1 | 2/2 | 2/2 |
| 39-backend-developer-1606703830 | 0.73 | 0.97 | 0.89 | 0.94 | 0.84 | 0.79 | 2/1 | 1/1 | 2/2 | 2/2 |
| 40-Resume-Sample-1-Software-Engineer | 0.91 | 0.98 | 1.00 | 0.94 | 0.89 | 0.86 | 1/1 | 1/1 | 1/1 | 2/1 |

(pages and cols are output/source.)

### What pdf2docx does well

- On simple, single-column, Word-exported PDFs it is close to perfect: samples 34 (1.00), 3 (0.99), 40 (0.98), 4 (0.98), 31 (0.97), 39 (0.97), 38 (0.95). Fonts, sizes, colours, heading spacing and underlines survive because the blocks map one-to-one to paragraphs.
- It never crashed. The current renderer crashed on sample 4 (`UnboundLocalError: _lbl_tbl` in `docx_renderer._build_section_paras`), a bug worth fixing on its own.
- Token F1 is slightly higher (0.96 vs 0.94): what text survives is verbatim, no identity-serializer normalisation.

### How it fails

1. **Line-by-line fragmentation.** Each PDF text line becomes its own paragraph with explicit spacing. Where font metrics differ in LibreOffice, lines wrap again and the page spills (samples 5, 11, 13, 14, 16, 18, 30, 32: one source page becomes three to five).
2. **Bullets.** Bullet glyphs are either dropped or merged into the preceding line (sample 8: role headers end with the first bullet glued on; 2 of 20 bullets detected). Current renderer keeps them through the IR.
3. **Sidebar and two-column templates.** Columns collapse in 11 samples versus 2. Sidebars become a table whose cells overflow, or text frames anchored to the wrong page (sample 11: photo and sidebar drift, "EDUCATION" wraps one syllable per line inside a narrow cell).
4. **Background fills and shapes.** Page-wide fills are lost while text keeps its colour, leaving white-on-white text (sample 15, ink ratio 0.20); text drawn inside shapes disappears entirely (sample 16: only bullet dots and rules remain, 17 % ink).
5. **Content loss.** Sample 35 (LaTeX-generated, two-column with icon fonts) comes back with 28 % token recall: the right column is dropped.

## Conclusion

pdf2docx is not a usable replacement for the current reconstruction. Head to head it is better on 13 samples and worse on 21, and its failure modes (page spill, lost columns, lost fills, dropped text) are worse for the user than the current renderer's displacement errors, which at least keep all content on the page. The memory that "it lost a lot of formatting" holds.

The result also does not settle the frame-based hypothesis, because pdf2docx is flow-based. The direct test is a prototype that writes one absolutely positioned text frame (`w:framePr`, fixed x, y, width) per PyMuPDF block into python-docx, with no paragraph flow at all, and runs it through the same evaluator. That is roughly 150 lines and would reuse the `--renderer` hook added here; the expected outcome is near-perfect page-1 ink ratio and column retention, with overflow as the only open problem. Not started.

## Changes on this branch

- `src/tailor/eval/pipeline.py`: `run_pipeline_pdf2docx` and a `RENDERERS` registry.
- `src/tailor/eval/__main__.py`: `--renderer` and `--include-all` flags; renderer recorded in the run summary.
- `pdf2docx` is **not** added to project dependencies; install it ad hoc to rerun.
