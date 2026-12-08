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

import html
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import requests

SECRET = os.environ.get("SMOKE_TEST_SECRET", "")
BASE_URL = os.environ.get("SMOKE_BASE_URL", "https://cvrocket.io").rstrip("/")
API_URL = os.environ.get(
    "SMOKE_API_URL", "https://ai-resume-tailor-1m80.onrender.com/api/v1"
).rstrip("/")
TESTMAIL_API_KEY = os.environ.get("TESTMAIL_API_KEY", "")
TESTMAIL_NAMESPACE = os.environ.get("TESTMAIL_NAMESPACE", "")
TESTMAIL_TAG = "smoke"
SMOKE_EMAIL = f"{TESTMAIL_NAMESPACE}.{TESTMAIL_TAG}@inbox.testmail.app"
ARTIFACTS_DIR = Path(os.environ.get("SMOKE_ARTIFACTS_DIR", "tmp/prod_smoke"))

CANDIDATE_NAME = "Alex Morgan"
CANDIDATE_SURNAME = "Morgan"

TURNSTILE_SCRIPT_GLOB = "https://challenges.cloudflare.com/turnstile/v0/api.js*"

JOB_DESCRIPTION = """\
Senior Backend Engineer — Northwind Analytics

Northwind Analytics builds a data platform used by logistics companies to
track shipments in real time. We are looking for a Senior Backend Engineer to
join the platform team.

Responsibilities
- Design, build and operate Python services (FastAPI) backed by PostgreSQL
- Own REST APIs consumed by our web and mobile clients
- Improve reliability, observability and performance of services on AWS
- Build event-driven pipelines with Kafka and background workers
- Review code, mentor engineers and contribute to technical design

Requirements
- 5+ years of backend development experience, strong Python skills
- Solid experience with PostgreSQL, SQL performance tuning and data modelling
- Experience with Docker, CI/CD and cloud infrastructure (AWS preferred)
- Good understanding of distributed systems and API design
- Clear written and verbal communication
"""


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


@contextmanager
def step(page, name: str):
    """Name a scenario step; on failure save a screenshot and say where."""
    print(f"[smoke] {name}")
    try:
        yield
    except Exception:
        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        shot = ARTIFACTS_DIR / (re.sub(r"[^a-z0-9]+", "_", name.lower()) + ".png")
        try:
            page.screenshot(path=str(shot), full_page=True)
            print(f"[smoke] FAILED at step '{name}', screenshot: {shot}")
        except Exception:
            print(f"[smoke] FAILED at step '{name}' (no screenshot)")
        raise


def stub_turnstile(page) -> None:
    """Replace the Cloudflare Turnstile script with a stub that hands the
    page the smoke-test token, which the production backend accepts."""
    script = (
        "window.turnstile = {"
        "  render: function (el, opts) {"
        f"    setTimeout(function () {{ opts.callback({SECRET!r}); }}, 50);"
        "    return 'smoke-widget';"
        "  },"
        "  remove: function () {}"
        "};"
    )
    page.context.route(
        TURNSTILE_SCRIPT_GLOB,
        lambda route: route.fulfill(
            status=200, content_type="application/javascript", body=script
        ),
    )


def save_download(download, tmp_path: Path) -> Path:
    target = tmp_path / download.suggested_filename
    download.save_as(str(target))
    return target


# ── Result checks ──────────────────────────────────────────────────────────

def assert_pdf_mentions(path: Path, needle: str) -> None:
    import fitz  # PyMuPDF

    data = path.read_bytes()
    assert data[:5] == b"%PDF-", f"{path.name} is not a PDF"
    with fitz.open(str(path)) as doc:
        assert doc.page_count >= 1, f"{path.name} has no pages"
        text = " ".join(pg.get_text() for pg in doc)
    assert needle.lower() in text.lower(), f"{path.name} does not mention {needle!r}"


def assert_docx_mentions(path: Path, needle: str) -> None:
    import docx

    document = docx.Document(str(path))
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts += [cell.text for cell in row.cells]
    for section in document.sections:
        parts += [p.text for p in section.header.paragraphs]
    text = " ".join(parts)
    assert needle.lower() in text.lower(), f"{path.name} does not mention {needle!r}"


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


# ── Smoke account cleanup ──────────────────────────────────────────────────

def delete_smoke_account() -> bool:
    """Delete the smoke-test account on the backend.  Returns True when an
    account existed.  The endpoint can only ever touch SMOKE_TEST_EMAIL."""
    resp = requests.delete(
        f"{API_URL}/smoke/account",
        headers={"X-Smoke-Secret": SECRET},
        timeout=120,
    )
    assert resp.status_code == 200, (
        f"smoke account cleanup failed: HTTP {resp.status_code} {resp.text[:200]}"
    )
    return bool(resp.json().get("deleted"))


# ── Mailbox (testmail.app) ─────────────────────────────────────────────────

def wait_for_email_link(kind: str, sent_after_ms: int, timeout_s: int = 180) -> str:
    """Poll the smoke inbox for a Supabase auth email and return its link.

    ``kind`` is the Supabase link type: "signup" (registration confirmation)
    or "recovery" (password reset).
    """
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        resp = requests.get(
            "https://api.testmail.app/api/json",
            params={
                "apikey": TESTMAIL_API_KEY,
                "namespace": TESTMAIL_NAMESPACE,
                "tag": TESTMAIL_TAG,
                "timestamp_from": sent_after_ms,
            },
            timeout=30,
        )
        resp.raise_for_status()
        for mail in resp.json().get("emails", []):
            body = (mail.get("html") or "") + " " + (mail.get("text") or "")
            for raw in re.findall(r"https?://[^\s\"'<>)]+", body):
                link = html.unescape(raw)
                if f"type={kind}" in link:
                    return link
        time.sleep(5)
    raise AssertionError(
        f"no '{kind}' email arrived at the smoke inbox within {timeout_s}s"
    )
