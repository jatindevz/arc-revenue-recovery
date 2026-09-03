"""LLM transport: OpenAI-compatible chat completions.

Design constraints that shaped this file:

* **Degradation, not exceptions.** Every method returns ``None`` on failure. The
  LLM is an enrichment path, and a provider outage must not stop a recovery run.
  A batch that would have recovered money should not be lost to a 503 from a
  model API.
* **Hard call budget.** ``max_calls_per_batch`` is enforced in-process. Without
  it, one pathological fixture turns into an unbounded bill.
* **Cache on a content key.** Diagnosis prompts repeat heavily — the same unknown
  error string recurs across hundreds of events. Caching converts that from N
  calls to one. It matters more than usual with the configured endpoint, which
  prepends a large fixed system prefix, making every call cost roughly the same
  regardless of how short the actual question is.
* **No PII in prompts.** Callers pass error codes, amounts and classes. Phone
  numbers, emails and names never reach the model; the outbox renders contact
  details locally after generation.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

logger = logging.getLogger("arc.llm")

_RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}


@dataclass
class LLMUsage:
    calls: int = 0
    cache_hits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    errors: int = 0
    budget_denials: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "calls": self.calls,
            "cache_hits": self.cache_hits,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "errors": self.errors,
            "budget_denials": self.budget_denials,
        }


class CacheBackend(Protocol):
    def get(self, key: str) -> str | None: ...
    def put(self, key: str, value: str, model: str, tokens: int) -> None: ...


class NullCache:
    def get(self, key: str) -> str | None:
        return None

    def put(self, key: str, value: str, model: str, tokens: int) -> None:
        return None


class SqliteCache:
    """Persistent cache over the ``llm_cache`` table.

    Persisting across runs is the point: a reviewer's second ``make demo`` costs
    nothing and produces byte-identical diagnoses, which also makes the golden
    evaluation reproducible.
    """

    def __init__(self, store: Any) -> None:
        self.store = store

    def get(self, key: str) -> str | None:
        row = self.store.one("SELECT response FROM llm_cache WHERE cache_key = ?", (key,))
        return row["response"] if row else None

    def put(self, key: str, value: str, model: str, tokens: int) -> None:
        from arc.store import utcnow

        self.store.execute(
            "INSERT OR REPLACE INTO llm_cache (cache_key, response, model, tokens, created_at)"
            " VALUES (?,?,?,?,?)",
            (key, value, model, tokens, utcnow().isoformat()),
        )


def extract_json(text: str) -> dict[str, Any] | None:
    """Pull a JSON object out of a model response.

    Models wrap JSON in prose or fences even when told not to. Rather than
    tightening the prompt and hoping, this tolerates the three shapes actually
    observed: bare JSON, fenced JSON, and JSON with a sentence before it.
    Returns ``None`` if nothing parses — never a partial guess.
    """
    if not text:
        return None
    candidate = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", candidate, re.DOTALL)
    if fenced:
        candidate = fenced.group(1)
    else:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start == -1 or end <= start:
            return None
        candidate = candidate[start : end + 1]
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class LLMClient:
    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str,
        model: str,
        timeout: float = 45.0,
        max_calls: int = 250,
        cache: CacheBackend | None = None,
        max_retries: int = 3,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_calls = max_calls
        self.cache = cache or NullCache()
        self.max_retries = max_retries
        self.usage = LLMUsage()

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _cache_key(self, messages: list[dict[str, str]], temperature: float) -> str:
        blob = json.dumps(
            {"m": self.model, "t": temperature, "msgs": messages},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(blob.encode()).hexdigest()

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 400,
        use_cache: bool = True,
    ) -> str | None:
        if not self.available:
            return None

        key = self._cache_key(messages, temperature)
        if use_cache:
            hit = self.cache.get(key)
            if hit is not None:
                self.usage.cache_hits += 1
                return hit

        if self.usage.calls >= self.max_calls:
            self.usage.budget_denials += 1
            logger.warning("llm call budget exhausted (%d); degrading to rules", self.max_calls)
            return None

        import httpx

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        for attempt in range(self.max_retries):
            try:
                self.usage.calls += 1
                response = httpx.post(
                    f"{self.base_url}/chat/completions",
                    json=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
                if response.status_code in _RETRY_STATUS:
                    raise httpx.HTTPStatusError(
                        f"retryable status {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                response.raise_for_status()
                body = response.json()
                text = (body.get("choices") or [{}])[0].get("message", {}).get("content")
                usage = body.get("usage") or {}
                prompt_tokens = int(usage.get("prompt_tokens") or 0)
                completion_tokens = int(usage.get("completion_tokens") or 0)
                self.usage.prompt_tokens += prompt_tokens
                self.usage.completion_tokens += completion_tokens
                if text and use_cache:
                    self.cache.put(key, text, self.model, prompt_tokens + completion_tokens)
                return text
            except Exception as exc:
                self.usage.errors += 1
                if attempt == self.max_retries - 1:
                    logger.warning("llm call failed after %d attempts: %s", self.max_retries, exc)
                    return None
                # Full jitter: retrying a rate-limited provider on a fixed
                # schedule just recreates the burst that caused the 429.
                time.sleep(random.uniform(0, 2**attempt))
        return None

    def complete_json(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.0,
        max_tokens: int = 400,
    ) -> dict[str, Any] | None:
        text = self.complete(messages, temperature=temperature, max_tokens=max_tokens)
        return extract_json(text) if text else None


class StubLLMClient(LLMClient):
    """Offline stand-in used by the test suite and by runs without a key.

    Returns ``None`` from every call, which exercises the degradation path
    rather than bypassing it. The suite therefore proves the pipeline is correct
    with the model absent, which is the state it will be in during any provider
    incident.
    """

    def __init__(self) -> None:
        super().__init__(api_key=None, base_url="", model="stub")

    @property
    def available(self) -> bool:
        return False
