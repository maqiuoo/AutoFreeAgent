from datetime import UTC, datetime

import pytest

from autofreeagent.api_catalog import ApiCandidate, ApiCatalog
from autofreeagent.approvals import ApprovalError, ApprovalLedger, ApprovalRequired
from autofreeagent.skills import SkillLibrary


def _review_attestation():
    reviewed = datetime.now(UTC).isoformat()
    return {
        "policy_reviewer": "local-admin",
        "terms_reviewed_at": reviewed,
        "privacy_reviewed_at": reviewed,
        "policy_evidence": "no_training_and_retention",
    }


def test_skill_versions_keep_sources_feedback_and_undo_history(tmp_path):
    database = str(tmp_path / "state.sqlite3")
    approvals = ApprovalLedger(database)
    library = SkillLibrary(database, approvals)
    first = library.create(
        "research_notes",
        "Use primary sources and record citations.",
        sources=(
            ("https://example.test/guide", "Primary guide", "policy verified"),
        ),
    )
    library.feedback("research_notes", first.version, user_id="42", rating=1)
    library.feedback("research_notes", first.version, user_id="42", rating=-1)
    reused = library.reuse("research_notes", user_id="42")
    assert reused == first.content
    assert library.feedback_summary() == {"total": 2, "positive": 1, "negative": 1}
    assert library.feedback_summary(since_days=7) == {
        "total": 2,
        "positive": 1,
        "negative": 1,
    }
    with pytest.raises(ValueError):
        library.feedback_summary(since_days=0)
    assert library.source_history("research_notes", 1)[0]["title"] == "Primary guide"

    second = library.revise("research_notes", "Revised research procedure.")
    restored = library.undo("research_notes", second.version)
    assert restored.content == first.content
    assert restored.version == 3
    assert [version.version for version in library.history("research_notes")] == [1, 2, 3]
    with pytest.raises(ValueError):
        library.undo("research_notes", second.version)
    library.close()
    approvals.close()


def test_skill_optimization_is_approval_gated_reversible_and_base_checked(tmp_path):
    database = str(tmp_path / "state.sqlite3")
    approvals = ApprovalLedger(database)
    library = SkillLibrary(database, approvals)
    library.create("daily", "Initial")
    proposal_id = library.propose_optimization(
        "daily", "Safer revised instructions", reason="Negative feedback trend"
    )
    with pytest.raises(ApprovalRequired) as required:
        library.apply_optimization(proposal_id, requester="42")
    approvals.decide(required.value.request_id, approved=True, requester="42")
    applied = library.apply_optimization(
        proposal_id, approval_id=required.value.request_id, requester="42"
    )
    assert applied.version == 2
    assert library.undo("daily", 2).content == "Initial"
    library.close()
    approvals.close()


def test_api_catalog_defaults_to_unknown_policy_exclusion_and_never_fetches_urls(tmp_path):
    database = str(tmp_path / "state.sqlite3")
    approvals = ApprovalLedger(database)
    catalog = ApiCatalog(database)
    candidates = [
        ApiCandidate(
            "unknown",
            "Unknown provider",
            "https://api.unknown.test/v1",
            None,
            None,
            "unknown",
            False,
            True,
            True,
        ),
        ApiCandidate(
            "reviewed",
            "Reviewed provider",
            "https://api.example.test/v1",
            "https://example.test/terms",
            "https://example.test/privacy",
            "no_training",
            True,
            True,
            True,
            **_review_attestation(),
        ),
    ]

    assert catalog.import_candidates(candidates) == 2
    statuses = {row["candidate_id"]: row["status"] for row in catalog.list_candidates()}
    assert statuses["unknown"] == "excluded_unknown_or_unverified_policy"
    assert statuses["reviewed"] == "pending_review"
    assert catalog.search_candidates("reviewed")[0]["candidate_id"] == "reviewed"
    with pytest.raises(ApprovalRequired) as review:
        catalog.approve_for_manual_setup("reviewed", approvals=approvals, requester="42")
    approvals.decide(review.value.request_id, approved=True, requester="42")
    result = catalog.approve_for_manual_setup(
        "reviewed",
        approvals=approvals,
        approval_id=review.value.request_id,
        requester="42",
    )
    assert result["status"] == "needs_manual_key_registration"
    assert result["requires_manual_key_registration"]
    assert catalog.approved_domains() == frozenset({"api.example.test"})

    with pytest.raises(PermissionError):
        catalog.approve_for_manual_setup("unknown")
    catalog.close()
    approvals.close()


def test_api_catalog_rejects_mismatched_policy_domain_and_profile_needs_approval(tmp_path):
    database = str(tmp_path / "state.sqlite3")
    approvals = ApprovalLedger(database)
    catalog = ApiCatalog(database)
    bad = ApiCandidate(
        "mismatch",
        "Mismatched policy",
        "https://api.example.test/v1",
        "https://not-example.test/terms",
        "https://example.test/privacy",
        "no_training",
        True,
        False,
        True,
        **_review_attestation(),
    )
    catalog.import_candidates([bad])
    assert catalog.list_candidates()[0]["status"] == "excluded_unknown_or_unverified_policy"

    good = ApiCandidate(
        "profile",
        "Profile provider",
        "https://api.example.test/v1",
        "https://example.test/terms",
        "https://example.test/privacy",
        "no_training",
        True,
        False,
        True,
        **_review_attestation(),
    )
    catalog.import_candidates([good])
    with pytest.raises(ApprovalRequired) as review:
        catalog.approve_for_manual_setup(
            "profile", approvals=approvals, requester="42"
        )
    approvals.decide(review.value.request_id, approved=True, requester="42")
    catalog.approve_for_manual_setup(
        "profile",
        approvals=approvals,
        approval_id=review.value.request_id,
        requester="42",
    )
    with pytest.raises(ApprovalRequired) as request:
        catalog.profile_submission("profile", approvals=approvals, requester="42")
    approvals.decide(request.value.request_id, approved=True, requester="42")
    catalog.profile_submission(
        "profile",
        approvals=approvals,
        approval_id=request.value.request_id,
        requester="42",
    )
    catalog.close()
    approvals.close()


def test_candidate_review_requires_fresh_evidence_and_approval_binds_metadata(tmp_path):
    database = str(tmp_path / "state.sqlite3")
    approvals = ApprovalLedger(database)
    catalog = ApiCatalog(database)
    stale = datetime.now(UTC).replace(year=datetime.now(UTC).year - 2).isoformat()
    with pytest.raises(ValueError, match="recent terms/privacy review dates"):
        catalog.import_candidates(
            [
                ApiCandidate(
                    "stale",
                    "Stale review",
                    "https://api.example.test/v1",
                    "https://example.test/terms",
                    "https://example.test/privacy",
                    "no_training",
                    True,
                    False,
                    True,
                    policy_reviewer="local-admin",
                    terms_reviewed_at=stale,
                    privacy_reviewed_at=stale,
                    policy_evidence="no_training_and_retention",
                )
            ]
        )

    candidate = ApiCandidate(
        "attested",
        "Attested provider",
        "https://api.example.test/v1",
        "https://example.test/terms",
        "https://example.test/privacy",
        "no_training",
        True,
        False,
        True,
        **_review_attestation(),
    )
    catalog.import_candidates([candidate])
    with pytest.raises(ApprovalRequired) as required:
        catalog.approve_for_manual_setup(
            "attested", approvals=approvals, requester="42"
        )
    approvals.decide(required.value.request_id, approved=True, requester="42")
    catalog._connection.execute(
        "UPDATE api_candidates SET policy_reviewer = ? WHERE candidate_id = ?",
        ("other-admin", "attested"),
    )
    catalog._connection.commit()
    with pytest.raises(ApprovalError, match="does not match"):
        catalog.approve_for_manual_setup(
            "attested",
            approvals=approvals,
            approval_id=required.value.request_id,
            requester="42",
        )
    catalog._connection.execute(
        "UPDATE api_candidates SET policy_reviewer = ? WHERE candidate_id = ?",
        (candidate.policy_reviewer, "attested"),
    )
    catalog._connection.commit()
    catalog.approve_for_manual_setup(
        "attested",
        approvals=approvals,
        approval_id=required.value.request_id,
        requester="42",
    )
    expired = datetime.now(UTC).replace(year=datetime.now(UTC).year - 2).isoformat()
    catalog._connection.execute(
        """
        UPDATE api_candidates
        SET terms_reviewed_at = ?, privacy_reviewed_at = ?
        WHERE candidate_id = ?
        """,
        (expired, expired, "attested"),
    )
    catalog._connection.commit()
    assert catalog.approved_domains() == frozenset()
    with pytest.raises(PermissionError, match="expired"):
        catalog.profile_submission("attested", approvals=approvals)
    catalog.close()
    approvals.close()
