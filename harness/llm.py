"""Direct Messages API adapter. No agent SDK/tool runner/framework."""
from __future__ import annotations
import asyncio
import os
import random

from .config import deepseek_endpoint, require_flash_model


class RetryableAPIError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"retryable API status {status}")


class UncertainAPIError(RuntimeError):
    """A response may have been billed; retain its budget reservation."""


class NonRetryableAPIError(RuntimeError):
    """Retain the HTTP status without exposing provider bodies or credentials."""
    def __init__(self, status):
        self.status = status
        super().__init__(f"non-retryable API status {status}")


class AnthropicClient:
    def __init__(self, timeout=90, *, base_url=None):
        import anthropic
        api_key = os.environ.get("DEEPSEEK_API_KEY")
        if not api_key:
            raise ValueError("DEEPSEEK_API_KEY is not configured in the controller environment")
        self.sdk = anthropic.AsyncAnthropic(api_key=api_key, max_retries=0,
                                            timeout=timeout, base_url=deepseek_endpoint(base_url))

    async def create(self, **payload):
        import anthropic
        require_flash_model(payload.get("model"))
        try:
            response = await self.sdk.messages.create(**payload)
            data = response.model_dump(mode="json", exclude_none=True)
            return {k: data[k] for k in ("id", "content", "stop_reason", "usage")}
        except anthropic.APIStatusError as error:
            if error.status_code == 429 or error.status_code >= 500:
                raise RetryableAPIError(error.status_code) from None
            raise NonRetryableAPIError(error.status_code) from None
        except tuple(item for item in (getattr(anthropic, "APITimeoutError", None),
                                        anthropic.APIConnectionError) if item is not None):
            raise UncertainAPIError("connection failed before a response body") from None

    async def close(self):
        await self.sdk.close()


async def request_with_retry(client, payload, attempts=5, sleep=asyncio.sleep, jitter=random.random, on_retry=None):
    for attempt in range(attempts):
        try:
            return await client.create(**payload)
        except RetryableAPIError as error:
            if on_retry:
                on_retry({"attempt": attempt + 1, "status": error.status})
            if attempt + 1 == attempts:
                raise
            await sleep(min(30, 2**attempt) + jitter())


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    async def create(self, **payload):
        import copy
        self.requests.append(copy.deepcopy(payload))
        if not self.responses:
            raise RuntimeError("fake client has no scripted response")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def fake_response(*calls, text=None, usage=None):
    content = [{"type": "tool_use", "id": identifier, "name": name, "input": arguments} for identifier, name, arguments in calls]
    if text:
        content.insert(0, {"type": "text", "text": text})
    return {"id": "fake", "content": content, "stop_reason": "tool_use" if calls else "end_turn",
            "usage": usage or {"input_tokens": 10, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}
