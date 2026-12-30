from datetime import UTC, datetime

import pytest

from autofreeagent.approvals import ApprovalLedger, ApprovalRequired
from autofreeagent.config import ModelResource
from autofreeagent.data_policy import (
    Classification,
    DataPolicyError,
    DataRouter,
    ProviderPolicy,
)
from autofreeagent.model_client import ModelResponse, ModelServiceError
from autofreeagent.resource_pool import ResourcePool
from autofreeagent.usage_store import UsageStore


class RecordingProxy:
    def __init__(self):
        self.calls = []

    async def complete(self, model_alias, text):
        self.calls.append((model_alias, text))
        return ModelResponse("safe answer", 200, 1, 1, 2, {})


def resource(source_id, alias, pricing="verified_free", pricing_verified=True):
    reviewed = datetime.now(UTC).isoformat()
    return ModelResource(
        source_id,
        alias,
        training_policy="no_training",
        policy_verified=True,
        terms_url="https://example.test/terms",
        privacy_url="https://example.test/privacy",
        provider_domain="example.test",
        pricing_status=pricing,
        pricing_verified=pricing_verified,
        policy_reviewer="test-reviewer",
        terms_reviewed_at=reviewed,
        privacy_reviewed_at=reviewed,
        policy_evidence="no_training_and_retention",
    )


def policy(source_id, pricing="verified_free", pricing_verified=True):
    reviewed = datetime.now(UTC).isoformat()
    return ProviderPolicy(
        source_id,
        "example.test",
        training_policy="no_training",
        verified=True,
        terms_url="https://example.test/terms",
        privacy_url="https://example.test/privacy",
        pricing_status=pricing,
        pricing_verified=pricing_verified,
        policy_reviewer="test-reviewer",
        terms_reviewed_at=reviewed,
        privacy_reviewed_at=reviewed,
        policy_evidence="no_training_and_retention",
    )


@pytest.mark.asyncio
async def test_resource_pool_blocks_unknown_data_policy_and_never_routes_l3(tmp_path):
    approvals = ApprovalLedger(str(tmp_path / "state.sqlite3"))
    store = UsageStore(str(tmp_path / "state.sqlite3"))
    proxy = RecordingProxy()
    unreviewed = resource("unreviewed", "alias")
    router = DataRouter(
        approvals,
        {
            "unreviewed": ProviderPolicy(
                "unreviewed",
                "example.test",
                training_policy="unknown",
                verified=False,
                terms_url="https://example.test/terms",
                privacy_url="https://example.test/privacy",
            )
        },
    )
    pool = ResourcePool(
        [unreviewed],
        proxy,
        store,
        failure_threshold=2,
        circuit_cooldown_seconds=30,
        data_router=router,
    )
    with pytest.raises(ModelServiceError, match="verified no-training"):
        await pool.complete("hello")
    with pytest.raises(DataPolicyError):
        await pool.complete("credential", classification=Classification.L3_CREDENTIAL)
    assert proxy.calls == []
    approvals.close()
    store.close()


@pytest.mark.asyncio
async def test_discovered_candidate_without_policy_evidence_cannot_be_routed(tmp_path):
    approvals = ApprovalLedger(str(tmp_path / "discovery.sqlite3"))
    store = UsageStore(str(tmp_path / "discovery.sqlite3"))
    proxy = RecordingProxy()
    discovered = ModelResource(
        "directory-candidate",
        "listed-free-alias",
        training_policy="unknown",
        policy_verified=False,
        pricing_status="unknown",
        pricing_verified=False,
    )
    router = DataRouter(
        approvals,
        {
            "directory-candidate": ProviderPolicy(
                provider_id="directory-candidate",
                domain="openrouter.ai",
                training_policy="unknown",
                verified=False,
                pricing_status="unknown",
            )
        },
    )
    pool = ResourcePool(
        [discovered],
        proxy,
        store,
        failure_threshold=2,
        circuit_cooldown_seconds=30,
        data_router=router,
    )

    with pytest.raises(ModelServiceError, match="verified no-training"):
        await pool.complete("do not send this prompt")

    assert proxy.calls == []
    approvals.close()
    store.close()


@pytest.mark.asyncio
async def test_unknown_price_requires_confirmation_and_l2_uses_combined_gate(tmp_path):
    database = str(tmp_path / "state.sqlite3")
    approvals = ApprovalLedger(database)
    store = UsageStore(database)
    proxy = RecordingProxy()
    provider = resource("paid-provider", "paid-alias", "unknown", False)
    router = DataRouter(
        approvals,
        {"paid-provider": policy("paid-provider", "unknown", False)},
    )
    pool = ResourcePool(
        [provider],
        proxy,
        store,
        failure_threshold=2,
        circuit_cooldown_seconds=30,
        data_router=router,
    )

    with pytest.raises(ApprovalRequired) as required:
        await pool.complete("ordinary request", requester="42")
    assert required.value.action == "paid"
    approvals.decide(required.value.request_id, approved=True, requester="42")
    assert await pool.complete(
        "ordinary request",
        requester="42",
        approval_id=required.value.request_id,
    ) == "safe answer"

    with pytest.raises(ApprovalRequired) as sensitive:
        await pool.complete(
            "sensitive request", classification=Classification.L2_SENSITIVE, requester="42"
        )
    assert sensitive.value.action == "paid_sensitive_l2"
    approvals.decide(sensitive.value.request_id, approved=True, requester="42")
    assert await pool.complete(
        "sensitive request",
        classification=Classification.L2_SENSITIVE,
        requester="42",
        approval_id=sensitive.value.request_id,
    ) == "safe answer"
    assert len(proxy.calls) == 2
    store.close()
    approvals.close()
