"""
backend/tests/api/test_auth_api.py

Tests for the auth endpoints, focused on the signup credit grant path.

All external dependencies (Supabase, DB, settings, SignupCreditService) are
mocked so these tests run without any real infrastructure.
"""

import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from backend.app.config import get_settings
from backend.app.dependencies import get_db_session
from backend.app.main import app


API = "/api/v1/auth"

# Patch targets. Lazy imports in the endpoint functions must be patched
# at the module where they are *defined*.
_SUPA = "backend.app.clients.supabase_client.make_supabase_client_from_settings"
_SVC  = "backend.app.services.signup_credit_service.SignupCreditService"


def _settings_stub() -> MagicMock:
    s = MagicMock()
    s.auth_mode = "supabase"
    return s


def _supa_response(email: str, supa_uid: str | None = None) -> MagicMock:
    user = MagicMock()
    user.id = supa_uid or str(uuid.uuid4())
    user.email = email
    resp = MagicMock()
    resp.user = user
    resp.session = MagicMock()
    resp.session.access_token = "tok"
    resp.session.refresh_token = "ref"
    resp.session.expires_in = 3600
    return resp


def _mock_user(email: str) -> MagicMock:
    u = MagicMock()
    u.id = str(uuid.uuid4())
    u.email = email
    u.role = "user"
    u.plan_type = "free"
    return u


@contextmanager
def _patch_login(supa_resp, is_new: bool, grant_mock):
    """Patch the full dependency chain for the /login endpoint."""
    local_user = _mock_user(supa_resp.user.email)
    mock_db = MagicMock()

    # Use dependency_overrides so FastAPI's Depends(get_settings) is intercepted.
    app.dependency_overrides[get_settings] = _settings_stub
    app.dependency_overrides[get_db_session] = lambda: (yield mock_db)

    try:
        with patch(_SUPA) as mock_factory, \
             patch("backend.app.services.auth_service.AuthService.get_or_create_user",
                   return_value=(local_user, is_new)), \
             patch("backend.app.services.auth_service.AuthService.record_login"), \
             patch(_SVC) as MockSvc:

            mock_supabase = MagicMock()
            mock_supabase.sign_in.return_value = supa_resp
            mock_factory.return_value = mock_supabase

            MockSvc.return_value.grant_initial_credits = grant_mock
            yield
    finally:
        app.dependency_overrides.pop(get_settings, None)
        app.dependency_overrides.pop(get_db_session, None)


@contextmanager
def _patch_refresh(supa_resp, is_new: bool, grant_mock):
    """Patch the full dependency chain for the /refresh endpoint."""
    local_user = _mock_user(supa_resp.user.email)
    mock_db = MagicMock()

    app.dependency_overrides[get_settings] = _settings_stub
    app.dependency_overrides[get_db_session] = lambda: (yield mock_db)

    try:
        with patch(_SUPA) as mock_factory, \
             patch("backend.app.services.auth_service.AuthService.get_or_create_user",
                   return_value=(local_user, is_new)), \
             patch(_SVC) as MockSvc:

            mock_supabase = MagicMock()
            mock_supabase.refresh_session.return_value = supa_resp
            mock_factory.return_value = mock_supabase

            MockSvc.return_value.grant_initial_credits = grant_mock
            yield
    finally:
        app.dependency_overrides.pop(get_settings, None)
        app.dependency_overrides.pop(get_db_session, None)


# ── Login ──────────────────────────────────────────────────────────────────

class TestLoginGrantsCreditsOnFirstLogin:
    """
    When is_new=True (user's first backend login — e.g. after email
    confirmation), the login endpoint must call grant_initial_credits.
    """

    def test_grants_credits_when_user_is_new(self, anon_client):
        email = f"new-{uuid.uuid4()}@example.com"
        supa_resp = _supa_response(email)
        mock_grant = MagicMock()

        with _patch_login(supa_resp, is_new=True, grant_mock=mock_grant):
            resp = anon_client.post(
                f"{API}/login",
                json={"email": email, "password": "password123"},
            )

        assert resp.status_code == 200
        mock_grant.assert_called_once()

    def test_does_not_grant_credits_for_returning_user(self, anon_client):
        email = f"returning-{uuid.uuid4()}@example.com"
        supa_resp = _supa_response(email)
        mock_grant = MagicMock()

        with _patch_login(supa_resp, is_new=False, grant_mock=mock_grant):
            resp = anon_client.post(
                f"{API}/login",
                json={"email": email, "password": "password123"},
            )

        assert resp.status_code == 200
        mock_grant.assert_not_called()


# ── Refresh ────────────────────────────────────────────────────────────────

class TestRefreshGrantsCreditsOnFirstRefresh:
    """
    Edge case: a user calls /refresh before /login (token recovered from
    storage after email confirmation).  Credits must be granted on is_new=True.
    """

    def test_grants_credits_when_user_is_new(self, anon_client):
        email = f"refresh-new-{uuid.uuid4()}@example.com"
        supa_resp = _supa_response(email)
        mock_grant = MagicMock()

        with _patch_refresh(supa_resp, is_new=True, grant_mock=mock_grant):
            resp = anon_client.post(
                f"{API}/refresh",
                json={"refresh_token": "old-tok"},
            )

        assert resp.status_code == 200
        mock_grant.assert_called_once()

    def test_does_not_grant_credits_for_returning_user(self, anon_client):
        email = f"refresh-returning-{uuid.uuid4()}@example.com"
        supa_resp = _supa_response(email)
        mock_grant = MagicMock()

        with _patch_refresh(supa_resp, is_new=False, grant_mock=mock_grant):
            resp = anon_client.post(
                f"{API}/refresh",
                json={"refresh_token": "old-tok"},
            )

        assert resp.status_code == 200
        mock_grant.assert_not_called()


# ── Forgot password ────────────────────────────────────────────────────────

class TestForgotPassword:
    """
    /forgot-password must always answer 204 (no user enumeration) but a
    Supabase failure must be visible in the log (#171).
    """

    def _run(self, anon_client, side_effect=None):
        app.dependency_overrides[get_settings] = _settings_stub
        try:
            with patch(_SUPA) as mock_factory:
                mock_supabase = MagicMock()
                mock_supabase.reset_password_request.side_effect = side_effect
                mock_factory.return_value = mock_supabase
                resp = anon_client.post(
                    f"{API}/forgot-password",
                    json={"email": "someone@example.com",
                          "redirect_to": "https://app.example/reset-password"},
                )
            return resp, mock_supabase
        finally:
            app.dependency_overrides.pop(get_settings, None)

    def test_success_returns_204_and_passes_redirect(self, anon_client):
        resp, supa = self._run(anon_client)
        assert resp.status_code == 204
        supa.reset_password_request.assert_called_once_with(
            "someone@example.com", "https://app.example/reset-password"
        )

    def test_supabase_failure_still_204_but_logged(self, anon_client, caplog):
        with caplog.at_level("WARNING", logger="backend.app.api.auth"):
            resp, _ = self._run(
                anon_client, side_effect=RuntimeError("Error sending recovery email")
            )
        assert resp.status_code == 204
        assert any(
            "Password reset email failed" in r.getMessage()
            and "Error sending recovery email" in r.getMessage()
            for r in caplog.records
        )
