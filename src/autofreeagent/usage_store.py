"""SQLite persistence for per-resource usage and circuit-breaker state."""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from autofreeagent.model_client import ModelResponse, ModelServiceError
from autofreeagent.state_storage import prepare_database_file


@dataclass(frozen=True)
class CircuitState:
    consecutive_failures: int
    open_until: float | None


class UsageStore:
    def __init__(self, database_path: str) -> None:
        prepare_database_file(database_path)
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS resource_attempts (
                id INTEGER PRIMARY KEY,
                observed_at TEXT NOT NULL,
                source_id TEXT NOT NULL,
                model_alias TEXT NOT NULL,
                status_code INTEGER,
                outcome TEXT NOT NULL,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                total_tokens INTEGER,
                quota_headers TEXT NOT NULL,
                error_category TEXT
            );
            CREATE INDEX IF NOT EXISTS resource_attempts_source_time
                ON resource_attempts (source_id, id DESC);
            CREATE TABLE IF NOT EXISTS resource_state (
                source_id TEXT PRIMARY KEY,
                consecutive_failures INTEGER NOT NULL,
                open_until REAL
            );
            """
        )

    def circuit_state(self, source_id: str) -> CircuitState:
        row = self._connection.execute(
            "SELECT consecutive_failures, open_until FROM resource_state WHERE source_id = ?",
            (source_id,),
        ).fetchone()
        if row is None:
            return CircuitState(consecutive_failures=0, open_until=None)
        return CircuitState(consecutive_failures=row[0], open_until=row[1])

    def record_success(
        self, source_id: str, model_alias: str, response: ModelResponse, observed_at: float
    ) -> None:
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO resource_attempts (
                    observed_at, source_id, model_alias, status_code, outcome,
                    prompt_tokens, completion_tokens, total_tokens, quota_headers, error_category
                ) VALUES (?, ?, ?, ?, 'success', ?, ?, ?, ?, NULL)
                """,
                (
                    _iso_time(observed_at),
                    source_id,
                    model_alias,
                    response.status_code,
                    response.prompt_tokens,
                    response.completion_tokens,
                    response.total_tokens,
                    _serialize_headers(response.quota_headers),
                ),
            )
            self._connection.execute(
                """
                INSERT INTO resource_state (source_id, consecutive_failures, open_until)
                VALUES (?, 0, NULL)
                ON CONFLICT(source_id) DO UPDATE SET
                    consecutive_failures = 0, open_until = NULL
                """,
                (source_id,),
            )

    def record_failure(
        self,
        source_id: str,
        model_alias: str,
        error: ModelServiceError,
        *,
        observed_at: float,
        failure_threshold: int,
        cooldown_seconds: int,
    ) -> CircuitState:
        with self._connection:
            previous = self._connection.execute(
                "SELECT consecutive_failures FROM resource_state WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            failures = (previous[0] if previous is not None else 0) + 1
            open_until = None
            if error.status_code == 429 or failures >= failure_threshold:
                delay = max(
                    cooldown_seconds,
                    _retry_after_seconds(error.quota_headers, observed_at),
                )
                open_until = observed_at + delay

            self._connection.execute(
                """
                INSERT INTO resource_attempts (
                    observed_at, source_id, model_alias, status_code, outcome,
                    prompt_tokens, completion_tokens, total_tokens, quota_headers, error_category
                ) VALUES (?, ?, ?, ?, 'failure', NULL, NULL, NULL, ?, ?)
                """,
                (
                    _iso_time(observed_at),
                    source_id,
                    model_alias,
                    error.status_code,
                    _serialize_headers(error.quota_headers),
                    error.error_category,
                ),
            )
            self._connection.execute(
                """
                INSERT INTO resource_state (source_id, consecutive_failures, open_until)
                VALUES (?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    consecutive_failures = excluded.consecutive_failures,
                    open_until = excluded.open_until
                """,
                (source_id, failures, open_until),
            )
        return CircuitState(consecutive_failures=failures, open_until=open_until)

    def recent_attempts(self, limit: int = 100) -> list[dict[str, object]]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        rows = self._connection.execute(
            """
            SELECT observed_at, source_id, model_alias, status_code, outcome,
                   prompt_tokens, completion_tokens, total_tokens, quota_headers,
                   error_category
            FROM resource_attempts ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [
            {
                "observed_at": row[0],
                "source_id": row[1],
                "model_alias": row[2],
                "status_code": row[3],
                "outcome": row[4],
                "prompt_tokens": row[5],
                "completion_tokens": row[6],
                "total_tokens": row[7],
                "quota_headers": json.loads(row[8]),
                "error_category": row[9],
            }
            for row in rows
        ]

    def weekly_summary(self) -> dict[str, int]:
        since = datetime.now(UTC).timestamp() - 7 * 24 * 60 * 60
        rows = self._connection.execute(
            """
            SELECT outcome, COUNT(*) FROM resource_attempts
            WHERE julianday(observed_at) >= julianday(?)
            GROUP BY outcome
            """,
            (_iso_time(since),),
        ).fetchall()
        return {str(outcome): int(count) for outcome, count in rows}

    def close(self) -> None:
        self._connection.close()


def _iso_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _serialize_headers(headers: dict[str, str]) -> str:
    return json.dumps(headers, sort_keys=True, separators=(",", ":"))


def _retry_after_seconds(headers: dict[str, str], now: float) -> float:
    milliseconds = headers.get("retry-after-ms")
    if milliseconds is not None:
        try:
            parsed = float(milliseconds) / 1000
            return max(0.0, parsed) if math.isfinite(parsed) else 0.0
        except ValueError:
            pass

    retry_after = headers.get("retry-after")
    if retry_after is None:
        return 0.0
    try:
        parsed = float(retry_after)
        return max(0.0, parsed) if math.isfinite(parsed) else 0.0
    except ValueError:
        try:
            reset_at = parsedate_to_datetime(retry_after)
        except (TypeError, ValueError, OverflowError):
            return 0.0
        if reset_at.tzinfo is None:
            reset_at = reset_at.replace(tzinfo=UTC)
        try:
            return max(0.0, reset_at.timestamp() - now)
        except (OverflowError, OSError):
            return 0.0
