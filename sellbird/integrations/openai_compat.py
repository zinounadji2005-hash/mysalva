"""OpenAI-compatible chat completions client (AgentRouter, OpenRouter, NVIDIA, Groq).

Designed for near-zero ($0-$5/mo) operation without paid Claude/Codex CLI
subscriptions:

- ``OPENAI_COMPAT_PROVIDERS`` holds an ordered chain of provider objects, each
  with its own base URL, key and model(s). JSON is preferred; a semicolon /
  pipe shorthand is accepted too. Legacy ``OPENAI_COMPAT_*`` variables are
  treated as a one-provider chain, so existing installs keep working.
- On an auth, rate-limit, missing-model or exhausted-retry failure the client
  moves to the next provider in the chain instead of stopping.
- Every request has an explicit HTTP timeout.
- Built-in request throttling (min interval between calls) respects free-tier
  RPM limits.
- Exponential backoff retries on 429 / 5xx / network timeouts (respects
  Retry-After).
- Optional per-provider comma-separated fallback models.
"""

from __future__ import annotations

import asyncio
import json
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
    provider: str = ""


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


@dataclass
class OpenAICompatProvider:
    """One OpenAI-compatible endpoint/key/model triple in the fallback chain."""

    name: str
    base_url: str
    api_key: str = ""
    model: str = ""
    fallback_models: str = ""

    @property
    def endpoint(self) -> str:
        return _normalize_completions_url(self.base_url)


def _parse_providers(
    providers: str,
    *,
    base_url: str,
    api_key: str,
    model: str,
    fallback_models: str,
) -> list[OpenAICompatProvider]:
    """Build an ordered provider chain from JSON, shorthand, or legacy env vars.

    JSON (OPENAI_COMPAT_PROVIDERS) is the full form and supports any number of
    endpoints, keys and models. A semicolon-separated shorthand is also
    accepted for operators who prefer plain variables::

        openrouter|https://openrouter.ai/api/v1|key|model;nvidia|https://integrate.api.nvidia.com/v1|key|model
    """
    raw = (providers or os.getenv("OPENAI_COMPAT_PROVIDERS", "")).strip()
    result: list[OpenAICompatProvider] = []

    if raw:
        parsed: object | None = None
        if raw.startswith("[") or raw.startswith("{"):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as e:
                raise OpenAICompatError(
                    f"OPENAI_COMPAT_PROVIDERS is not valid JSON: {e}",
                    kind="setup",
                    retryable=False,
                ) from e
            items = parsed if isinstance(parsed, list) else [parsed]
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                url = str(
                    item.get("base_url") or item.get("baseUrl")
                    or item.get("url") or ""
                ).strip()
                if not url:
                    continue
                result.append(OpenAICompatProvider(
                    name=str(item.get("name") or f"provider-{idx + 1}").strip(),
                    base_url=url,
                    api_key=str(item.get("api_key") or item.get("key") or "").strip(),
                    model=str(item.get("model") or "").strip(),
                    fallback_models=str(item.get("fallback_models") or "").strip(),
                ))
        else:
            for idx, chunk in enumerate(raw.split(";")):
                parts = [part.strip() for part in chunk.split("|")]
                if len(parts) < 2 or not parts[1]:
                    continue
                result.append(OpenAICompatProvider(
                    name=parts[0] or f"provider-{idx + 1}",
                    base_url=parts[1],
                    api_key=parts[2] if len(parts) > 2 else "",
                    model=parts[3] if len(parts) > 3 else "",
                    fallback_models=parts[4] if len(parts) > 4 else "",
                ))

    if not result and base_url:
        result.append(OpenAICompatProvider(
            name="primary",
            base_url=base_url,
            api_key=api_key,
            model=model,
            fallback_models=fallback_models,
        ))

    default_model = model
    for provider in result:
        if not provider.model:
            provider.model = default_model
    return result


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
        providers: str = "",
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

        self.providers = _parse_providers(
            providers,
            base_url=self.base_url,
            api_key=self.api_key,
            model=self.model,
            fallback_models=self.fallback_models,
        )
        # Legacy callers still read these attributes. They describe the first
        # provider, which is also the primary in the fallback chain.
        first = self.providers[0] if self.providers else None
        if first is not None:
            self.base_url, self.api_key = first.base_url, first.api_key
            self.model, self.fallback_models = first.model, first.fallback_models
        self._endpoint = first.endpoint if first else _normalize_completions_url(self.base_url)
        self._throttle_lock = asyncio.Lock()
        self._last_call_at = 0.0

    def fingerprint(self) -> tuple:
        return tuple(
            (p.name, p.endpoint, p.model, bool(p.api_key), p.fallback_models)
            for p in self.providers
        )

    async def preflight(self) -> None:
        """Validate every configured provider without spending an inference call."""
        if not self.providers:
            raise OpenAICompatError(
                "OPENAI_COMPAT_BASE_URL is not set in .env or Railway Variables.",
                kind="setup",
                retryable=False,
            )
        for provider in self.providers:
            where = f"OPENAI_COMPAT_PROVIDERS entry '{provider.name}'"
            if not provider.base_url:
                raise OpenAICompatError(
                    f"{where} has no base_url.",
                    kind="setup",
                    retryable=False,
                )
            parsed = urlparse(provider.endpoint)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise OpenAICompatError(
                    f"OPENAI_COMPAT_BASE_URL '{provider.base_url}' must be a valid http/https URL.",
                    kind="setup",
                    retryable=False,
                )
            if not provider.model:
                raise OpenAICompatError(
                    "OPENAI_COMPAT_MODEL is not set (and brain.model in sellbird.yaml is empty).",
                    kind="setup",
                    retryable=False,
                )
            if not provider.api_key and not _is_local_url(provider.endpoint):
                raise OpenAICompatError(
                    f"OPENAI_COMPAT_API_KEY is missing for {where}.",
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
        """Send one prompt, trying every model and then every provider in order."""
        await self.preflight()
        req_timeout = max(5.0, float(timeout or self.timeout))
        http_timeout = httpx.Timeout(
            connect=min(10.0, req_timeout),
            read=req_timeout,
            write=15.0,
            pool=10.0,
        )

        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        last_err: OpenAICompatError | None = None
        async with httpx.AsyncClient(timeout=http_timeout) as client:
            for provider_idx, provider in enumerate(self.providers):
                headers = {"Content-Type": "application/json"}
                if provider.api_key:
                    headers["Authorization"] = f"Bearer {provider.api_key}"

                models = _parse_models(provider.model, provider.fallback_models)
                skip_provider = False

                # Each model gets its own retry budget. Breaking out of the
                # inner loop after exhausting retries moves on to the next
                # fallback model, then to the next provider.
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
                                provider.endpoint,
                                json=payload,
                                headers=headers,
                            )
                        except httpx.TimeoutException:
                            last_err = OpenAICompatError(
                                f"OpenAI-compatible request timed out after {req_timeout:.0f}s "
                                f"({provider.name}/{model_name}).",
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

                        # Some endpoints reject response_format=json_object
                        # on certain models; retry once without it.
                        if (
                            resp.status_code == 400
                            and expect_json
                            and "response_format" in payload
                        ):
                            payload.pop("response_format", None)
                            continue

                        if resp.status_code in (401, 403):
                            last_err = OpenAICompatError(
                                f"OpenAI-compatible provider '{provider.name}' rejected credentials "
                                f"(HTTP {resp.status_code}).",
                                kind="auth",
                                retryable=False,
                            )
                            logger.warning(
                                "OpenAI-compat provider %s auth failed; trying next provider",
                                provider.name,
                            )
                            skip_provider = True
                            break

                        if resp.status_code in _RETRYABLE_STATUS_CODES:
                            kind = "rate_limit" if resp.status_code == 429 else "transient"
                            last_err = OpenAICompatError(
                                f"OpenAI-compatible provider '{provider.name}' returned HTTP "
                                f"{resp.status_code} for {model_name}.",
                                kind=kind,
                                retryable=True,
                            )
                            if attempt < max_retries:
                                delay = _retry_after_delay(resp, attempt)
                                logger.warning(
                                    "OpenAI-compat HTTP %s on %s/%s; retrying in %.1fs",
                                    resp.status_code,
                                    provider.name,
                                    model_name,
                                    delay,
                                )
                                await asyncio.sleep(delay)
                                continue
                            # Exhausted retries on this model. Try its fallback,
                            # then the next provider.
                            next_model = models[model_idx + 1] if model_idx + 1 < len(models) else ""
                            next_provider = (
                                self.providers[provider_idx + 1].name
                                if provider_idx + 1 < len(self.providers) else ""
                            )
                            logger.warning(
                                "OpenAI-compat %s/%s unavailable (HTTP %s); trying %s",
                                provider.name,
                                model_name,
                                resp.status_code,
                                next_model or next_provider or "no fallback",
                            )
                            if resp.status_code in _FALLBACK_TRIGGER_CODES and not next_model:
                                skip_provider = True
                            break

                        if resp.status_code == 404:
                            last_err = OpenAICompatError(
                                f"Model '{model_name}' not found on '{provider.name}' (HTTP 404).",
                                kind="transient",
                                retryable=True,
                            )
                            next_model = models[model_idx + 1] if model_idx + 1 < len(models) else ""
                            logger.warning(
                                "Model %s not found on %s; trying %s",
                                model_name,
                                provider.name,
                                next_model or (
                                    self.providers[provider_idx + 1].name
                                    if provider_idx + 1 < len(self.providers) else "no fallback"
                                ),
                            )
                            if not next_model:
                                skip_provider = True
                            break

                        if resp.status_code >= 400:
                            body_preview = (resp.text or "")[:200]
                            last_err = OpenAICompatError(
                                f"OpenAI-compatible provider '{provider.name}' failed "
                                f"(HTTP {resp.status_code}): {body_preview}",
                                kind="transient",
                                retryable=False,
                            )
                            skip_provider = True
                            break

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
                            skip_provider = True
                            break

                        text = _extract_completion_text(data)
                        usage = _extract_usage(data)
                        return OpenAICompatResult(
                            text=text,
                            model=str(data.get("model") or model_name),
                            duration_ms=duration_ms,
                            usage=usage,
                            provider=provider.name,
                        )

                    if skip_provider:
                        break
                # Next provider in the chain (if any) starts with fresh models.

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
