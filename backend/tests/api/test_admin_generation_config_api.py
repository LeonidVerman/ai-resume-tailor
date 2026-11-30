"""
backend/tests/api/test_admin_generation_config_api.py

Per-task model configuration on GET/PUT /admin/generation-config.
"""

from sqlalchemy import select

from backend.app.db.models.admin_config import AdminConfig
from backend.app.schemas.admin import AVAILABLE_MODELS

URL = "/api/v1/admin/generation-config"


class TestGetGenerationConfig:
    def test_returns_all_task_models_and_available_list(self, admin_client):
        r = admin_client.get(URL)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["simple_model"] == "gpt-6.1-terra"
        assert body["assess_model"] == "gpt-5.2"
        assert body["classification_model"] == "gpt-6-luna"
        assert body["autofill_model"] == "gpt-6.1-terra"
        assert body["available_models"] == AVAILABLE_MODELS
        assert "gpt-6.1-terra" in body["available_models"]

    def test_requires_admin(self, client):
        assert client.get(URL).status_code == 403


class TestPutGenerationConfig:
    def test_updates_each_model_independently(self, admin_client, db):
        r = admin_client.put(URL, json={"assess_model": "gpt-6.2-sol"})
        assert r.status_code == 200, r.text
        r = admin_client.put(URL, json={"classification_model": "gpt-6.1-terra"})
        assert r.status_code == 200, r.text
        r = admin_client.put(URL, json={"autofill_model": "gpt-6-luna"})
        assert r.status_code == 200, r.text

        cfg = db.execute(select(AdminConfig)).scalars().first()
        assert cfg.assess_model == "gpt-6.2-sol"
        assert cfg.classification_model == "gpt-6.1-terra"
        assert cfg.autofill_model == "gpt-6-luna"
        # untouched field keeps its default
        assert cfg.simple_model == "gpt-6.1-terra"

    def test_round_trips_through_get(self, admin_client):
        admin_client.put(URL, json={"simple_model": "gpt-6.2-sol", "autofill_model": "gpt-6.2-sol"})
        body = admin_client.get(URL).json()
        assert body["simple_model"] == "gpt-6.2-sol"
        assert body["autofill_model"] == "gpt-6.2-sol"
        assert body["assess_model"] == "gpt-5.2"

    def test_model_names_are_trimmed(self, admin_client, db):
        r = admin_client.put(URL, json={"classification_model": "  gpt-6-luna  "})
        assert r.status_code == 200, r.text
        cfg = db.execute(select(AdminConfig)).scalars().first()
        assert cfg.classification_model == "gpt-6-luna"

    def test_empty_model_name_rejected(self, admin_client):
        for field in ("simple_model", "assess_model", "classification_model", "autofill_model"):
            r = admin_client.put(URL, json={field: "   "})
            assert r.status_code == 422, (field, r.text)
            assert field in r.json()["detail"]
