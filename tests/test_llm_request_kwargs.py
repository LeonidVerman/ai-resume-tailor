"""
tests/test_llm_request_kwargs.py

Per-model request shaping in tailor.core_generation.llm: GPT-6 and o-series
models reject any non-default temperature, gpt-5+ need max_completion_tokens.
"""

from unittest.mock import MagicMock, patch

import pytest

from tailor.config import METADATA_MODEL
from tailor.core_generation import llm


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna", "o3-mini"])
def test_temperature_omitted_for_fixed_temperature_models(model):
    assert llm.temperature_kwargs(model, 0.3) == {}


@pytest.mark.parametrize("model", ["gpt-5.2", "gpt-5.1", "gpt-4o-mini", "gpt-4.1"])
def test_temperature_kept_for_other_models(model):
    assert llm.temperature_kwargs(model, 0.3) == {"temperature": 0.3}


def test_temperature_none_is_omitted():
    assert llm.temperature_kwargs("gpt-5.2", None) == {}


def test_max_tokens_kwarg_by_family():
    assert llm._max_tokens_kwargs("gpt-6-luna", 10) == {"max_completion_tokens": 10}
    assert llm._max_tokens_kwargs("gpt-5.2", 10) == {"max_completion_tokens": 10}
    assert llm._max_tokens_kwargs("gpt-4o-mini", 10) == {"max_tokens": 10}
    assert llm._max_tokens_kwargs("gpt-6-luna", None) == {}


def test_extract_metadata_uses_configured_model_without_temperature_on_gpt6():
    sdk = MagicMock()
    sdk.chat.completions.create.return_value = MagicMock(
        choices=[MagicMock(message=MagicMock(content='{"company": "Acme", "job_title": "Dev"}'))]
    )
    with patch.object(llm, "get_client", return_value=sdk):
        meta = llm.extract_metadata_ai("some job text")
    kwargs = sdk.chat.completions.create.call_args.kwargs
    assert meta == {"company": "Acme", "job_title": "Dev"}
    assert kwargs["model"] == METADATA_MODEL
    if llm._FIXED_TEMPERATURE_RE.match(METADATA_MODEL):
        assert "temperature" not in kwargs
    else:
        assert kwargs["temperature"] == 0.2
