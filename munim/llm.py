"""Resilient LLM gateway (Groq, OpenAI-compatible API).

Reliability features, all observable in the trace:
  * per-call timeout, retries with exponential backoff + jitter, honours Retry-After
  * model fallback chain (e.g. gpt-oss-120b -> gpt-oss-20b -> qwen)
  * per-model circuit breaker (opens after N consecutive failures, half-opens after cool-down)
  * per-run token budget and a global daily token cap
  * strict JSON-schema output, validated again by pydantic in the calling agent
  * chaos mode: injects 429s, timeouts and malformed JSON to prove the above works
The gateway never decides anything; it only returns text or raises LLMUnavailable.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


class LLMUnavailable(Exception):
    """All models in the chain failed or the budget is spent. Callers must degrade, not guess."""


class BudgetExceeded(LLMUnavailable):
    pass


@dataclass
class Budget:
    max_tokens: int
    used: int = 0

    def charge(self, n: int) -> None:
        self.used += n

    def check(self, needed: int = 0) -> None:
        if self.used + needed > self.max_tokens:
            raise BudgetExceeded(f"run token budget spent ({self.used}/{self.max_tokens})")


@dataclass
class Breaker:
    threshold: int = 3
    cooldown_s: float = 30.0
    failures: int = 0
    opened_at: float | None = None

    def allow(self) -> bool:
        if self.opened_at is None:
            return True
        if time.monotonic() - self.opened_at >= self.cooldown_s:
            return True  # half-open: let one call through
        return False

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if self.allow() else "open"

    def success(self) -> None:
        self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = time.monotonic()


@dataclass
class Chaos:
    p_429: float = 0.0
    p_timeout: float = 0.0
    p_bad_json: float = 0.0

    @property
    def on(self) -> bool:
        return any((self.p_429, self.p_timeout, self.p_bad_json))


@dataclass
class LLMResult:
    content: str
    model: str
    tokens: int
    attempts: list[dict] = field(default_factory=list)
    latency_ms: int = 0


Transport = Callable[[dict, float], Awaitable[httpx.Response]]


class _Simulated(Exception):
    pass


class LLMGateway:
    def __init__(
        self,
        api_key: str | None = None,
        chain: list[str] | None = None,
        timeout_s: float = 25.0,
        retries_per_model: int = 2,
        daily_cap: int = 400_000,
        transport: Transport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.api_key = api_key if api_key is not None else os.environ.get("GROQ_API_KEY", "")
        self.chain = chain or ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]
        self.timeout_s = timeout_s
        self.retries = retries_per_model
        self.daily_cap = daily_cap
        self.daily_used = 0
        self.day = time.strftime("%Y-%m-%d")
        self.breakers: dict[str, Breaker] = {m: Breaker() for m in self.chain}
        self.chaos = Chaos()
        self._custom_transport = transport is not None
        self._transport = transport or self._http
        self._sleep = sleep
        self._client: httpx.AsyncClient | None = None

    # ---- transport ---------------------------------------------------------------
    async def _http(self, payload: dict, timeout: float) -> httpx.Response:
        if self._client is None:
            self._client = httpx.AsyncClient()
        return await self._client.post(
            GROQ_URL, json=payload, timeout=timeout,
            headers={"Authorization": f"Bearer {self.api_key}"},
        )

    @property
    def configured(self) -> bool:
        return bool(self.api_key) or self._custom_transport

    def status(self) -> dict:
        return {
            "configured": self.configured,
            "breakers": {m: b.state for m, b in self.breakers.items()},
            "daily_used": self.daily_used, "daily_cap": self.daily_cap,
            "chaos": vars(self.chaos),
        }

    def _roll_day(self) -> None:
        today = time.strftime("%Y-%m-%d")
        if today != self.day:
            self.day, self.daily_used = today, 0

    # ---- main entry ----------------------------------------------------------------
    async def complete(
        self,
        messages: list[dict],
        budget: Budget,
        schema: dict | None = None,
        models: list[str] | None = None,
        max_tokens: int = 1500,
        temperature: float = 0.0,
    ) -> LLMResult:
        if not self.configured:
            raise LLMUnavailable("no API key configured")
        self._roll_day()
        attempts: list[dict] = []
        t0 = time.monotonic()
        for model in models or self.chain:
            breaker = self.breakers.setdefault(model, Breaker())
            if not breaker.allow():
                attempts.append({"model": model, "outcome": "skipped: circuit open"})
                continue
            for attempt in range(self.retries + 1):
                budget.check(max_tokens // 4)
                if self.daily_used >= self.daily_cap:
                    raise BudgetExceeded("daily token cap reached")
                payload: dict[str, Any] = {
                    "model": model, "messages": messages,
                    "temperature": temperature, "max_completion_tokens": max_tokens,
                }
                if schema:
                    payload["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": "out", "strict": True, "schema": schema},
                    }
                started = time.monotonic()
                try:
                    content, tokens = await self._call_once(payload)
                except _Retryable as e:
                    breaker.failure()
                    attempts.append({"model": model, "attempt": attempt + 1, "outcome": str(e),
                                     "ms": int((time.monotonic() - started) * 1000)})
                    if attempt < self.retries and breaker.allow():
                        await self._sleep(e.retry_after or (0.5 * 2 ** attempt + random.random() * 0.3))
                        continue
                    break  # next model in chain
                except _Fatal as e:
                    attempts.append({"model": model, "attempt": attempt + 1, "outcome": str(e)})
                    break
                breaker.success()
                budget.charge(tokens)
                self.daily_used += tokens
                attempts.append({"model": model, "attempt": attempt + 1, "outcome": "ok",
                                 "tokens": tokens, "ms": int((time.monotonic() - started) * 1000)})
                return LLMResult(content, model, tokens, attempts, int((time.monotonic() - t0) * 1000))
        err = LLMUnavailable("all models failed")
        err.attempts = attempts  # type: ignore[attr-defined]
        raise err

    async def _call_once(self, payload: dict) -> tuple[str, int]:
        ch = self.chaos
        if ch.on:
            r = random.random()
            if r < ch.p_429:
                raise _Retryable("chaos: simulated 429 rate limit", retry_after=0.2)
            if r < ch.p_429 + ch.p_timeout:
                raise _Retryable("chaos: simulated timeout")
        try:
            resp = await self._transport(payload, self.timeout_s)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise _Retryable(f"network: {type(e).__name__}") from e
        if resp.status_code == 429 or resp.status_code >= 500:
            ra = resp.headers.get("retry-after")
            raise _Retryable(f"http {resp.status_code}", retry_after=min(float(ra), 8.0) if ra else None)
        if resp.status_code >= 400:
            raise _Fatal(f"http {resp.status_code}: {resp.text[:160]}")
        data = resp.json()
        content = data["choices"][0]["message"].get("content") or ""
        tokens = int(data.get("usage", {}).get("total_tokens", 0))
        if ch.on and random.random() < ch.p_bad_json:
            content = content[: max(1, len(content) // 2)]  # truncated JSON
        if payload.get("response_format"):
            try:
                json.loads(content)
            except ValueError:
                raise _Retryable("malformed JSON from model")
        return content, tokens

    async def classify_injection(self, text: str, budget: Budget) -> float | None:
        """P(prompt injection) from Meta Prompt Guard 2. None when unavailable."""
        if not self.configured:
            return None
        scores = []
        for chunk in _chunks(text, 600):
            try:
                res = await self.complete([{"role": "user", "content": chunk}], budget,
                                          models=["meta-llama/llama-prompt-guard-2-86m"], max_tokens=8)
                scores.append(float(res.content.strip()))
            except (LLMUnavailable, ValueError):
                return None
        return max(scores) if scores else 0.0


class _Retryable(Exception):
    def __init__(self, msg: str, retry_after: float | None = None):
        super().__init__(msg)
        self.retry_after = retry_after


class _Fatal(Exception):
    pass


def _chunks(text: str, size: int) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)] or [""]
