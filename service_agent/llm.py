"""LLM access: one OpenAI-compatible client (Gemini endpoint by default), a model fallback chain,
a client-side rate limiter, and token/cost accounting.

The chain is: primary model -> fallback model -> (caller's) deterministic path.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Callable

# USD per 1M tokens (input, output). Free-tier calls cost nothing; these list prices let us report
# what a conversation WOULD cost on a paid tier. ASSUMED values: confirm on the provider's price page.
PRICES_PER_MTOK = {
    "gemini-3.5-flash": (0.50, 3.00),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.1-flash-lite": (0.10, 0.40),
    "gemini-4-hydrogen": (0.10, 0.40),
}
DEFAULT_PRICE = (0.50, 3.00)


class LLMError(Exception):
    pass


@dataclass
class LLMResult:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int

    @property
    def cost_usd(self) -> float:
        pin, pout = PRICES_PER_MTOK.get(self.model, DEFAULT_PRICE)
        return (self.input_tokens * pin + self.output_tokens * pout) / 1_000_000


class RateLimiter:
    """Spaces calls at least 60/rpm seconds apart across all threads (free-tier quota is per minute)."""

    def __init__(self, rpm: int):
        self.interval = 60.0 / max(rpm, 1)
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            slot = max(now, self._next)
            self._next = slot + self.interval
        time.sleep(max(0.0, slot - now))


class OpenAICompatModel:
    def __init__(self, model: str, base_url: str, api_key: str, timeout_s: float, limiter: RateLimiter,
                 reasoning_effort: str | None = None):
        from openai import OpenAI
        self.model = model
        # Thinking models spend output budget on reasoning first; "minimal" keeps routing and wording fast.
        self.reasoning_effort = reasoning_effort
        # One SDK retry for a blip; after that, fail over to the next model fast instead of waiting
        # out a rate limit (a 429 on the free tier can mean the quota is gone for the day).
        self._client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout_s, max_retries=1)
        self._limiter = limiter

    def complete_json(self, system: str, user: str, max_tokens: int = 1500) -> LLMResult:
        self._limiter.wait()
        start = time.perf_counter()
        try:
            resp = self._client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                response_format={"type": "json_object"},
                temperature=0,
                max_tokens=max_tokens,
                **({"reasoning_effort": self.reasoning_effort} if self.reasoning_effort else {}),
            )
        except Exception as exc:  # openai.APIError family, timeouts, connection errors
            raise LLMError(f"{self.model}: {type(exc).__name__}: {str(exc)[:200]}") from exc
        choice = resp.choices[0]
        if choice.finish_reason == "length":  # truncated JSON is useless: let the chain try the next model
            raise LLMError(f"{self.model}: output truncated at max_tokens={max_tokens}")
        text = choice.message.content or ""
        usage = resp.usage
        return LLMResult(text, self.model, getattr(usage, "prompt_tokens", 0) or 0,
                         getattr(usage, "completion_tokens", 0) or 0,
                         int((time.perf_counter() - start) * 1000))


@dataclass
class Attempt:
    model: str
    ok: bool
    error: str | None
    result: LLMResult | None


class ModelChain:
    """Try each model in order. `disabled` simulates an outage of named models (fault injection)."""

    def __init__(self, models: list, disabled: set[str] | None = None):
        self.models = models
        self.disabled = disabled or set()

    @property
    def primary(self) -> str | None:
        return self.models[0].model if self.models else None

    def complete_json(self, system: str, user: str, max_tokens: int = 1500) -> tuple[LLMResult | None, list[Attempt]]:
        attempts: list[Attempt] = []
        for m in self.models:
            if m.model in self.disabled:
                attempts.append(Attempt(m.model, False, "simulated outage", None))
                continue
            try:
                r = m.complete_json(system, user, max_tokens)
                attempts.append(Attempt(m.model, True, None, r))
                return r, attempts
            except LLMError as exc:
                attempts.append(Attempt(m.model, False, str(exc), None))
        return None, attempts


class ScriptedModel:
    """Test double: answers with a function of (system, user). No network."""

    def __init__(self, model: str, fn: Callable[[str, str], str | dict]):
        self.model = model
        self.fn = fn
        self.calls: list[tuple[str, str]] = []

    def complete_json(self, system: str, user: str, max_tokens: int = 1500) -> LLMResult:
        self.calls.append((system, user))
        out = self.fn(system, user)
        if isinstance(out, Exception):
            raise LLMError(str(out))
        text = out if isinstance(out, str) else json.dumps(out)
        return LLMResult(text, self.model, len(system + user) // 4, len(text) // 4, 1)


def build_chain(settings) -> ModelChain:
    if settings.llm_mode != "live" or not settings.llm_api_key:
        return ModelChain([])
    limiter = RateLimiter(settings.llm_rpm)
    specs = [(settings.primary_model, settings.reasoning_effort)]
    if settings.fallback_model:
        specs.append((settings.fallback_model, settings.fallback_reasoning_effort))
    return ModelChain([OpenAICompatModel(name, settings.llm_base_url, settings.llm_api_key,
                                         settings.llm_timeout_s, limiter, effort)
                       for name, effort in specs])
