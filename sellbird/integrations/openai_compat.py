"""OpenAI-compatible chat completions client (OmniRoute, OpenRouter, free keys).

Designed for near-zero ($0-$5/mo) operation without paid Claude/Codex CLI
subscriptions:
- Configurable via OPENAI_COMPAT_BASE_URL, OPENAI_COMPAT_API_KEY, OPENAI_COMPAT_MODEL
- Explicit HTTP timeouts on every request
- Built-in request throttling (min interval between calls) for free-tier RPM limits
- Exponential backoff retries on 429 / 5xx / network timeouts (respects Retry-After)
- Optional comma-separated fallback models (OPENAI_COMPAT_FALLBACK_MODELS)
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

logger = logging.getLogger("sellbird.openai_compat")

DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MIN_INTERVAL_SECONDS = 1.0
MAX_RETRY_AFTER_SECONDS = 60.0
_RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
_FALLBACK_TRIGGER_CODES = {404, 429, 502, 503}


class OpenAICompatError(Exception):
    """Error raised by the OpenAI-compatible LLM client."""

    def __init__(self, message: str, *, kind: str = "transient", retryable: bool = True):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable


@dataclass
class OpenAICompatResult:
    text: str
    model: str = ""
    duration_ms: int = 0
    usage: dict[str, int] = field(default_factory=dict)


def _normalize_completions_url(base_url: str) -> str:
    url = (base_url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1") or url.endswith("/api/v1"):
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def _is_local_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in ("localhost", "127.0.0.1", "::1")


def _parse_models(primary: str, fallbacks: str) -> list[str]:
    models: list[str] = []
    for raw in [primary, *(fallbacks or "").split(",")]:
        item = (raw or "").strip()
        if item and item not in models:
            models.append(item)
    return models


def _retry_after_delay(response: httpx.Response, attempt: int, base: float = 2.0) -> float:
    raw = (response.headers.get("Retry-After") or "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return min(val, MAX_RETRY_AFTER_SECONDS)
        except ValueError:
            pass
    return min(base * (2 ** attempt) + random.uniform(0.1, 0.9), MAX_RETRY_AFTER_SECONDS)


class OpenAICompatClient:
    """Async client for any OpenAI-compatible ``/chat/completions`` API."""

    def __init__(
        self,
        *,
        base_url: str = "",
        api_key: str = "",
        model: str = "",
        fallback_models: str = "",
        timeout: float | None = None,
        min_interval_seconds: float | None = None,
    ):
        self.base_url = (base_url or os.getenv("OPENAI_COMPAT_BASE_URL", "")).strip()
        self.api_key = (api_key or os.getenv("OPENAI_COMPAT_API_KEY", "")).strip()
        self.model = (model or os.getenv("OPENAI_COMPAT_MODEL", "")).strip()
        self.fallback_models = (
            fallback_models or os.getenv("OPENAI_COMPAT_FALLBACK_MODELS", "")
        ).strip()

        if timeout is None:
            raw_to = os.getenv("OPENAI_COMPAT_TIMEOUT", "").strip()
            try:
                timeout = float(raw_to) if raw_to else DEFAULT_TIMEOUT_SECONDS
            except ValueError:
                timeout = DEFAULT_TIMEOUT_SECONDS
        self.timeout = max(5.0, float(timeout))

        if min_interval_seconds is None:
            raw_int = os.getenv("OPENAI_COMPAT_MIN_INTERVAL", "").strip()
            try:
                min_interval_seconds = float(raw_int) if raw_int else DEFAULT_MIN_INTERVAL_SECONDS
            except ValueError:
                min_interval_seconds = DEFAULT_MIN_INTERVAL_SECONDS
        self.min_interval_seconds = max(0.0, float(min_interval_seconds))

        self._endpoint = _normalize_completions_url(self.base_url)
        self._throttle_lock = asyncio.Lock()
        self._last_call_at = 0.0

    def fingerprint(self) -> tuple:
        return (self.base_url, self.model, bool(self.api_key), self.fallback_models)

    async def preflight(self) -> None:
        """Validate configuration without spending an inference call."""
        if not self._endpoint:
            raise OpenAICompatError(
                "OPENAI_COMPAT_BASE_URL is not set in .env.",
                kind="setup",
                retryable=False,
            )
        parsed = urlparse(self._endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise OpenAICompatError(
                f"OPENAI_COMPAT_BASE_URL '{self.base_url}' must be a valid http/https URL.",
                kind="setup",
                retryable=False,
            )
        if not self.model:
            raise OpenAICompatError(
                "OPENAI_COMPAT_MODEL is not set (and brain.model in sellbird.yaml is empty).",
                kind="setup",
                retryable=False,
            )
        if not self.api_key and not _is_local_url(self._endpoint):
            raise OpenAICompatError(
                "OPENAI_COMPAT_API_KEY is not set in .env.",
                kind="auth",
                retryable=False,
            )

    async def _throttle(self) -> None:
        if self.min_interval_seconds <= 0:
            return
        async with self._throttle_lock:
            now = time.monotonic()
            wait = self.min_interval_seconds - (now - self._last_call_at)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call_at = time.monotonic()

    async def run(
        self,
        prompt: str,
        *,
        timeout: float | None = None,
        expect_json: bool = False,
        max_retries: int = 2,
        system_prompt: str = "",
        temperature: float = 0.3,
    ) -> OpenAICompatResult:
        """Send one chat completion prompt with throttling, retries, and fallbacks."""
        await self.preflight()
        models = _parse_models(self.model, self.fallback_models)
        req_timeout = max(5.0, float(timeout or self.timeout))
        http_timeout = httpx.Timeout(
            connect=min(10.0, req_timeout),
            read=req_timeout,
            write=15.0,
            pool=10.0,
        )

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        last_err: OpenAICompatError | None = None
        async with httpx.AsyncClient(timeout=http_timeout) as client:
            # Each model gets its own retry budget. Breaking out of the inner
            # loop after exhausting retries moves on to the next fallback
            # instead of giving up after the primary model fails.
            for model_idx, model_name in enumerate(models):
                payload: dict = {
                    "model": model_name,
                    "messages": messages,
                    "temperature": temperature,
                }
                if expect_json:
                    payload["response_format"] = {"type": "json_object"}

                for attempt in range(max_retries + 1):
                    await self._throttle()
                    started = time.monotonic()
                    try:
                        resp = await client.post(
                            self._endpoint,
                            json=payload,
                            headers=headers,
                        )
                    except httpx.TimeoutException:
                        last_err = OpenAICompatError(
                            f"OpenAI-compatible request timed out after {req_timeout:.0f}s ({model_name}).",
                            kind="transient",
                            retryable=True,
                        )
                        if attempt < max_retries:
                            await asyncio.sleep(2.0 * (2 ** attempt))
                            continue
                        break
                    except httpx.TransportError as e:
                        last_err = OpenAICompatError(
                            f"OpenAI-compatible network error ({type(e).__name__}).",
                            kind="transient",
                            retryable=True,
                        )
                        if attempt < max_retries:
                            await asyncio.sleep(2.0 * (2 ** attempt))
                            continue
                        break

                    duration_ms = int((time.monotonic() - started) * 1000)

                    # Some endpoints reject response_format=json_object on certain models.
                    if (
                        resp.status_code == 400
                        and expect_json
                        and "response_format" in payload
                    ):
                        payload.pop("response_format", None)
                        continue

                    if resp.status_code in (401, 403):
                        raise OpenAICompatError(
                            f"OpenAI-compatible endpoint rejected credentials (HTTP {resp.status_code}).",
                            kind="auth",
                            retryable=False,
                        )

                    if resp.status_code in _RETRYABLE_STATUS_CODES:
                        kind = "rate_limit" if resp.status_code == 429 else "transient"
                        last_err = OpenAICompatError(
                            f"OpenAI-compatible endpoint returned HTTP {resp.status_code} for {model_name}.",
                            kind=kind,
                            retryable=True,
                        )
                        if attempt < max_retries:
                            delay = _retry_after_delay(resp, attempt)
                            logger.warning(
                                "OpenAI-compat HTTP %s on %s; retrying in %.1fs",
                                resp.status_code,
                                model_name,
                                delay,
                            )
                            await asyncio.sleep(delay)
                            continue
                        # Exhausted retries on this model — try fallback if available.
                        if resp.status_code in _FALLBACK_TRIGGER_CODES and model_idx + 1 < len(models):
                            logger.warning(
                                "OpenAI-compat model %s unavailable (%s); falling back to %s",
                                model_name,
                                resp.status_code,
                                models[model_idx + 1],
                            )
                        break

                    if resp.status_code == 404 and model_idx + 1 < len(models):
                        last_err = OpenAICompatError(
                            f"Model '{model_name}' not found (HTTP 404).",
                            kind="transient",
                            retryable=True,
                        )
                        logger.warning(
                            "Model %s returned 404; trying fallback %s",
                            model_name,
                            models[model_idx + 1],
                        )
                        break

                    if resp.status_code >= 400:
                        body_preview = (resp.text or "")[:200]
                        raise OpenAICompatError(
                            f"OpenAI-compatible request failed (HTTP {resp.status_code}): {body_preview}",
                            kind="transient",
                            retryable=False,
                        )

                    try:
                        data = resp.json()
                    except ValueError:
                        last_err = OpenAICompatError(
                            "OpenAI-compatible endpoint returned non-JSON response.",
                            kind="transient",
                            retryable=True,
                        )
                        if attempt < max_retries:
                            continue
                        break

                    text = _extract_completion_text(data)
                    usage = _extract_usage(data)
                    return OpenAICompatResult(
                        text=text,
                        model=str(data.get("model") or model_name),
                        duration_ms=duration_ms,
                        usage=usage,
                    )

        if last_err is not None:
            raise last_err
        raise OpenAICompatError("OpenAI-compatible request failed.", kind="transient", retryable=True)


def _extract_completion_text(data: dict) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] or {}
    msg = first.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(parts).strip()
    text = first.get("text")
    return str(text or "").strip()


def _extract_usage(data: dict) -> dict[str, int]:
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return {"input_tokens": 0, "output_tokens": 0}
    return {
        "input_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
    }
