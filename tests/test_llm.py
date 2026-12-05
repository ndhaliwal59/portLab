"""Exercise the real SDK against an in-memory HTTP transport; never call a provider."""
import asyncio
import json

import anthropic
import httpx
import pytest

from harness.config import load_config
from harness.llm import AnthropicClient, NonRetryableAPIError


def test_sdk_status_error_does_not_expose_provider_body(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-controller-key")
    sdk_class = anthropic.AsyncAnthropic
    def respond(_request):
        return httpx.Response(400, json={"type": "error", "error": {
            "type": "invalid_request_error", "message": "provider echoed fake-controller-key"}})
    monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda **kwargs:
        sdk_class(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond))))
    async def exercise():
        client = AnthropicClient(base_url=None)
        try:
            with pytest.raises(NonRetryableAPIError) as caught:
                await client.create(model="deepseek-flash", max_tokens=16,
                                    messages=[{"role": "user", "content": "offline"}])
            assert caught.value.status == 400
            assert str(caught.value) == "non-retryable API status 400"
        finally:
            await client.close()
    asyncio.run(exercise())


def test_deepseek_sdk_routing_and_usage(monkeypatch):
    config = load_config()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-controller-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "wrong-provider-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://wrong-provider.invalid")
    sdk_class = anthropic.AsyncAnthropic
    seen = []

    def respond(request):
        seen.append(request)
        payload = json.loads(request.content)
        assert payload["model"] == "deepseek-flash"
        return httpx.Response(200, json={
            "id": "offline-message", "type": "message", "role": "assistant",
            "model": payload["model"], "stop_reason": "end_turn", "stop_sequence": None,
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 5,
                      "cache_creation_input_tokens": 0},
        })

    def sdk(**kwargs):
        return sdk_class(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(anthropic, "AsyncAnthropic", sdk)

    async def exercise():
        client = AnthropicClient(base_url=config["api"]["base_url"])
        try:
            for invalid in ({"model": "deepseek-v4-pro"}, {"model": "claude-opus"}, {}):
                with pytest.raises(ValueError, match="must use deepseek-flash"):
                    await client.create(**invalid, max_tokens=16, messages=[])
            assert seen == []
            for model in config["models"].values():
                response = await client.create(model=model, max_tokens=16,
                                               messages=[{"role": "user", "content": "offline"}])
                assert response["usage"]["cache_read_input_tokens"] == 5
                assert response["stop_reason"] == "end_turn"
        finally:
            await client.close()

    asyncio.run(exercise())
    assert config["models"]["performance"] == "deepseek-flash"
    assert config["api"]["thinking"] == "enabled"
    assert len(seen) == len(config["models"])
    for request in seen:
        assert str(request.url) == "https://api.deepseek.com/anthropic/v1/messages"
        assert request.headers["x-api-key"] == "fake-controller-key"


@pytest.mark.parametrize("model_line", ['reviewer = "deepseek-v4-pro"', 'reviewer = "claude-opus"', ''])
def test_worker_config_requires_exact_flash_model(tmp_path, model_line):
    from pathlib import Path

    default = Path(__file__).resolve().parents[1] / "harness/config.toml"
    custom = tmp_path / "worker-config.toml"
    custom.write_text(default.read_text().replace('reviewer = "deepseek-flash"', model_line, 1))
    with pytest.raises(ValueError, match="reviewer must use deepseek-flash"):
        load_config(custom)
