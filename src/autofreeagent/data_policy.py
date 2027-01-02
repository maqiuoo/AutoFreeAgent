"""Classification-aware model routing and provider policy checks."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from urllib.parse import urlsplit

from autofreeagent.approvals import ApprovalLedger


class Classification(IntEnum):
    L0_PUBLIC = 0
    L1_INTERNAL = 1
    L2_SENSITIVE = 2
    L3_CREDENTIAL = 3


@dataclass(frozen=True)
class ProviderPolicy:
    provider_id: str
    domain: str
    training_policy: str = "unknown"
    verified: bool = False
    terms_url: str | None = None
    privacy_url: str | None = None
    pricing_status: str = "unknown"
    pricing_verified: bool = False
    policy_reviewer: str | None = None
    terms_reviewed_at: str | None = None
    privacy_reviewed_at: str | None = None
    policy_evidence: str | None = None
    local: bool = False

    @property
    def eligible(self) -> bool:
        if self.local:
            return self.training_policy == "no_training"
        if not self.verified or self.training_policy != "no_training":
            return False
        return (
            _valid_policy_url(self.terms_url, self.domain)
            and _valid_policy_url(self.privacy_url, self.domain)
            and _valid_review_attestation(
                self.policy_reviewer,
                self.terms_reviewed_at,
                self.privacy_reviewed_at,
                self.policy_evidence,
            )
        )


class DataPolicyError(PermissionError):
    """A provider is not eligible for the requested data classification."""


class DataRouter:
    def __init__(
        self,
        approvals: ApprovalLedger,
        provider_policies: dict[str, ProviderPolicy],
    ) -> None:
        self._approvals = approvals
        self._provider_policies = dict(provider_policies)

    def eligible(self, provider_id: str) -> bool:
        policy = self._provider_policies.get(provider_id)
        return policy is not None and policy.eligible

    def allow_model_route(
        self,
        provider_id: str,
        classification: Classification,
        *,
        approval_id: str | None = None,
        requester: str = "system",
    ) -> ProviderPolicy:
        policy = self._provider_policies.get(provider_id)
        if policy is None or not policy.eligible:
            raise DataPolicyError("Provider data policy is unknown or not approved")
        if classification is Classification.L3_CREDENTIAL:
            raise DataPolicyError("L3 credentials must never be included in model context")
        needs_paid_consent = (
            self._provider_policies[provider_id].pricing_status != "verified_free"
            or not self._provider_policies[provider_id].pricing_verified
        )
        if classification is Classification.L2_SENSITIVE and needs_paid_consent:
            action = "paid_sensitive_l2"
            summary = (
                "Send one L2-sensitive request to this verified no-training model; "
                "the service is not verified free and may incur charges"
            )
        elif classification is Classification.L2_SENSITIVE:
            action = "sensitive_l2"
            summary = (
                "Send one L2-sensitive request to an explicitly verified no-training provider"
            )
        elif needs_paid_consent:
            action = "paid"
            summary = "Use a model service that is not verified free and may incur charges"
        else:
            return policy
        if action in {"sensitive_l2", "paid_sensitive_l2", "paid"}:
            self._approvals.require(
                action,
                provider_id,
                summary,
                approval_id,
                requester=requester,
            )
        return policy


def _valid_policy_url(value: str | None, expected_domain: str) -> bool:
    if value is None:
        return False
    parts = urlsplit(value)
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and parts.username is None
        and parts.password is None
        and not parts.query
        and not parts.fragment
        and parts.hostname is not None
        and (
            parts.hostname.lower() == expected_domain.lower()
            or parts.hostname.lower().endswith("." + expected_domain.lower())
        )
    )


def _valid_review_attestation(
    reviewer: str | None,
    terms_reviewed_at: str | None,
    privacy_reviewed_at: str | None,
    evidence: str | None,
) -> bool:
    if (
        not reviewer
        or not reviewer.strip()
        or len(reviewer) > 128
        or evidence != "no_training_and_retention"
    ):
        return False
    now = datetime.now(UTC)
    for raw_date in (terms_reviewed_at, privacy_reviewed_at):
        try:
            reviewed_at = datetime.fromisoformat(raw_date or "")
        except ValueError:
            return False
        if reviewed_at.tzinfo is None:
            return False
        reviewed_at = reviewed_at.astimezone(UTC)
        if (
            reviewed_at > now + timedelta(minutes=5)
            or reviewed_at < now - timedelta(days=365)
        ):
            return False
    return True
