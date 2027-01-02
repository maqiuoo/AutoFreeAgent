"""Offline-first candidate catalog with fail-closed data-policy review."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from autofreeagent.approvals import ApprovalLedger
from autofreeagent.state_storage import prepare_database_file


@dataclass(frozen=True)
class ApiCandidate:
    candidate_id: str
    name: str
    endpoint: str
    terms_url: str | None
    privacy_url: str | None
    training_policy: str
    policy_verified: bool
    requires_api_key: bool
    declared_free: bool
    policy_reviewer: str | None = None
    terms_reviewed_at: str | None = None
    privacy_reviewed_at: str | None = None
    policy_evidence: str | None = None


class ApiCatalog:
    """Stores reviewed metadata; it never probes candidate URLs or signs up."""

    def __init__(self, database_path: str) -> None:
        prepare_database_file(database_path)
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS api_candidates (
                candidate_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                endpoint TEXT NOT NULL,
                terms_url TEXT,
                privacy_url TEXT,
                training_policy TEXT NOT NULL,
                policy_verified INTEGER NOT NULL,
                requires_api_key INTEGER NOT NULL,
                declared_free INTEGER NOT NULL,
                status TEXT NOT NULL,
                discovered_at TEXT NOT NULL,
                review_note TEXT NOT NULL,
                policy_reviewer TEXT,
                terms_reviewed_at TEXT,
                privacy_reviewed_at TEXT,
                policy_evidence TEXT
            )
            """
        )
        columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(api_candidates)")
        }
        for column in (
            "policy_reviewer",
            "terms_reviewed_at",
            "privacy_reviewed_at",
            "policy_evidence",
        ):
            if column not in columns:
                self._connection.execute(
                    f"ALTER TABLE api_candidates ADD COLUMN {column} TEXT"
                )
        self._connection.execute(
            """
            UPDATE api_candidates
            SET status = 'excluded_unknown_or_unverified_policy'
            WHERE policy_verified = 1 AND (
                policy_reviewer IS NULL OR terms_reviewed_at IS NULL
                OR privacy_reviewed_at IS NULL OR policy_evidence IS NULL
            )
            """
        )
        self._connection.commit()

    def import_candidates(self, candidates: list[ApiCandidate]) -> int:
        inserted = 0
        with self._connection:
            for candidate in candidates:
                _validate_candidate(candidate)
                status = (
                    "pending_review"
                    if _policy_is_verified(candidate)
                    else "excluded_unknown_or_unverified_policy"
                )
                cursor = self._connection.execute(
                    """
                    INSERT OR IGNORE INTO api_candidates (
                        candidate_id, name, endpoint, terms_url, privacy_url,
                        training_policy, policy_verified, requires_api_key,
                        declared_free, status, discovered_at, review_note,
                        policy_reviewer, terms_reviewed_at, privacy_reviewed_at,
                        policy_evidence
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        candidate.candidate_id,
                        candidate.name,
                        candidate.endpoint,
                        candidate.terms_url,
                        candidate.privacy_url,
                        candidate.training_policy,
                        int(candidate.policy_verified),
                        int(candidate.requires_api_key),
                        int(candidate.declared_free),
                        status,
                        datetime.now(UTC).isoformat(),
                        "Candidate metadata imported locally; no URLs were fetched.",
                        candidate.policy_reviewer,
                        candidate.terms_reviewed_at,
                        candidate.privacy_reviewed_at,
                        candidate.policy_evidence,
                    ),
                )
                inserted += cursor.rowcount
        return inserted

    def list_candidates(self, *, include_excluded: bool = True) -> list[dict[str, object]]:
        where = "" if include_excluded else "WHERE status = 'pending_review'"
        rows = self._connection.execute(
            f"""
            SELECT candidate_id, name, endpoint, terms_url, privacy_url, training_policy,
                   policy_verified, requires_api_key, declared_free, status,
                   discovered_at, review_note, policy_reviewer, terms_reviewed_at,
                   privacy_reviewed_at, policy_evidence
            FROM api_candidates {where} ORDER BY discovered_at DESC
            """
        ).fetchall()
        return [
            {
                "candidate_id": row[0],
                "name": row[1],
                "endpoint": row[2],
                "terms_url": row[3],
                "privacy_url": row[4],
                "training_policy": row[5],
                "policy_verified": bool(row[6]),
                "requires_api_key": bool(row[7]),
                "declared_free": bool(row[8]),
                "status": row[9],
                "discovered_at": row[10],
                "review_note": row[11],
                "policy_reviewer": row[12],
                "terms_reviewed_at": row[13],
                "privacy_reviewed_at": row[14],
                "policy_evidence": row[15],
            }
            for row in rows
        ]

    def approve_for_manual_setup(
        self,
        candidate_id: str,
        *,
        approvals: ApprovalLedger | None = None,
        approval_id: str | None = None,
        requester: str = "system",
    ) -> dict[str, object]:
        row = self._connection.execute(
            """
            SELECT name, endpoint, terms_url, privacy_url, training_policy,
                   policy_verified, requires_api_key, declared_free, status,
                   policy_reviewer, terms_reviewed_at, privacy_reviewed_at,
                   policy_evidence
            FROM api_candidates WHERE candidate_id = ?
            """,
            (candidate_id,),
        ).fetchone()
        if row is None:
            raise KeyError("API candidate was not found")
        if row[8] == "excluded_unknown_or_unverified_policy":
            raise PermissionError("Candidate policy is unknown or not verified")
        if row[8] != "pending_review":
            raise ValueError("Only policy-reviewed pending candidates can be approved")
        if not bool(row[5]) or row[4] != "no_training":
            raise PermissionError("Candidate is not eligible for model data")
        _validate_policy_url(row[2])
        _validate_policy_url(row[3])
        candidate = ApiCandidate(
            candidate_id,
            row[0],
            row[1],
            row[2],
            row[3],
            row[4],
            bool(row[5]),
            bool(row[6]),
            bool(row[7]),
            row[9],
            row[10],
            row[11],
            row[12],
        )
        _validate_attestation(candidate)
        if not _belongs_to_endpoint(candidate, row[2]) or not _belongs_to_endpoint(
            candidate, row[3]
        ):
            raise PermissionError("Terms and privacy URLs must belong to the provider domain")
        if approvals is None:
            raise PermissionError("Explicit candidate approval is required")
        approvals.require(
            "unapproved_domain",
            f"{candidate_id}:{_candidate_fingerprint(candidate)}",
            (
                f"Approve manual setup for {candidate.endpoint}; terms {candidate.terms_url}; "
                f"privacy {candidate.privacy_url}; no-training policy reviewed by "
                f"{candidate.policy_reviewer}; evidence: {candidate.policy_evidence}"
            )[:1000],
            approval_id,
            requester=requester,
        )
        if bool(row[7]):
            next_status = (
                "needs_manual_key_registration" if row[6] else "approved_manual_setup"
            )
        else:
            next_status = (
                "needs_manual_paid_key_registration"
                if row[6]
                else "approved_paid_manual_setup"
            )
        with self._connection:
            self._connection.execute(
                "UPDATE api_candidates SET status = ? WHERE candidate_id = ?",
                (next_status, candidate_id),
            )
        return {
            "candidate_id": candidate_id,
            "name": row[0],
            "endpoint": row[1],
            "status": next_status,
            "declared_free": bool(row[7]),
            "requires_manual_key_registration": bool(row[6]),
        }

    def search_candidates(self, query: str) -> list[dict[str, object]]:
        needle = query.strip().casefold()
        if not needle:
            raise ValueError("Candidate search query must not be empty")
        return [
            item
            for item in self.list_candidates()
            if needle in str(item["name"]).casefold()
            or needle in str(item["endpoint"]).casefold()
        ]

    def approved_domains(self) -> frozenset[str]:
        rows = self._connection.execute(
            """
            SELECT candidate_id, name, endpoint, terms_url, privacy_url, training_policy,
                   policy_verified, requires_api_key, declared_free, policy_reviewer,
                   terms_reviewed_at, privacy_reviewed_at, policy_evidence
            FROM api_candidates
            WHERE status IN (
                'approved_manual_setup', 'needs_manual_key_registration',
                'approved_paid_manual_setup', 'needs_manual_paid_key_registration'
            )
            """
        ).fetchall()
        domains = set()
        for row in rows:
            candidate = _candidate_from_review_record(row)
            if _policy_is_verified(candidate):
                domains.add((urlsplit(candidate.endpoint).hostname or "").lower())
        return frozenset(domains)

    def profile_submission(
        self,
        candidate_id: str,
        *,
        approvals: object,
        approval_id: str | None = None,
        requester: str = "system",
    ) -> None:
        row = self._connection.execute(
            """
            SELECT candidate_id, name, endpoint, terms_url, privacy_url, training_policy,
                   policy_verified, requires_api_key, declared_free,
                   policy_reviewer, terms_reviewed_at, privacy_reviewed_at,
                   policy_evidence, status
            FROM api_candidates WHERE candidate_id = ?
            """,
            (candidate_id,),
        ).fetchone()
        if row is None:
            raise KeyError("API candidate was not found")
        candidate = _candidate_from_review_record(row)
        if row[13] not in {
            "approved_manual_setup",
            "needs_manual_key_registration",
            "approved_paid_manual_setup",
            "needs_manual_paid_key_registration",
        }:
            raise PermissionError("Candidate must be reviewed before profile submission")
        if not _policy_is_verified(candidate):
            raise PermissionError("Candidate policy attestation is missing or expired")
        domain = urlsplit(candidate.endpoint).hostname or ""
        approvals.require(
            "profile_submission",
            domain,
            f"Submit registration profile to manually reviewed API provider {domain}",
            approval_id,
            requester=requester,
        )

    def weekly_summary(self) -> dict[str, int]:
        rows = self._connection.execute(
            "SELECT status, COUNT(*) FROM api_candidates GROUP BY status"
        ).fetchall()
        return {str(status): int(count) for status, count in rows}

    def close(self) -> None:
        self._connection.close()


def _validate_candidate(candidate: ApiCandidate) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", candidate.candidate_id):
        raise ValueError("API candidate ID contains invalid characters")
    if not candidate.name.strip() or len(candidate.name) > 200:
        raise ValueError("API candidate name must contain 1 to 200 characters")
    _validate_policy_url(candidate.endpoint)
    if candidate.terms_url is not None:
        _validate_policy_url(candidate.terms_url)
    if candidate.privacy_url is not None:
        _validate_policy_url(candidate.privacy_url)
    if candidate.training_policy not in {"no_training", "training_allowed", "unknown"}:
        raise ValueError("Unknown training policy value")
    if not isinstance(candidate.policy_verified, bool) or not isinstance(
        candidate.requires_api_key, bool
    ) or not isinstance(candidate.declared_free, bool):
        raise ValueError("Candidate policy, key, and pricing flags must be booleans")
    if candidate.policy_verified:
        _validate_attestation(candidate)


def _validate_policy_url(url: str | None) -> None:
    parts = urlsplit(url or "")
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Provider endpoints, terms, and privacy URLs must use HTTPS")


def _belongs_to_endpoint(candidate: ApiCandidate, policy_url: str | None) -> bool:
    if policy_url is None:
        return False
    api_host = (urlsplit(candidate.endpoint).hostname or "").lower()
    policy_host = (urlsplit(policy_url).hostname or "").lower()
    return api_host == policy_host or api_host.endswith("." + policy_host)


def _policy_is_verified(candidate: ApiCandidate) -> bool:
    return (
        candidate.policy_verified
        and candidate.training_policy == "no_training"
        and candidate.terms_url is not None
        and candidate.privacy_url is not None
        and _valid_attestation(candidate)
        and _belongs_to_endpoint(candidate, candidate.terms_url)
        and _belongs_to_endpoint(candidate, candidate.privacy_url)
    )


def _validate_attestation(candidate: ApiCandidate) -> None:
    if not _valid_attestation(candidate):
        raise ValueError(
            "Verified policy requires reviewer, evidence, and recent terms/privacy review dates"
        )


def _valid_attestation(candidate: ApiCandidate) -> bool:
    if (
        not candidate.policy_reviewer
        or not candidate.policy_reviewer.strip()
        or len(candidate.policy_reviewer) > 128
        or candidate.policy_evidence != "no_training_and_retention"
    ):
        return False
    now = datetime.now(UTC)
    for raw_date in (candidate.terms_reviewed_at, candidate.privacy_reviewed_at):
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


def _candidate_fingerprint(candidate: ApiCandidate) -> str:
    fields = (
        candidate.endpoint,
        candidate.terms_url,
        candidate.privacy_url,
        candidate.training_policy,
        candidate.policy_verified,
        candidate.policy_reviewer,
        candidate.terms_reviewed_at,
        candidate.privacy_reviewed_at,
        candidate.policy_evidence,
    )
    serialized = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _candidate_from_review_record(row: tuple[object, ...]) -> ApiCandidate:
    return ApiCandidate(
        str(row[0]),
        str(row[1]),
        str(row[2]),
        None if row[3] is None else str(row[3]),
        None if row[4] is None else str(row[4]),
        str(row[5]),
        bool(row[6]),
        bool(row[7]),
        bool(row[8]),
        None if row[9] is None else str(row[9]),
        None if row[10] is None else str(row[10]),
        None if row[11] is None else str(row[11]),
        None if row[12] is None else str(row[12]),
    )
