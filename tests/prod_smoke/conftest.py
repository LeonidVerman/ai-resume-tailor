"""
tests/prod_smoke/conftest.py

Production smoke test — shared fixtures and helpers.

The suite drives the REAL production site (https://cvrocket.io) in a browser
and is skipped unless SMOKE_TEST_SECRET is set, so normal CI runs ignore it.

Environment
-----------
SMOKE_TEST_SECRET    required — same value as on the production backend
TESTMAIL_API_KEY     required — testmail.app API key (confirmation and reset emails)
TESTMAIL_NAMESPACE   required — testmail.app namespace
SMOKE_BASE_URL       optional — default https://cvrocket.io
SMOKE_API_URL        optional — default production API base URL
SMOKE_HEADED         optional — "1" shows the browser window
SMOKE_ARTIFACTS_DIR  optional — failure screenshots (default tmp/prod_smoke)

The smoke account is <namespace>.smoke@inbox.testmail.app and must match
SMOKE_TEST_EMAIL on the backend; it is deleted before and after each run.
Never log secrets, passwords or reset links — CI logs are public.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from smoke_helpers import CANDIDATE_NAME, SECRET, TESTMAIL_API_KEY, TESTMAIL_NAMESPACE


def pytest_collection_modifyitems(config, items):
    """Skip the whole suite unless the smoke secret is configured."""
    if SECRET and TESTMAIL_API_KEY and TESTMAIL_NAMESPACE:
        return
    skip = pytest.mark.skip(
        reason="production smoke test: SMOKE_TEST_SECRET / TESTMAIL_* not set"
    )
    for item in items:
        if "prod_smoke" in item.keywords:
            item.add_marker(skip)


# ── Browser ────────────────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        b = p.chromium.launch(headless=os.environ.get("SMOKE_HEADED") != "1")
        yield b
        b.close()


@pytest.fixture()
def page(browser):
    """Fresh browser context per test (no cookies or tokens carried over)."""
    context = browser.new_context(accept_downloads=True)
    context.set_default_timeout(30_000)
    p = context.new_page()
    # The app uses window.confirm() for a few destructive/replace actions.
    p.on("dialog", lambda d: d.accept())
    yield p
    context.close()


# ── Sample resume ──────────────────────────────────────────────────────────

@pytest.fixture()
def resume_file(tmp_path) -> Path:
    """A small synthetic DOCX resume for a fictional candidate."""
    import docx

    d = docx.Document()
    d.add_heading(CANDIDATE_NAME, level=0)
    d.add_paragraph("Senior Software Engineer")
    d.add_paragraph("Denver, CO | alex.morgan@example.com | (555) 010-0199")
    d.add_heading("Summary", level=1)
    d.add_paragraph(
        "Backend engineer with 8 years of experience building Python services, "
        "REST APIs and data pipelines on AWS. Focused on reliability, clear "
        "design and mentoring."
    )
    d.add_heading("Experience", level=1)
    d.add_paragraph("Senior Software Engineer — Brightline Logistics")
    d.add_paragraph("March 2021 – Present")
    for line in (
        "Designed and operated FastAPI services handling 40M requests per day.",
        "Cut PostgreSQL query latency by 60% through indexing and query redesign.",
        "Introduced Kafka-based event pipelines replacing nightly batch jobs.",
        "Mentored four engineers and led design reviews for the platform team.",
    ):
        d.add_paragraph(line, style="List Bullet")
    d.add_paragraph("Software Engineer — Corvid Systems")
    d.add_paragraph("June 2017 – February 2021")
    for line in (
        "Built Django REST APIs for a B2B invoicing product.",
        "Containerised services with Docker and automated CI/CD in GitHub Actions.",
        "Added monitoring and alerting that halved incident response time.",
    ):
        d.add_paragraph(line, style="List Bullet")
    d.add_heading("Skills", level=1)
    d.add_paragraph(
        "Python, FastAPI, Django, PostgreSQL, Kafka, Redis, Docker, AWS, "
        "Terraform, CI/CD, REST API design"
    )
    d.add_heading("Education", level=1)
    d.add_paragraph("B.S. Computer Science — Colorado State University, 2017")
    path = tmp_path / "Alex_Morgan_Resume.docx"
    d.save(str(path))
    return path
