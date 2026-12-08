"""
backend/tests/unit/test_supabase_client.py

Guards the auth flow type of the public Supabase client (#171).

supabase-py >= 2.3x defaults ``ClientOptions.flow_type`` to ``"pkce"``,
which makes password-recovery redirects carry ``?code=`` instead of the
``#access_token=...`` fragment the frontend reset page reads.  The client
must therefore be created with the implicit flow explicitly.
"""

from unittest.mock import MagicMock, patch

import pytest

from backend.app.clients.supabase_client import SupabaseClientWrapper


def test_public_client_uses_implicit_flow():
    client = SupabaseClientWrapper(url="https://x.supabase.co", anon_key="anon")
    with patch("supabase.create_client") as create_client:
        create_client.return_value = MagicMock()
        client._get_client()

    create_client.assert_called_once()
    args, kwargs = create_client.call_args
    assert args == ("https://x.supabase.co", "anon")
    assert kwargs["options"].flow_type == "implicit"


def test_public_client_is_cached():
    client = SupabaseClientWrapper(url="https://x.supabase.co", anon_key="anon")
    with patch("supabase.create_client") as create_client:
        create_client.return_value = MagicMock()
        first = client._get_client()
        second = client._get_client()
    assert first is second
    create_client.assert_called_once()


def test_missing_config_raises():
    with pytest.raises(RuntimeError):
        SupabaseClientWrapper()._get_client()
