"""A thin client for Anthropic's Messages API (tool use). Swappable in tests."""
from __future__ import annotations

import httpx
from django.conf import settings

API = "https://api.anthropic.com/v1/messages"


class LLMError(Exception):
    pass


class AnthropicClient:
    def __init__(self, api_key: str | None = None, model: str | None = None, timeout: float = 45):
        self.api_key = api_key or settings.ANTHROPIC_API_KEY
        self.model = model or settings.ASSISTANT_MODEL
        self.timeout = timeout

    def create(self, *, system: str, messages: list, tools: list, max_tokens: int = 900) -> dict:
        tools = [dict(t) for t in tools]
        if tools:
            tools[-1]["cache_control"] = {"type": "ephemeral"}  # tools + rules are the same every call
        body = {"model": self.model, "max_tokens": max_tokens, "messages": messages, "tools": tools,
                "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]}
        try:
            r = httpx.post(API, json=body, timeout=self.timeout, headers={
                "x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        except httpx.HTTPError as e:
            raise LLMError(f"network: {e}") from e
        if r.status_code >= 400:
            raise LLMError(f"{r.status_code}: {r.text[:300]}")
        return r.json()


_client = None


def get_client():
    global _client
    if _client is None:
        _client = AnthropicClient()
    return _client


def set_client(client) -> None:
    """Tests swap in a fake."""
    global _client
    _client = client
