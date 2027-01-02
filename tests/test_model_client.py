import httpx
import pytest

from autofreeagent.config import Settings
from autofreeagent.model_client import LiteLLMProxyClient, ModelServiceError


def settings(*, model_backend="litellm", ollama_base_url="http://127.0.0.1:11434/v1"):
    return Settings(
        telegram_bot_token="test-telegram-token",
        allowed_user_ids=frozenset({12345}),
        litellm_proxy_url="https://proxy.example.test/v1",
        litellm_proxy_api_key="test-proxy-key",
        resources=(),
        failure_threshold=2,
        circuit_cooldown_seconds=60,
        usage_db_path=":memory:",
        model_backend=model_backend,
        ollama_base_url=ollama_base_url,
    )


@pytest.mark.asyncio
async def test_sends_openai_compatible_chat_request():
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "  A response  "}}],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 3,
                    "total_tokens": 5,
                },
            },
            headers={
                "x-ratelimit-remaining-tokens": "42",
                "x-ratelimit-reset-requests": "10s",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
        client = LiteLLMProxyClient(settings(), http_client)
        result = await client.complete("stage1-a", "Hello")

    assert result.content == "A response"
    assert result.status_code == 200
    assert result.prompt_tokens == 2
    assert result.completion_tokens == 3
    assert result.total_tokens == 5
    assert result.quota_headers == {
        "x-ratelimit-remaining-tokens": "42",
        "x-ratelimit-reset-requests": "10s",
    }
    assert requests[0].url == "https://proxy.example.test/v1/chat/completions"
    assert requests[0].headers["Authorization"] == "Bearer test-proxy-key"
    assert requests[0].read() == (
        b'{"model":"stage1-a","messages":[{"role":"user","content":"Hello"}]}'
    )


@pytest.mark.asyncio
async def test_provider_error_does_not_expose_provider_response():
    async def respond(_request):
        return httpx.Response(
            429,
            text="sensitive provider detail",
            headers={"Retry-After": "30", "X-RateLimit-Reset": "30s"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
        client = LiteLLMProxyClient(settings(), http_client)
        with pytest.raises(ModelServiceError) as error:
            await client.complete("stage1-a", "Hello")

    assert "sensitive provider detail" not in str(error.value)
    assert error.value.status_code == 429
    assert error.value.error_category == "rate_limit"
    assert error.value.quota_headers["retry-after"] == "30"


@pytest.mark.asyncio
async def test_ollama_sends_local_request_without_proxy_key():
    settings_obj = settings(model_backend="ollama")
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "local response"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
        result = await LiteLLMProxyClient(settings_obj, http_client).complete(
            "gemma3:1b", "local prompt"
        )

    assert result.content == "local response"
    assert requests[0].url == "http://127.0.0.1:11434/v1/chat/completions"
    assert "authorization" not in requests[0].headers
