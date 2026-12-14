@echo off
:: tests/test_rendering.cmd
::
:: Run the deterministic rendering test for matched (classification + generation) pairs,
:: then automatically grade layout preservation for the same sample(s),
:: then run cross-pipeline text equivalence comparison.
::
:: Usage (from repo root):
::   tests\test_rendering.cmd                              :: render + grade + compare all matched samples
::   tests\test_rendering.cmd 1                            :: render + grade + compare sample with numeric prefix 1
::   tests\test_rendering.cmd 2 3 4 14 25                  :: render + grade + compare specific samples
::   tests\test_rendering.cmd 1-Leonid                     :: render + grade + compare sample matching filename fragment
::   tests\test_rendering.cmd --engine flow                :: use the new PDF engine (default: legacy)
::   tests\test_rendering.cmd 35 --no-timeline-v2   :: render sample 35 with v2 disabled (kill switch)
::
:: Output: tmp\artefacts\rendering\ for the legacy engine, tmp\artefacts\engines\NAME\rendering\
:: for others, so the results of two engines never overwrite each other.
::
:: Multiple numeric prefixes are accepted and passed to render_samples.py.
:: v2 timeline table is ON by default for eligible templates.
:: --no-timeline-v2 disables it (kill switch); it is consumed by render_samples.py
:: only and is not forwarded to grade_layout.py or compare_pipelines.py.
:: To grade without re-rendering, use grade_layout.cmd directly.
::
:: Flags --docx-only, --pdf-only, --no-render suppress the cross-pipeline comparison.

setlocal enabledelayedexpansion

set "SCRIPT_DIR=%~dp0"
set "REPO_ROOT=%SCRIPT_DIR%.."
set "RENDER_SCRIPT=%SCRIPT_DIR%rendering\render_samples.py"
set "COMPARE_SCRIPT=%SCRIPT_DIR%rendering\compare_pipelines.py"

if not exist "%RENDER_SCRIPT%" (
    echo ERROR: render script not found: %RENDER_SCRIPT% >&2
    exit /b 1
)

cd /d "%REPO_ROOT%"

rem Split args: render_samples.py gets all args; grade/compare get everything
rem except --no-timeline-v2 (which grade_layout and compare_pipelines
rem do not recognise — passing it would abort those scripts with argparse error).
set "GRADER_ARGS="
set "SKIP_COMPARE=0"
for %%A in (%*) do (
    if /I "%%~A"=="--no-timeline-v2" (
        rem consumed by render_samples.py only — not forwarded
    ) else (
        set "GRADER_ARGS=!GRADER_ARGS! %%A"
    )
    if /I "%%~A"=="--docx-only" set "SKIP_COMPARE=1"
    if /I "%%~A"=="--pdf-only"  set "SKIP_COMPARE=1"
    if /I "%%~A"=="--no-render" set "SKIP_COMPARE=1"
)

if "%~1"=="" (
    python "%RENDER_SCRIPT%"
) else (
    python "%RENDER_SCRIPT%" %*
)

set RENDER_EXIT=%ERRORLEVEL%

echo.
echo ============================================================
echo   grade_layout -- grading rendered artefacts
echo ============================================================
set PYTHONPATH=%REPO_ROOT%\src
if "!GRADER_ARGS!"=="" (
    python tests\grade_layout.py --no-render
) else (
    python tests\grade_layout.py --no-render!GRADER_ARGS!
)

if "%SKIP_COMPARE%"=="0" (
    echo.
    if "!GRADER_ARGS!"=="" (
        python "%COMPARE_SCRIPT%"
    ) else (
        python "%COMPARE_SCRIPT%"!GRADER_ARGS!
    )
)

exit /b %RENDER_EXIT%
