import json
from datetime import UTC, datetime

import httpx
import pytest

from autofreeagent.approvals import ApprovalLedger
from autofreeagent.config import Settings
from autofreeagent.data_policy import DataRouter, ProviderPolicy
from autofreeagent.model_client import LiteLLMProxyClient
from autofreeagent.resource_pool import ResourcePool
from autofreeagent.usage_store import UsageStore


@pytest.mark.asyncio
async def test_environment_to_mock_proxy_runtime_smoke(monkeypatch, tmp_path):
    reviewed = datetime.now(UTC).isoformat()
    monkeypatch.setenv("MODEL_BACKEND", "litellm")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-not-a-real-credential")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "123456789")
    monkeypatch.setenv("LITELLM_PROXY_URL", "http://127.0.0.1:4000/v1")
    monkeypatch.setenv("LITELLM_PROXY_API_KEY", "unit-test-proxy-key")
    monkeypatch.setenv(
        "LITELLM_RESOURCES",
        json.dumps(
            [
                {
                    "source": "reviewed-source",
                    "model": "reviewed-alias",
                    "provider_domain": "provider.example.test",
                    "training_policy": "no_training",
                    "policy_verified": True,
                    "terms_url": "https://provider.example.test/terms",
                    "privacy_url": "https://provider.example.test/privacy",
                    "pricing_status": "verified_free",
                    "pricing_verified": True,
                    "policy_reviewer": "unit-test",
                    "terms_reviewed_at": reviewed,
                    "privacy_reviewed_at": reviewed,
                    "policy_evidence": "no_training_and_retention",
                }
            ]
        ),
    )
    monkeypatch.setenv(
        "AUTO_FREE_AGENT_STATE_DB", str(tmp_path / "state" / "usage.sqlite3")
    )
    settings = Settings.from_env()
    approvals = ApprovalLedger(":memory:")
    usage = UsageStore(":memory:")
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "mocked answer"}}],
                "usage": {
                    "prompt_tokens": 2,
                    "completion_tokens": 3,
                    "total_tokens": 5,
                },
            },
        )

    policy = settings.resources[0]
    router = DataRouter(
        approvals,
        {
            policy.source_id: ProviderPolicy(
                provider_id=policy.source_id,
                domain=policy.provider_domain or "",
                training_policy=policy.training_policy,
                verified=policy.policy_verified,
                terms_url=policy.terms_url,
                privacy_url=policy.privacy_url,
                pricing_status=policy.pricing_status,
                pricing_verified=policy.pricing_verified,
                policy_reviewer=policy.policy_reviewer,
                terms_reviewed_at=policy.terms_reviewed_at,
                privacy_reviewed_at=policy.privacy_reviewed_at,
                policy_evidence=policy.policy_evidence,
            )
        },
    )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond)
    ) as http_client:
        proxy = LiteLLMProxyClient(settings, http_client)
        pool = ResourcePool(
            settings.resources,
            proxy,
            usage,
            failure_threshold=settings.failure_threshold,
            circuit_cooldown_seconds=settings.circuit_cooldown_seconds,
            data_router=router,
        )
        answer = await pool.complete(
            "hello from offline smoke test",
            requester=str(next(iter(settings.allowed_user_ids))),
        )

    assert answer == "mocked answer"
    assert len(requests) == 1
    assert requests[0].url == "http://127.0.0.1:4000/v1/chat/completions"
    assert requests[0].headers["Authorization"] == "Bearer unit-test-proxy-key"
    assert usage.recent_attempts()[0]["total_tokens"] == 5

    usage.close()
    approvals.close()


@pytest.mark.asyncio
async def test_environment_to_mock_ollama_runtime_without_cloud_key(monkeypatch, tmp_path):
    monkeypatch.setenv("MODEL_BACKEND", "ollama")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token-not-a-real-credential")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "123456789")
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:1b")
    monkeypatch.setenv(
        "AUTO_FREE_AGENT_STATE_DB", str(tmp_path / "state" / "usage.sqlite3")
    )
    monkeypatch.delenv("LITELLM_PROXY_API_KEY", raising=False)
    monkeypatch.delenv("LITELLM_RESOURCES", raising=False)
    settings = Settings.from_env()
    approvals = ApprovalLedger(":memory:")
    usage = UsageStore(":memory:")
    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "local mocked answer"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
            },
        )

    resource = settings.resources[0]
    router = DataRouter(
        approvals,
        {
            resource.source_id: ProviderPolicy(
                provider_id=resource.source_id,
                domain="",
                training_policy=resource.training_policy,
                verified=resource.policy_verified,
                pricing_status=resource.pricing_status,
                pricing_verified=resource.pricing_verified,
                policy_reviewer=resource.policy_reviewer,
                policy_evidence=resource.policy_evidence,
                local=resource.local,
            )
        },
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond)
    ) as http_client:
        proxy = LiteLLMProxyClient(settings, http_client)
        pool = ResourcePool(
            settings.resources,
            proxy,
            usage,
            failure_threshold=settings.failure_threshold,
            circuit_cooldown_seconds=settings.circuit_cooldown_seconds,
            data_router=router,
        )
        answer = await pool.complete("local only", requester="123456789")

    assert answer == "local mocked answer"
    assert len(requests) == 1
    assert requests[0].url == "http://127.0.0.1:11434/v1/chat/completions"
    assert "authorization" not in requests[0].headers
    assert usage.recent_attempts()[0]["total_tokens"] == 5
    usage.close()
    approvals.close()
