"""
backend/tests/unit/test_openai_client.py

Request-shaping rules of OpenAIClient: token-limit kwarg and temperature
handling per model family (GPT-6 / o-series reject non-default temperature).
"""

from unittest.mock import MagicMock

import pytest

from backend.app.clients.openai_client import OpenAIClient, TokenUsage


def _client_with_mock_sdk():
    client = OpenAIClient(api_key="test")
    sdk = MagicMock()
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content='{"a": 1}'))]
    response.model = "resolved-model"
    response.usage = MagicMock(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    sdk.chat.completions.create.return_value = response
    client._client = sdk
    return client, sdk


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna", "o3-mini", "GPT-6-luna"])
def test_fixed_temperature_models_omit_temperature(model):
    client, sdk = _client_with_mock_sdk()
    client.complete([{"role": "user", "content": "hi"}], model=model, temperature=0.3, max_tokens=50)
    kwargs = sdk.chat.completions.create.call_args.kwargs
    assert "temperature" not in kwargs
    assert kwargs["max_completion_tokens"] == 50
    assert "max_tokens" not in kwargs


@pytest.mark.parametrize("model", ["gpt-5.2", "gpt-5.1"])
def test_gpt5_keeps_temperature_and_uses_max_completion_tokens(model):
    client, sdk = _client_with_mock_sdk()
    client.complete([{"role": "user", "content": "hi"}], model=model, temperature=0.3, max_tokens=50)
    kwargs = sdk.chat.completions.create.call_args.kwargs
    assert kwargs["temperature"] == 0.3
    assert kwargs["max_completion_tokens"] == 50


def test_gpt4o_keeps_temperature_and_uses_max_tokens():
    client, sdk = _client_with_mock_sdk()
    client.complete([{"role": "user", "content": "hi"}], model="gpt-4o-mini", temperature=0.1, max_tokens=50)
    kwargs = sdk.chat.completions.create.call_args.kwargs
    assert kwargs["temperature"] == 0.1
    assert kwargs["max_tokens"] == 50


def test_complete_json_passes_strict_schema_and_result_shape():
    client, sdk = _client_with_mock_sdk()
    schema = {"name": "t", "schema": {"type": "object"}}
    result = client.complete_json([{"role": "user", "content": "hi"}], json_schema=schema, model="gpt-6-luna")
    kwargs = sdk.chat.completions.create.call_args.kwargs
    assert kwargs["response_format"] == {"type": "json_schema", "json_schema": schema}
    assert result.content == '{"a": 1}'
    assert result.model == "resolved-model"
    assert result.usage.prompt_tokens == 10


def test_estimate_cost_knows_gpt6_tiers():
    usage = TokenUsage(prompt_tokens=1000, completion_tokens=1000)
    assert OpenAIClient.estimate_cost_usd(usage, "gpt-6-luna") == pytest.approx(0.0006)
    assert OpenAIClient.estimate_cost_usd(usage, "gpt-6.1-terra") == pytest.approx(0.006)
    assert OpenAIClient.estimate_cost_usd(usage, "gpt-5.2-2025-12-11") == pytest.approx(0.01575)
    assert OpenAIClient.estimate_cost_usd(usage, "unknown-model") == 0.0
