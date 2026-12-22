"""Stands in for Anthropic's API and follows the rules it documents as of December 2026.

The tests send requests to it through the real Anthropic library, so a request that the real
service would refuse is refused here too.
https://platform.claude.com/docs/en/about-claude/model-deprecations
"""
from __future__ import annotations

import json

import httpx
from anthropic import AsyncAnthropic

# Switched off on November 30, 2026
RETIRED = {"claude-sonnet-4-5", "claude-sonnet-4-5-20250929"}
# These models refuse a `temperature` other than 1 and think before they answer.
THINKING_MODELS = ("claude-sonnet-5", "claude-opus-5", "claude-haiku-5")
THINKING_TOKENS = 900


class AIService:
    def __init__(self, answer) -> None:
        self.answer = answer               # prompt -> text
        self.requests: list[dict] = []
        self.failing_status: int | None = None
        self.fails_for = lambda prompt: True
        self.stop_reason: str | None = None

    def client(self) -> AsyncAnthropic:
        transport = httpx.MockTransport(self._handle)
        return AsyncAnthropic(
            api_key="test-key-not-real",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=transport),
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        prompt, model = body["messages"][0]["content"], body["model"]
        if self.failing_status and self.fails_for(prompt):
            return _error(self.failing_status, "api_error", "internal details of the failure")
        if model in RETIRED:
            return _error(404, "not_found_error", f"model: {model}")

        text, content, used = self.answer(prompt), [], 0
        if model.startswith(THINKING_MODELS):
            if body.get("temperature", 1) != 1:
                return _error(400, "invalid_request_error", "temperature is not supported")
            content.append({"type": "thinking", "thinking": "", "signature": "x"})
            used = THINKING_TOKENS
        elif "output_config" in body:
            return _error(400, "invalid_request_error", "effort is not supported")
        # Thinking counts toward max_tokens. An answer that does not fit is cut off.
        room = max(0, body["max_tokens"] - used) * 4
        stop_reason = "end_turn" if len(text) <= room else "max_tokens"
        text = text[:room]
        content.append({"type": "text", "text": text})
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": model,
            "content": content, "stop_reason": self.stop_reason or stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": len(prompt) // 4, "output_tokens": used + len(text) // 4},
        })


def _error(status: int, kind: str, message: str) -> httpx.Response:
    return httpx.Response(
        status, json={"type": "error", "error": {"type": kind, "message": message}}
    )
