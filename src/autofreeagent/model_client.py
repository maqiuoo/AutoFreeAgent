"""OpenAI-compatible client for the LiteLLM Proxy endpoint."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from autofreeagent.config import Settings

QUOTA_HEADER_NAMES = frozenset(
    {
        "retry-after",
        "retry-after-ms",
        "ratelimit-limit",
        "ratelimit-remaining",
        "ratelimit-reset",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
        "x-ratelimit-limit-requests",
        "x-ratelimit-limit-tokens",
        "x-ratelimit-remaining-requests",
        "x-ratelimit-remaining-tokens",
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
    }
)


@dataclass(frozen=True)
class ModelResponse:
    content: str
    status_code: int
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    quota_headers: dict[str, str]


class ModelServiceError(RuntimeError):
    """A safe, provider-independent model request error."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_category: str = "request_error",
        quota_headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_category = error_category
        self.quota_headers = quota_headers or {}


class LiteLLMProxyClient:
    def __init__(self, settings: Settings, http_client: httpx.AsyncClient) -> None:
        self._settings = settings
        self._http_client = http_client

    async def complete(self, model_alias: str, user_text: str) -> ModelResponse:
        endpoint = f"{self._settings.litellm_proxy_url}/chat/completions"
        try:
            response = await self._http_client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {self._settings.litellm_proxy_api_key}"
                },
                json={
                    "model": model_alias,
                    "messages": [{"role": "user", "content": user_text}],
                },
                timeout=45.0,
            )
        except httpx.HTTPError:
            raise ModelServiceError(
                "The LiteLLM Proxy request failed", error_category="transport_error"
            ) from None

        quota_headers = _quota_headers(response.headers)
        if response.status_code >= 400:
            raise ModelServiceError(
                "The LiteLLM Proxy returned an error",
                status_code=response.status_code,
                error_category="rate_limit" if response.status_code == 429 else "http_error",
                quota_headers=quota_headers,
            )

        try:
            payload: Any = response.json()
        except ValueError:
            raise ModelServiceError(
                "The LiteLLM Proxy returned an unsupported response",
                status_code=response.status_code,
                error_category="invalid_response",
                quota_headers=quota_headers,
            ) from None

        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ModelServiceError(
                "The LiteLLM Proxy returned an unsupported response",
                status_code=response.status_code,
                error_category="invalid_response",
                quota_headers=quota_headers,
            ) from None
        if not isinstance(content, str) or not content.strip():
            raise ModelServiceError(
                "The LiteLLM Proxy returned an empty response",
                status_code=response.status_code,
                error_category="invalid_response",
                quota_headers=quota_headers,
            )

        usage = payload.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        return ModelResponse(
            content=content.strip(),
            status_code=response.status_code,
            prompt_tokens=_token_count(usage.get("prompt_tokens")),
            completion_tokens=_token_count(usage.get("completion_tokens")),
            total_tokens=_token_count(usage.get("total_tokens")),
            quota_headers=quota_headers,
        )


def _quota_headers(headers: httpx.Headers) -> dict[str, str]:
    return {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() in QUOTA_HEADER_NAMES
    }


def _token_count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
