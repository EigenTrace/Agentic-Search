"""Shared Anthropic client wrapper with cost tracking + robust JSON parsing."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Any

from anthropic import APIConnectionError, APIStatusError, AsyncAnthropic

from config import (
    ANTHROPIC_API_KEY,
    LLM_MODEL,
    PRICE_INPUT_PER_MTOK,
    PRICE_OUTPUT_PER_MTOK,
)

logger = logging.getLogger(__name__)


# Per-model pricing (USD per 1M tokens). Keys are model-id prefixes; first match wins.
# Falls back to config defaults if no prefix matches.
MODEL_PRICING: dict[str, tuple[float, float]] = {
    "claude-haiku-5":   (0.1, 0.5),  # for prompts of up to 100,000 tokens
    "claude-haiku-4":   (1.0, 5.0),
    "claude-sonnet-4":  (3.0, 15.0),
    "claude-sonnet-5":  (2.0, 10.0),
    "claude-opus-4":    (15.0, 75.0),
}


def _price_for(model: str) -> tuple[float, float]:
    for prefix, prices in MODEL_PRICING.items():
        if model.startswith(prefix):
            return prices
    return (PRICE_INPUT_PER_MTOK, PRICE_OUTPUT_PER_MTOK)


class LimitReached(Exception):
    """A paid run was refused or stopped. The message is written for the visitor."""

    def __init__(self, message: str, retry_after: int = 3600) -> None:
        super().__init__(message)
        self.retry_after = retry_after  # seconds


class ServiceFailed(Exception):
    """The AI model or the web search did not work. The message is written for the visitor."""


class AnswerCutOff(Exception):
    """An answer was longer than allowed. `text` is the part that arrived."""

    def __init__(self, text: str) -> None:
        super().__init__("the answer was cut off")
        self.text = text


AI_NOT_SET_UP = "This site's AI service is not set up correctly. Please tell the site owner."
AI_NOT_WORKING = "The AI service is not working right now. Please try again later."
AI_DECLINED = "The AI service declined this question. Please try a different one."


@dataclass
class CostTracker:
    """Accumulates token usage / call counts so the UI can report cost.

    With `max_usd`, it also refuses any AI call that could take the run over that amount.
    """

    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    search_api_calls: int = 0
    pages_scraped: int = 0
    accumulated_cost: float = 0.0
    max_usd: float = math.inf
    held_usd: float = 0.0        # set aside for AI calls that are still running
    limit_reached: bool = False  # an AI call was refused because of max_usd

    def hold(self, model: str, prompt: str, max_tokens: int) -> float:
        """Set aside the most that one AI call can cost, or refuse the call."""
        price_in, price_out = _price_for(model)
        # A token is at least one byte long, so this errs on the high side.
        input_tokens = len(prompt.encode(errors="replace"))
        worst_case = (input_tokens * price_in + max_tokens * price_out) / 1_000_000
        if self.accumulated_cost + self.held_usd + worst_case > self.max_usd:
            self.limit_reached = True
            raise LimitReached("This search was stopped because it reached its cost limit.")
        self.held_usd += worst_case
        return worst_case

    def record_llm(self, model: str, input_t: int, output_t: int) -> None:
        self.llm_calls += 1
        self.input_tokens += input_t
        self.output_tokens += output_t
        pi, po = _price_for(model)
        self.accumulated_cost += input_t / 1_000_000 * pi + output_t / 1_000_000 * po

    @property
    def estimated_cost_usd(self) -> float:
        return self.accumulated_cost


_client: AsyncAnthropic | None = None


def get_client() -> AsyncAnthropic:
    global _client
    if _client is None:
        if not ANTHROPIC_API_KEY:
            logger.error("ANTHROPIC_API_KEY is not set")
            raise ServiceFailed(AI_NOT_SET_UP)
        _client = AsyncAnthropic(api_key=ANTHROPIC_API_KEY)
    return _client


# Room for a newer model to think before it writes its answer
THINKING_TOKENS = 4000


def _model_options(model: str, max_tokens: int) -> dict[str, Any]:
    if model.startswith("claude-haiku-4"):
        return {"max_tokens": max_tokens, "temperature": 0.0}
    # Newer models refuse `temperature`. They always think first, which counts toward
    # max_tokens, so ask for little thinking and leave room for it.
    return {
        "max_tokens": max_tokens + THINKING_TOKENS,
        "extra_body": {"output_config": {"effort": "low"}},
    }


async def call_llm(
    prompt: str,
    *,
    cost: CostTracker,
    max_tokens: int = 2000,
    system: str | None = None,
    model: str | None = None,
) -> str:
    """Issue a single LLM call and return the text body. Records token usage."""
    client = get_client()
    chosen_model = model or LLM_MODEL
    kwargs: dict[str, Any] = {
        "model": chosen_model,
        "messages": [{"role": "user", "content": prompt}],
        **_model_options(chosen_model, max_tokens),
    }
    if system:
        kwargs["system"] = system
    held = cost.hold(chosen_model, prompt + (system or ""), kwargs["max_tokens"])
    try:
        resp = await client.messages.create(**kwargs)
    except asyncio.CancelledError:
        # The visitor left. The provider may still charge for this call.
        cost.accumulated_cost += held
        raise
    except (APIStatusError, APIConnectionError) as e:
        raise _service_failure(chosen_model, e) from e
    finally:
        cost.held_usd -= held
    usage = getattr(resp, "usage", None)
    if usage is not None:
        cost.record_llm(chosen_model, usage.input_tokens, usage.output_tokens)
    if resp.stop_reason == "refusal":
        raise ServiceFailed(AI_DECLINED)
    text_parts = []
    for block in resp.content:
        if getattr(block, "type", None) == "text":
            text_parts.append(block.text)
    text = "".join(text_parts).strip()
    if resp.stop_reason == "max_tokens":
        logger.info(
            "An answer of model %s was cut off at %d tokens", chosen_model, kwargs["max_tokens"]
        )
        raise AnswerCutOff(text)
    return text


def _service_failure(model: str, error: Exception) -> ServiceFailed:
    # The library has already tried again where that could help.
    status = getattr(error, "status_code", None)
    if status in (400, 401, 402, 403, 404):
        logger.error(
            "The AI service refused a request for model %s. Check ANTHROPIC_API_KEY, the credit "
            "of its account, LLM_MODEL and EXTRACTOR_MODEL, and whether the model still exists. "
            "%s", model, error,
        )
        return ServiceFailed(AI_NOT_SET_UP)
    logger.warning("The AI service failed: %s", error)
    return ServiceFailed(AI_NOT_WORKING)


_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def parse_json_loose(text: str) -> Any:
    """Parse JSON from a model response, tolerating markdown fences and trailing prose."""
    text = text.strip()
    fence = _JSON_FENCE.search(text)
    if fence:
        text = fence.group(1).strip()
    # Try direct parse
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Try to locate the first balanced JSON array/object
    for opener, closer in (("[", "]"), ("{", "}")):
        start = text.find(opener)
        if start == -1:
            continue
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == opener:
                    depth += 1
                elif ch == closer:
                    depth -= 1
                    if depth == 0:
                        candidate = text[start : i + 1]
                        try:
                            return json.loads(candidate)
                        except json.JSONDecodeError:
                            break
    raise ValueError(f"Could not parse JSON from model output: {text[:200]!r}")
