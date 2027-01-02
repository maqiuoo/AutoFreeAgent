"""One-use, auditable approvals for high-risk actions."""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Callable

from autofreeagent.state_storage import prepare_database_file

HIGH_RISK_ACTIONS = frozenset(
    {
        "delete",
        "overwrite",
        "external_send",
        "paid",
        "sensitive_l2",
        "external_sensitive_l2",
        "unapproved_domain",
        "profile_submission",
        "new_api_key",
        "skill_apply",
        "paid_sensitive_l2",
    }
)


class ApprovalError(RuntimeError):
    """The requested high-risk action is not currently approved."""


class ApprovalRequired(ApprovalError):
    def __init__(self, request_id: str, *, action: str) -> None:
        super().__init__(f"Approval required: {request_id}")
        self.request_id = request_id
        self.action = action


@dataclass(frozen=True)
class Approval:
    request_id: str
    action: str
    resource_id: str
    summary: str
    status: str
    created_at: str
    expires_at: str
    requester: str


class ApprovalLedger:
    def __init__(
        self,
        database_path: str,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        lifetime: timedelta = timedelta(minutes=15),
    ) -> None:
        prepare_database_file(database_path)
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._clock = clock
        self._lifetime = lifetime
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS approvals (
                request_id TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                summary TEXT NOT NULL,
                requester TEXT NOT NULL DEFAULT 'system',
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                decided_at TEXT,
                consumed_at TEXT
            )
            """
        )
        columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(approvals)")
        }
        if "requester" not in columns:
            self._connection.execute(
                "ALTER TABLE approvals ADD COLUMN requester TEXT NOT NULL DEFAULT 'system'"
            )
        self._connection.commit()

    def request(
        self, action: str, resource_id: str, summary: str, *, requester: str = "system"
    ) -> Approval:
        _validate_request(action, resource_id, summary)
        now = self._clock()
        request = Approval(
            request_id=uuid.uuid4().hex,
            action=action,
            resource_id=resource_id,
            summary=summary,
            status="pending",
            created_at=now.isoformat(),
            expires_at=(now + self._lifetime).isoformat(),
            requester=requester[:128],
        )
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO approvals (
                    request_id, action, resource_id, summary, requester, status, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    request.request_id,
                    request.action,
                    request.resource_id,
                    request.summary,
                    request.requester,
                    request.created_at,
                    request.expires_at,
                ),
            )
        return request

    def pending(self, *, requester: str | None = None) -> list[Approval]:
        if requester is None:
            rows = self._connection.execute(
                """
                SELECT request_id, action, resource_id, summary, status, created_at, expires_at, requester
                FROM approvals WHERE status = 'pending' ORDER BY created_at
                """
            ).fetchall()
        else:
            rows = self._connection.execute(
                """
                SELECT request_id, action, resource_id, summary, status, created_at, expires_at, requester
                FROM approvals WHERE status = 'pending' AND requester = ? ORDER BY created_at
                """,
                (requester,),
            ).fetchall()
        return [_approval_from_row(row) for row in rows]

    def decide(
        self, request_id: str, *, approved: bool, requester: str | None = None
    ) -> Approval:
        row = self._connection.execute(
            """
            SELECT request_id, action, resource_id, summary, status, created_at, expires_at, requester
            FROM approvals WHERE request_id = ?
            """,
            (request_id,),
        ).fetchone()
        if row is None:
            raise ApprovalError("Approval request was not found")
        request = _approval_from_row(row)
        if requester is not None and request.requester != requester:
            raise ApprovalError("Approval request belongs to another user")
        if request.status != "pending":
            raise ApprovalError("Approval request is no longer pending")
        now = self._clock()
        if now >= datetime.fromisoformat(request.expires_at):
            with self._connection:
                self._connection.execute(
                    "UPDATE approvals SET status = 'expired', decided_at = ? WHERE request_id = ?",
                    (now.isoformat(), request_id),
                )
            raise ApprovalError("Approval request has expired")
        status = "approved" if approved else "denied"
        with self._connection:
            updated = self._connection.execute(
                """
                UPDATE approvals SET status = ?, decided_at = ?
                WHERE request_id = ? AND status = 'pending'
                """,
                (status, now.isoformat(), request_id),
            )
            if updated.rowcount != 1:
                raise ApprovalError("Approval request is no longer pending")
        return Approval(
            request.request_id,
            request.action,
            request.resource_id,
            request.summary,
            status,
            request.created_at,
            request.expires_at,
            request.requester,
        )

    def consume(
        self,
        request_id: str,
        *,
        action: str,
        resource_id: str,
        requester: str | None = None,
    ) -> None:
        now = self._clock()
        row = self._connection.execute(
            """
            SELECT action, resource_id, status, expires_at, requester
            FROM approvals WHERE request_id = ?
            """,
            (request_id,),
        ).fetchone()
        if row is None:
            raise ApprovalError("Approval request was not found")
        stored_action, stored_resource, status, expires_at, stored_requester = row
        if status != "approved":
            raise ApprovalError("Approval request is not approved or was already used")
        if stored_action != action or stored_resource != resource_id:
            raise ApprovalError("Approval request does not match this action")
        if requester is not None and stored_requester != requester:
            raise ApprovalError("Approval request belongs to another user")
        if now >= datetime.fromisoformat(expires_at):
            with self._connection:
                self._connection.execute(
                    "UPDATE approvals SET status = 'expired' WHERE request_id = ?",
                    (request_id,),
                )
            raise ApprovalError("Approval request has expired")
        with self._connection:
            updated = self._connection.execute(
                """
                UPDATE approvals SET status = 'consumed', consumed_at = ?
                WHERE request_id = ? AND status = 'approved' AND expires_at > ?
                """,
                (now.isoformat(), request_id, now.isoformat()),
            )
            if updated.rowcount != 1:
                raise ApprovalError("Approval request expired or was already consumed")

    def weekly_summary(self) -> dict[str, int]:
        since = (self._clock() - timedelta(days=7)).isoformat()
        rows = self._connection.execute(
            """
            SELECT status, COUNT(*) FROM approvals
            WHERE created_at >= ? GROUP BY status
            """,
            (since,),
        ).fetchall()
        return {str(status): int(count) for status, count in rows}

    def require(
        self,
        action: str,
        resource_id: str,
        summary: str,
        approval_id: str | None,
        *,
        requester: str = "system",
    ) -> None:
        if action not in HIGH_RISK_ACTIONS:
            raise ValueError(f"Unknown gated action: {action}")
        if approval_id is None:
            request = self.request(action, resource_id, summary, requester=requester)
            raise ApprovalRequired(request.request_id, action=action)
        self.consume(
            approval_id,
            action=action,
            resource_id=resource_id,
            requester=requester,
        )

    def close(self) -> None:
        self._connection.close()


def _validate_request(action: str, resource_id: str, summary: str) -> None:
    if action not in HIGH_RISK_ACTIONS:
        raise ValueError(f"Unknown gated action: {action}")
    if not resource_id or len(resource_id) > 256:
        raise ValueError("resource_id must be between 1 and 256 characters")
    if not summary or len(summary) > 1000:
        raise ValueError("approval summary must be between 1 and 1000 characters")


def _approval_from_row(row: tuple[object, ...]) -> Approval:
    return Approval(
        request_id=str(row[0]),
        action=str(row[1]),
        resource_id=str(row[2]),
        summary=str(row[3]),
        status=str(row[4]),
        created_at=str(row[5]),
        expires_at=str(row[6]),
        requester=str(row[7]) if len(row) > 7 else "system",
    )
