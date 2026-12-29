"""Persistent local report snapshots and periodic aggregate-only generation."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Protocol

from autofreeagent.state_storage import prepare_database_file


class TaskSummary(Protocol):
    def weekly_summary(self) -> dict[str, int]: ...


class UsageSummary(Protocol):
    def weekly_summary(self) -> dict[str, int]: ...


class ApprovalSummary(Protocol):
    def weekly_summary(self) -> dict[str, int]: ...


class SkillSummary(Protocol):
    def feedback_summary(self, *, since_days: int | None = None) -> dict[str, int]: ...

    def reuse_summary(self) -> dict[str, int]: ...


class CandidateSummary(Protocol):
    def weekly_summary(self) -> dict[str, int]: ...


def build_weekly_snapshot(
    tasks: TaskSummary,
    usage: UsageSummary,
    approvals: ApprovalSummary,
    skills: SkillSummary,
    candidates: CandidateSummary,
) -> dict[str, object]:
    return {
        "window_days": 7,
        "tasks": tasks.weekly_summary(),
        "resources": usage.weekly_summary(),
        "approvals": approvals.weekly_summary(),
        "skill_feedback": skills.feedback_summary(since_days=7),
        "research": skills.reuse_summary(),
        "api_candidates": candidates.weekly_summary(),
    }


def format_weekly_snapshot(snapshot: Mapping[str, object]) -> str:
    labels = (
        ("tasks", "Tasks"),
        ("resources", "Resource requests"),
        ("approvals", "Approval requests"),
        ("api_candidates", "API catalog status"),
    )
    lines = ["7-day local report (aggregate data only):"]
    for key, label in labels:
        counts = snapshot.get(key, {})
        if isinstance(counts, Mapping):
            formatted = ", ".join(
                f"{name}: {count}"
                for name, count in sorted(counts.items())
                if isinstance(name, str) and isinstance(count, int)
            )
        else:
            formatted = ""
        lines.append(f"{label}: {formatted or 'none'}")
    feedback = snapshot.get("skill_feedback", {})
    if isinstance(feedback, Mapping):
        lines.append(
            f"Skill feedback: +{feedback.get('positive', 0)} / "
            f"-{feedback.get('negative', 0)}"
        )
    research = snapshot.get("research", {})
    if isinstance(research, Mapping):
        lines.append(
            f"Research: {research.get('research_runs', 0)} run(s); "
            f"{research.get('unique_queries', 0)} unique query hash(es)"
        )
    return "\n".join(lines)


class WeeklyReportService:
    """Runs one local aggregate report per interval and skips missed intervals."""

    def __init__(
        self,
        database_path: str,
        snapshot_builder: Callable[[], Mapping[str, object]],
        *,
        interval_seconds: int = 7 * 24 * 60 * 60,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("Report interval must be positive")
        prepare_database_file(database_path)
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS report_schedule (
                schedule_id TEXT PRIMARY KEY,
                interval_seconds INTEGER NOT NULL,
                next_run_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS report_runs (
                report_id TEXT PRIMARY KEY,
                generated_at TEXT NOT NULL,
                snapshot_json TEXT NOT NULL
            );
            """
        )
        self._connection.commit()
        self._snapshot_builder = snapshot_builder
        self._interval_seconds = interval_seconds
        self._clock = clock
        now = self._now()
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO report_schedule (schedule_id, interval_seconds, next_run_at)
                VALUES ('weekly', ?, ?)
                ON CONFLICT(schedule_id) DO UPDATE SET
                    interval_seconds = excluded.interval_seconds
                """,
                (interval_seconds, (now + timedelta(seconds=interval_seconds)).isoformat()),
            )

    @property
    def next_run_at(self) -> datetime:
        row = self._connection.execute(
            "SELECT next_run_at FROM report_schedule WHERE schedule_id = 'weekly'"
        ).fetchone()
        if row is None:
            raise RuntimeError("Weekly report schedule state is missing")
        return datetime.fromisoformat(str(row[0]))

    def run_if_due(self) -> dict[str, object] | None:
        now = self._now()
        due_at = self.next_run_at
        if now < due_at:
            return None
        report = self._store_snapshot(now)
        with self._connection:
            self._connection.execute(
                """
                UPDATE report_schedule SET interval_seconds = ?, next_run_at = ?
                WHERE schedule_id = 'weekly'
                """,
                (self._interval_seconds, (now + timedelta(seconds=self._interval_seconds)).isoformat()),
            )
        return report

    def generate_now(self) -> dict[str, object]:
        return self._store_snapshot(self._now())

    def _store_snapshot(self, now: datetime) -> dict[str, object]:
        snapshot = _validate_snapshot(self._snapshot_builder())
        report_id = uuid.uuid4().hex
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO report_runs (report_id, generated_at, snapshot_json)
                VALUES (?, ?, ?)
                """,
                (
                    report_id,
                    now.isoformat(),
                    json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                ),
            )
        return {"report_id": report_id, "generated_at": now.isoformat(), **snapshot}

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            generated = self.run_if_due()
            if generated is not None:
                continue
            delay = max(1.0, min((self.next_run_at - self._now()).total_seconds(), 3600.0))
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except TimeoutError:
                continue

    def latest(self) -> dict[str, object] | None:
        row = self._connection.execute(
            """
            SELECT report_id, generated_at, snapshot_json
            FROM report_runs ORDER BY generated_at DESC LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        snapshot = json.loads(row[2])
        return {"report_id": row[0], "generated_at": row[1], **snapshot}

    def close(self) -> None:
        self._connection.close()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("Report clock must return a timezone-aware datetime")
        return now.astimezone(UTC)


def _validate_snapshot(snapshot: Mapping[str, object]) -> dict[str, object]:
    if not isinstance(snapshot, Mapping):
        raise ValueError("Weekly report builder must return aggregate data")
    safe: dict[str, object] = {}
    for category, values in snapshot.items():
        if not isinstance(category, str) or not isinstance(values, (dict, int)):
            raise ValueError("Weekly report may contain only aggregate counters")
        if isinstance(values, dict):
            if any(
                not isinstance(key, str)
                or not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
                for key, value in values.items()
            ):
                raise ValueError("Weekly report counters must be non-negative integers")
            safe[category] = dict(values)
        else:
            if isinstance(values, bool) or values < 0:
                raise ValueError("Weekly report values must be non-negative integers")
            safe[category] = values
    return safe
