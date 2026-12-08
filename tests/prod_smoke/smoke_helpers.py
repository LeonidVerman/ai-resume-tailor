"""
tests/prod_smoke/smoke_helpers.py

Production smoke test — settings and helpers (see conftest.py for the
environment variables).  Never log secrets, passwords or email links.
"""

from __future__ import annotations

import html
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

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


# ── Browser helpers ────────────────────────────────────────────────────────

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
