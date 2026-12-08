"""
backend/tests/api/test_smoke_api.py

Production smoke test support:
- smoke-test token accepted by verify_turnstile (without calling Cloudflare)
- DELETE /smoke/account deletes only the configured smoke-test account
"""

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app.config import Settings, get_settings
from backend.app.constants import ROLE_ADMIN
from backend.app.db.models.legal import UserLegalStatus
from backend.app.db.models.user import User
from backend.app.dependencies import get_db_session
from backend.app.main import app
from backend.app.services import guest_service as gs
from backend.tests.conftest import _make_user

SECRET = "smoke-secret-value"
EMAIL = "smoke@example.com"
URL = "/api/v1/smoke/account"


def _settings(**overrides) -> Settings:
    base = dict(
        app_env="production",
        turnstile_secret="real-turnstile-secret",
        smoke_test_secret=SECRET,
        smoke_test_email=EMAIL,
    )
    base.update(overrides)
    return Settings(**base)


class _FakeSupabase:
    def __init__(self, fail=False, orphan_id=None):
        self.deleted = []
        self._fail = fail
        self._orphan_id = orphan_id
        self.looked_up = []

    def find_user_id_by_email(self, email):
        if self._fail:
            raise RuntimeError("supabase down")
        self.looked_up.append(email)
        return self._orphan_id

    def delete_user(self, user_id):
        if self._fail:
            raise RuntimeError("supabase down")
        self.deleted.append(user_id)


@pytest.fixture()
def fake_supabase(monkeypatch):
    import backend.app.clients.supabase_client as sc

    fake = _FakeSupabase()
    monkeypatch.setattr(sc, "make_supabase_client_from_settings", lambda: fake)
    return fake


def _client(db, settings):
    app.dependency_overrides.clear()

    def _db_override():
        yield db

    app.dependency_overrides[get_db_session] = _db_override
    app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def smoke_client(db):
    with _client(db, _settings()) as c:
        yield c
    app.dependency_overrides.clear()


class TestSmokeTurnstileToken:
    def test_smoke_token_passes_without_calling_cloudflare(self, monkeypatch):
        import httpx

        def _no_network(*a, **k):
            raise AssertionError("Cloudflare must not be called")

        monkeypatch.setattr(httpx, "post", _no_network)
        gs.verify_turnstile(SECRET, "1.2.3.4", _settings())

    def test_other_token_still_verified(self, monkeypatch):
        import httpx

        class _Resp:
            def json(self):
                return {"success": False}

        monkeypatch.setattr(httpx, "post", lambda *a, **k: _Resp())
        with pytest.raises(HTTPException) as exc:
            gs.verify_turnstile("wrong", "1.2.3.4", _settings())
        assert exc.value.status_code == 403

    def test_empty_secret_never_matches_empty_token(self, monkeypatch):
        import httpx

        class _Resp:
            def json(self):
                return {"success": False}

        monkeypatch.setattr(httpx, "post", lambda *a, **k: _Resp())
        with pytest.raises(HTTPException):
            gs.verify_turnstile("", "1.2.3.4", _settings(smoke_test_secret=""))


class TestSmokeAccountDelete:
    def test_disabled_returns_404(self, db):
        for overrides in ({"smoke_test_secret": ""}, {"smoke_test_email": ""}):
            with _client(db, _settings(**overrides)) as c:
                r = c.delete(URL, headers={"X-Smoke-Secret": SECRET})
            app.dependency_overrides.clear()
            assert r.status_code == 404

    def test_wrong_or_missing_secret_rejected(self, smoke_client, db):
        user = _make_user(db, EMAIL)
        assert smoke_client.delete(URL).status_code == 401
        r = smoke_client.delete(URL, headers={"X-Smoke-Secret": "nope"})
        assert r.status_code == 401
        assert db.get(User, user.id) is not None

    def test_no_account_is_a_noop(self, smoke_client, db, fake_supabase):
        other = _make_user(db, "real-user@example.com")
        r = smoke_client.delete(URL, headers={"X-Smoke-Secret": SECRET})
        assert r.status_code == 200 and r.json() == {"deleted": False}
        assert db.get(User, other.id) is not None
        assert fake_supabase.deleted == []

    def test_supabase_only_account_deleted(self, smoke_client, db, monkeypatch):
        """Registered but never logged in: no local row, Supabase user exists."""
        import backend.app.clients.supabase_client as sc

        fake = _FakeSupabase(orphan_id="sb-orphan-id")
        monkeypatch.setattr(sc, "make_supabase_client_from_settings", lambda: fake)
        other = _make_user(db, "real-user@example.com")
        r = smoke_client.delete(URL, headers={"X-Smoke-Secret": SECRET})
        assert r.status_code == 200 and r.json() == {"deleted": True}
        assert fake.looked_up == [EMAIL]
        assert fake.deleted == ["sb-orphan-id"]
        assert db.get(User, other.id) is not None

    def test_supabase_lookup_failure_is_502(self, smoke_client, db, monkeypatch):
        import backend.app.clients.supabase_client as sc

        monkeypatch.setattr(
            sc, "make_supabase_client_from_settings",
            lambda: _FakeSupabase(fail=True),
        )
        r = smoke_client.delete(URL, headers={"X-Smoke-Secret": SECRET})
        assert r.status_code == 502

    def test_deletes_only_the_smoke_account(self, smoke_client, db, fake_supabase):
        other = _make_user(db, "real-user@example.com")
        smoke = _make_user(db, EMAIL)
        smoke.supabase_user_id = "sb-smoke-id"
        db.flush()
        smoke_id = smoke.id

        r = smoke_client.delete(URL, headers={"X-Smoke-Secret": SECRET})
        assert r.status_code == 200 and r.json() == {"deleted": True}
        db.expire_all()
        assert db.get(User, smoke_id) is None
        assert db.get(UserLegalStatus, smoke_id) is None
        assert db.get(User, other.id) is not None
        assert db.get(UserLegalStatus, other.id) is not None
        assert fake_supabase.deleted == ["sb-smoke-id"]

    def test_admin_account_refused(self, smoke_client, db, fake_supabase):
        admin = _make_user(db, EMAIL, role=ROLE_ADMIN)
        r = smoke_client.delete(URL, headers={"X-Smoke-Secret": SECRET})
        assert r.status_code == 409
        assert db.get(User, admin.id) is not None
        assert fake_supabase.deleted == []

    def test_supabase_failure_aborts(self, smoke_client, db, monkeypatch):
        import backend.app.clients.supabase_client as sc

        monkeypatch.setattr(
            sc, "make_supabase_client_from_settings",
            lambda: _FakeSupabase(fail=True),
        )
        user = _make_user(db, EMAIL)
        user.supabase_user_id = "sb-smoke-id"
        db.flush()
        r = smoke_client.delete(URL, headers={"X-Smoke-Secret": SECRET})
        assert r.status_code == 502
