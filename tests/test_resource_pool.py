import pytest

from autofreeagent.config import ModelResource
from autofreeagent.model_client import ModelResponse, ModelServiceError
from autofreeagent.resource_pool import ResourcePool
from autofreeagent.usage_store import UsageStore


class ScriptedProxyClient:
    def __init__(self, scripts):
        self.scripts = {alias: list(results) for alias, results in scripts.items()}
        self.calls = []

    async def complete(self, model_alias, _user_text):
        self.calls.append(model_alias)
        result = self.scripts[model_alias].pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def success(content):
    return ModelResponse(
        content=content,
        status_code=200,
        prompt_tokens=4,
        completion_tokens=7,
        total_tokens=11,
        quota_headers={"x-ratelimit-remaining-tokens": "500"},
    )


@pytest.mark.asyncio
async def test_rate_limit_records_quota_then_falls_back(tmp_path):
    proxy = ScriptedProxyClient(
        {
            "model-a": [
                ModelServiceError(
                    "safe provider error",
                    status_code=429,
                    error_category="rate_limit",
                    quota_headers={
                        "retry-after": "90",
                        "x-ratelimit-reset-requests": "90s",
                    },
                )
            ],
            "model-b": [success("fallback answer")],
        }
    )
    store = UsageStore(str(tmp_path / "usage.sqlite3"))
    pool = ResourcePool(
        [
            ModelResource("source-a", "model-a"),
            ModelResource("source-b", "model-b"),
        ],
        proxy,
        store,
        failure_threshold=3,
        circuit_cooldown_seconds=30,
        clock=lambda: 1_000.0,
    )

    result = await pool.complete("hello")

    assert result == "fallback answer"
    assert proxy.calls == ["model-a", "model-b"]
    assert store.circuit_state("source-a").consecutive_failures == 1
    assert store.circuit_state("source-a").open_until == 1_090.0
    attempts = store.recent_attempts()
    assert attempts[0]["source_id"] == "source-b"
    assert attempts[0]["total_tokens"] == 11
    assert attempts[1]["status_code"] == 429
    assert attempts[1]["quota_headers"]["x-ratelimit-reset-requests"] == "90s"
    store.close()


@pytest.mark.asyncio
async def test_consecutive_failures_open_circuit_and_skip_resource(tmp_path):
    proxy = ScriptedProxyClient(
        {
            "model-a": [
                ModelServiceError("safe error", status_code=503),
                ModelServiceError("safe error", status_code=503),
            ],
            "model-b": [
                success("first fallback"),
                success("second fallback"),
                success("still available"),
            ],
        }
    )
    store = UsageStore(str(tmp_path / "usage.sqlite3"))
    pool = ResourcePool(
        [
            ModelResource("source-a", "model-a"),
            ModelResource("source-b", "model-b"),
        ],
        proxy,
        store,
        failure_threshold=2,
        circuit_cooldown_seconds=60,
        clock=lambda: 2_000.0,
    )

    assert await pool.complete("one") == "first fallback"
    assert await pool.complete("two") == "second fallback"
    assert await pool.complete("three") == "still available"
    assert proxy.calls == ["model-a", "model-b", "model-a", "model-b", "model-b"]
    assert store.circuit_state("source-a").consecutive_failures == 2
    assert store.circuit_state("source-a").open_until == 2_060.0
    store.close()


@pytest.mark.asyncio
async def test_all_open_resources_return_safe_pool_error(tmp_path):
    proxy = ScriptedProxyClient(
        {
            "model-a": [ModelServiceError("hidden detail", status_code=429)],
            "model-b": [ModelServiceError("hidden detail", status_code=429)],
        }
    )
    store = UsageStore(str(tmp_path / "usage.sqlite3"))
    pool = ResourcePool(
        [
            ModelResource("source-a", "model-a"),
            ModelResource("source-b", "model-b"),
        ],
        proxy,
        store,
        failure_threshold=3,
        circuit_cooldown_seconds=60,
        clock=lambda: 3_000.0,
    )

    with pytest.raises(ModelServiceError) as error:
        await pool.complete("one")
    assert str(error.value) == "All configured model resources are unavailable"
    with pytest.raises(ModelServiceError):
        await pool.complete("two")
    assert proxy.calls == ["model-a", "model-b"]
    store.close()


@pytest.mark.asyncio
async def test_resource_is_probed_after_cooldown_and_success_resets_breaker(tmp_path):
    now = [4_000.0]
    proxy = ScriptedProxyClient(
        {
            "model-a": [
                ModelServiceError("safe error", status_code=503),
                success("recovered"),
            ],
            "model-b": [success("fallback")],
        }
    )
    store = UsageStore(str(tmp_path / "usage.sqlite3"))
    pool = ResourcePool(
        [
            ModelResource("source-a", "model-a"),
            ModelResource("source-b", "model-b"),
        ],
        proxy,
        store,
        failure_threshold=1,
        circuit_cooldown_seconds=60,
        clock=lambda: now[0],
    )

    assert await pool.complete("first") == "fallback"
    assert store.circuit_state("source-a").open_until == 4_060.0
    now[0] = 4_061.0
    assert await pool.complete("second") == "recovered"
    assert proxy.calls == ["model-a", "model-b", "model-a"]
    assert store.circuit_state("source-a").consecutive_failures == 0
    assert store.circuit_state("source-a").open_until is None
    store.close()
