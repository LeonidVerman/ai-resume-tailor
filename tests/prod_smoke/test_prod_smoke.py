"""
tests/prod_smoke/test_prod_smoke.py

Production smoke test: the main user scenarios, through the real UI.

  1. guest tryout without registration (generate, download, delete files)
  2. registration (with email confirmation)
  3. filling the candidate profile
  4. generation from the account
  5. downloading the results
  6. password reset by email and login with the new password

Run:  python -m pytest tests/prod_smoke -m prod_smoke -s
See conftest.py for the required environment variables.
"""

from __future__ import annotations

import re
import secrets
import time

import pytest
from playwright.sync_api import expect

from conftest import (  # tests/prod_smoke/conftest.py
    BASE_URL,
    CANDIDATE_NAME,
    CANDIDATE_SURNAME,
    JOB_DESCRIPTION,
    SMOKE_EMAIL,
    assert_docx_mentions,
    assert_pdf_mentions,
    delete_smoke_account,
    save_download,
    step,
    stub_turnstile,
    wait_for_email_link,
)

pytestmark = pytest.mark.prod_smoke

UPLOAD_TIMEOUT = 180_000      # resume parsing + classification
GENERATION_TIMEOUT = 360_000  # one real LLM generation
ERROR_LINE = "p.text-red-600"  # the app's inline "✗ ..." error lines


def _new_password() -> str:
    return "Sm0ke-" + secrets.token_urlsafe(12)


def _login(page, password: str) -> None:
    page.goto(f"{BASE_URL}/login")
    page.get_by_label("Email").fill(SMOKE_EMAIL)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Sign in").click()


def test_turnstile_widget_loads(page):
    """The real Cloudflare widget must load on /try (regression: #168).

    The other scenarios stub the Turnstile script, so this is the only check
    that the production script URL and site key still work.
    """
    with step(page, "turnstile widget loads"):
        page.goto(f"{BASE_URL}/try")
        # The script URL answers with a redirect to a versioned file, so the
        # check is that the API object it defines actually appears.
        page.wait_for_function(
            "() => !!window.turnstile && typeof window.turnstile.render === 'function'",
            timeout=30_000,
        )
        expect(
            page.locator('input[name="cf-turnstile-response"]').first
        ).to_be_attached(timeout=30_000)
        expect(
            page.get_by_text("Could not load the verification widget")
        ).to_have_count(0)
        expect(
            page.get_by_text("Human verification is not configured")
        ).to_have_count(0)


def test_guest_tryout(page, resume_file, tmp_path):
    """Scenario 1: a visitor generates and downloads without an account."""
    stub_turnstile(page)

    with step(page, "guest open try page"):
        page.goto(f"{BASE_URL}/try")
        expect(
            page.get_by_role("heading", name=re.compile("Try CVRocket free"))
        ).to_be_visible()
        page.get_by_role("checkbox").check()

    with step(page, "guest upload resume"):
        page.locator('input[type="file"]').set_input_files(str(resume_file))
        outcome = page.get_by_text("Resume processed").or_(page.locator(ERROR_LINE))
        expect(outcome.first).to_be_visible(timeout=UPLOAD_TIMEOUT)
        expect(page.get_by_text("Resume processed")).to_be_visible()

    with step(page, "guest save job description"):
        page.get_by_label("Job description").fill(JOB_DESCRIPTION)
        page.get_by_role("button", name="Analyze job description").click()
        expect(page.get_by_text("Job description saved")).to_be_visible(
            timeout=120_000
        )

    with step(page, "guest generate"):
        page.get_by_role(
            "button", name="Generate tailored resume and cover letter"
        ).click()
        expect(
            page.get_by_role(
                "heading", name="Your tailored resume and cover letter are ready"
            )
        ).to_be_visible(timeout=GENERATION_TIMEOUT)
        expect(page.locator("pre")).to_contain_text(
            re.compile(r"\S.{200,}", re.S), timeout=30_000
        )

    with step(page, "guest download resume pdf"):
        with page.expect_download(timeout=120_000) as dl:
            page.get_by_role("button", name="Download resume").click()
        assert_pdf_mentions(save_download(dl.value, tmp_path), CANDIDATE_SURNAME)

    with step(page, "guest download cover letter pdf"):
        with page.expect_download(timeout=120_000) as dl:
            page.get_by_role("button", name="Cover letter PDF").click()
        assert_pdf_mentions(save_download(dl.value, tmp_path), CANDIDATE_SURNAME)

    with step(page, "guest delete files"):
        page.get_by_role("button", name="Delete my files now").click()
        expect(
            page.get_by_role("heading", name="Your files were deleted")
        ).to_be_visible(timeout=60_000)


def test_registered_user_journey(page, resume_file, tmp_path):
    """Scenarios 2–6: register, profile, generate, download, reset, re-login."""
    password = _new_password()
    new_password = _new_password()

    # A previous failed run may have left the account behind.
    delete_smoke_account()
    try:
        _registered_user_journey(page, resume_file, tmp_path, password, new_password)
    finally:
        delete_smoke_account()


def _registered_user_journey(page, resume_file, tmp_path, password, new_password):
    with step(page, "register"):
        page.goto(f"{BASE_URL}/register")
        page.get_by_label("Email").fill(SMOKE_EMAIL)
        page.get_by_label("Password", exact=True).fill(password)
        page.get_by_label("Confirm password").fill(password)
        sent_after_ms = int(time.time() * 1000) - 5_000
        page.get_by_role("button", name="Create account").click()
        # Production requires email confirmation before the first login.
        expect(page.get_by_text("Email confirmation is required")).to_be_visible(
            timeout=60_000
        )

    with step(page, "confirm email"):
        page.goto(wait_for_email_link("signup", sent_after_ms))
        page.wait_for_url(f"{BASE_URL}/**", timeout=60_000)

    with step(page, "first login"):
        _login(page, password)
        page.wait_for_url("**/legal/accept", timeout=60_000)

    with step(page, "accept terms"):
        boxes = page.get_by_role("checkbox")
        expect(boxes).to_have_count(2)
        boxes.nth(0).check()
        boxes.nth(1).check()
        page.get_by_role("button", name="Accept and continue").click()
        page.wait_for_url("**/profile-onboarding", timeout=60_000)

    with step(page, "fill profile"):
        expect(
            page.get_by_role("heading", name="Set up your candidate profile")
        ).to_be_visible()
        page.get_by_placeholder("Jane Smith").fill(CANDIDATE_NAME)
        page.get_by_placeholder("Software engineer, backend systems").fill(
            "Senior backend engineer, Python services and data platforms"
        )
        page.get_by_placeholder("Software engineer with experience building").fill(
            "Backend engineer with 8 years of experience building Python "
            "services, REST APIs and data pipelines on AWS."
        )
        finish = page.get_by_role("button", name="Finish setup")
        for wizard_step in range(1, 15):
            if finish.is_visible():
                break
            if wizard_step > 1:
                # Remaining pages: use the built-in example content.
                page.get_by_role("button", name="Load from example profile").click()
            with page.expect_response(
                lambda r: r.url.endswith("/candidate-profile")
                and r.request.method == "PUT",
                timeout=60_000,
            ) as saved:
                page.get_by_role("button", name="Next", exact=True).click()
            assert saved.value.ok, (
                f"profile page {wizard_step} was not saved: HTTP {saved.value.status}"
            )
            expect(page.locator(ERROR_LINE)).to_have_count(0)
            page.wait_for_timeout(500)
        finish.click()
        page.wait_for_url("**/generate", timeout=60_000)

    with step(page, "add profile contacts"):
        # The onboarding wizard has no contact fields, but generation
        # requires an email and a phone number in the profile.
        page.goto(f"{BASE_URL}/profile")
        expect(page.locator(f'input[value="{CANDIDATE_NAME}"]')).to_be_visible()
        page.get_by_placeholder("jane@example.com").fill("alex.morgan@example.com")
        page.get_by_placeholder("+1 604 123 4567").fill("+1 555 010 0199")
        with page.expect_response(
            lambda r: r.url.endswith("/candidate-profile")
            and r.request.method == "PUT",
            timeout=60_000,
        ) as saved:
            page.get_by_role("button", name="Save profile").click()
        assert saved.value.ok, f"profile was not saved: HTTP {saved.value.status}"

    with step(page, "upload resume"):
        page.goto(f"{BASE_URL}/resumes")
        page.locator('input[type="file"]').set_input_files(str(resume_file))
        outcome = page.get_by_text("Uploaded:").or_(page.locator(ERROR_LINE))
        expect(outcome.first).to_be_visible(timeout=UPLOAD_TIMEOUT)
        expect(page.get_by_text("Uploaded:")).to_be_visible()

    with step(page, "add job description"):
        page.goto(f"{BASE_URL}/generate")
        page.get_by_role("button", name="Paste text").click()
        page.get_by_label("Company (optional)").fill("Northwind Analytics")
        page.get_by_label("Job title (optional)").fill("Senior Backend Engineer")
        page.get_by_label("Job description").fill(JOB_DESCRIPTION)
        page.get_by_role("button", name="Save job description").click()
        expect(page.get_by_text("Saved:")).to_be_visible(timeout=120_000)

    with step(page, "generate"):
        generate = page.get_by_role(
            "button", name="Generate tailored application materials"
        )
        expect(generate).to_be_enabled(timeout=30_000)
        generate.click()
        resume_pdf = page.get_by_role("button", name="Resume PDF")
        expect(resume_pdf.or_(page.locator(ERROR_LINE)).first).to_be_visible(
            timeout=GENERATION_TIMEOUT
        )
        expect(resume_pdf).to_be_visible()

    with step(page, "download resume pdf"):
        with page.expect_download(timeout=120_000) as dl:
            page.get_by_role("button", name="Resume PDF").click()
        assert_pdf_mentions(save_download(dl.value, tmp_path), CANDIDATE_SURNAME)

    with step(page, "download resume docx"):
        with page.expect_download(timeout=120_000) as dl:
            page.get_by_role("button", name="Resume DOCX").click()
        assert_docx_mentions(save_download(dl.value, tmp_path), CANDIDATE_SURNAME)

    with step(page, "download cover letter pdf"):
        with page.expect_download(timeout=120_000) as dl:
            page.get_by_role("button", name="Cover Letter PDF").click()
        assert_pdf_mentions(save_download(dl.value, tmp_path), CANDIDATE_SURNAME)

    with step(page, "sign out"):
        page.get_by_role("button", name="Sign out").click()
        page.wait_for_url("**/login**", timeout=30_000)

    with step(page, "request password reset"):
        sent_after_ms = int(time.time() * 1000) - 5_000
        page.goto(f"{BASE_URL}/forgot-password")
        page.get_by_label("Email").fill(SMOKE_EMAIL)
        with page.expect_response(
            lambda r: r.url.endswith("/auth/forgot-password"), timeout=60_000
        ) as requested:
            page.get_by_role("button", name="Send reset link").click()
        assert requested.value.ok, (
            f"forgot-password returned HTTP {requested.value.status}"
        )

    with step(page, "receive reset email"):
        reset_link = wait_for_email_link("recovery", sent_after_ms)

    with step(page, "set new password"):
        page.goto(reset_link)
        page.wait_for_url("**/reset-password**", timeout=60_000)
        page.get_by_label("New password", exact=True).fill(new_password)
        page.get_by_label("Confirm new password").fill(new_password)
        page.get_by_role("button", name="Set new password").click()
        expect(page.get_by_text("Your password has been updated")).to_be_visible(
            timeout=60_000
        )

    with step(page, "login with new password"):
        _login(page, new_password)
        page.wait_for_url("**/dashboard", timeout=60_000)
        expect(page.get_by_role("button", name="Sign out")).to_be_visible()
