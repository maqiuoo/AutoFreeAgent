from datetime import UTC, datetime

import pytest

from autofreeagent.approvals import ApprovalError, ApprovalLedger, ApprovalRequired
from autofreeagent.classification import classify_text
from autofreeagent.config import ModelResource
from autofreeagent.data_policy import (
    Classification,
    DataPolicyError,
    DataRouter,
    ProviderPolicy,
)


def verified_policy(provider_id="provider-a"):
    reviewed = datetime.now(UTC).isoformat()
    return ProviderPolicy(
        provider_id=provider_id,
        domain="example.test",
        training_policy="no_training",
        verified=True,
        terms_url="https://example.test/terms",
        privacy_url="https://privacy.example.test/policy",
        pricing_status="verified_free",
        pricing_verified=True,
        policy_reviewer="test-reviewer",
        terms_reviewed_at=reviewed,
        privacy_reviewed_at=reviewed,
        policy_evidence="no_training_and_retention",
    )


def test_unknown_or_wrong_domain_data_policy_is_excluded():
    policy = ProviderPolicy(
        provider_id="unknown",
        domain="example.test",
        training_policy="unknown",
        verified=False,
        terms_url="https://example.test/terms",
        privacy_url="https://example.test/privacy",
    )

    assert not policy.eligible
    assert not ProviderPolicy(
        **{**verified_policy().__dict__, "terms_url": "https://not-example.test/terms"}
    ).eligible


def test_l2_requires_requester_bound_single_use_approval_and_l3_never_routes(tmp_path):
    ledger = ApprovalLedger(str(tmp_path / "state.sqlite3"))
    router = DataRouter(ledger, {"provider-a": verified_policy()})

    with pytest.raises(ApprovalRequired) as required:
        router.allow_model_route(
            "provider-a", Classification.L2_SENSITIVE, requester="42"
        )
    request_id = required.value.request_id
    assert len(ledger.pending(requester="42")) == 1
    assert ledger.pending(requester="43") == []

    with pytest.raises(ApprovalError):
        ledger.decide(request_id, approved=True, requester="43")
    ledger.decide(request_id, approved=True, requester="42")
    router.allow_model_route(
        "provider-a",
        Classification.L2_SENSITIVE,
        approval_id=request_id,
        requester="42",
    )
    with pytest.raises(ApprovalError):
        router.allow_model_route(
            "provider-a",
            Classification.L2_SENSITIVE,
            approval_id=request_id,
            requester="42",
        )
    with pytest.raises(DataPolicyError):
        router.allow_model_route("provider-a", Classification.L3_CREDENTIAL)
    ledger.close()


def test_unknown_pricing_is_not_treated_as_verified_free():
    reviewed = datetime.now(UTC).isoformat()
    policy = ProviderPolicy(
        provider_id="provider-a",
        domain="example.test",
        training_policy="no_training",
        verified=True,
        terms_url="https://example.test/terms",
        privacy_url="https://example.test/privacy",
        policy_reviewer="test-reviewer",
        terms_reviewed_at=reviewed,
        privacy_reviewed_at=reviewed,
        policy_evidence="no_training_and_retention",
    )

    assert policy.eligible
    assert policy.pricing_status == "unknown"
    assert policy.pricing_verified is False


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Please explain photosynthesis", Classification.L0_PUBLIC),
        ("My email is someone@example.test", Classification.L2_SENSITIVE),
        ("My API_KEY=sk-abcdefghijklmnop12345", Classification.L3_CREDENTIAL),
    ],
)
def test_local_classifier_blocks_obvious_sensitive_content(text, expected):
    assert classify_text(text) is expected


def test_model_resource_defaults_to_unknown_unverified_policy():
    resource = ModelResource("provider-a", "alias-a")

    assert resource.training_policy == "unknown"
    assert resource.policy_verified is False
