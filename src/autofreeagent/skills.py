"""Versioned local skill library, source ledger, and reversible optimization."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import SplitResult, urlsplit

from autofreeagent.approvals import ApprovalLedger
from autofreeagent.state_storage import prepare_database_file

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
MAX_SKILL_BYTES = 64 * 1024


@dataclass(frozen=True)
class SkillVersion:
    name: str
    version: int
    content: str
    content_hash: str
    created_at: str
    change_reason: str
    restored_from: int | None


class SkillLibrary:
    def __init__(self, database_path: str, approvals: ApprovalLedger) -> None:
        prepare_database_file(database_path)
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS skill_versions (
                name TEXT NOT NULL,
                version INTEGER NOT NULL,
                content TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                change_reason TEXT NOT NULL,
                restored_from INTEGER,
                PRIMARY KEY (name, version)
            );
            CREATE TABLE IF NOT EXISTS skill_sources (
                name TEXT NOT NULL,
                version INTEGER NOT NULL,
                source_url TEXT NOT NULL,
                source_title TEXT NOT NULL,
                policy_status TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS skill_feedback (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                version INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                rating INTEGER NOT NULL CHECK (rating IN (-1, 1)),
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS skill_reuse (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                version INTEGER NOT NULL,
                user_id TEXT NOT NULL,
                used_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS research_runs (
                id INTEGER PRIMARY KEY,
                query_hash TEXT NOT NULL,
                skill_name TEXT NOT NULL,
                skill_version INTEGER NOT NULL,
                source_count INTEGER NOT NULL,
                recorded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS skill_optimizations (
                proposal_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                base_version INTEGER NOT NULL,
                proposed_content TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                applied_version INTEGER
            );
            """
        )
        self._connection.commit()
        self._approvals = approvals

    def create(
        self,
        name: str,
        content: str,
        *,
        sources: tuple[tuple[str, str, str], ...] = (),
        reason: str = "created",
    ) -> SkillVersion:
        _validate_content(name, content)
        _validate_sources(sources)
        if self._connection.execute(
            "SELECT 1 FROM skill_versions WHERE name = ? LIMIT 1", (name,)
        ).fetchone():
            raise ValueError("Skill already exists; use revise to retain its history")
        with self._connection:
            version = self._next_version(name)
            result = self._insert_version(name, version, content, reason, None)
            self._insert_sources(name, version, sources)
        return result

    def revise(
        self,
        name: str,
        content: str,
        *,
        sources: tuple[tuple[str, str, str], ...] = (),
        reason: str = "revised",
    ) -> SkillVersion:
        _validate_content(name, content)
        _validate_sources(sources)
        if self._connection.execute(
            "SELECT 1 FROM skill_versions WHERE name = ? LIMIT 1", (name,)
        ).fetchone() is None:
            raise KeyError("Skill does not exist; use create for a new skill")
        with self._connection:
            version = self._next_version(name)
            result = self._insert_version(name, version, content, reason, None)
            self._insert_sources(name, version, sources)
        return result

    def list_skills(self) -> list[SkillVersion]:
        rows = self._connection.execute(
            """
            SELECT s.name, s.version, s.content, s.content_hash, s.created_at,
                   s.change_reason, s.restored_from
            FROM skill_versions AS s
            JOIN (
                SELECT name, MAX(version) AS version
                FROM skill_versions GROUP BY name
            ) AS latest ON latest.name = s.name AND latest.version = s.version
            ORDER BY s.name
            """
        ).fetchall()
        return [_version_from_row(row) for row in rows]

    def history(self, name: str) -> list[SkillVersion]:
        rows = self._connection.execute(
            """
            SELECT name, version, content, content_hash, created_at, change_reason, restored_from
            FROM skill_versions WHERE name = ? ORDER BY version
            """,
            (name,),
        ).fetchall()
        return [_version_from_row(row) for row in rows]

    def get(self, name: str, version: int | None = None) -> SkillVersion:
        if version is None:
            row = self._connection.execute(
                """
                SELECT name, version, content, content_hash, created_at, change_reason, restored_from
                FROM skill_versions WHERE name = ? ORDER BY version DESC LIMIT 1
                """,
                (name,),
            ).fetchone()
        else:
            row = self._connection.execute(
                """
                SELECT name, version, content, content_hash, created_at, change_reason, restored_from
                FROM skill_versions WHERE name = ? AND version = ?
                """,
                (name, version),
            ).fetchone()
        if row is None:
            raise KeyError("Skill version was not found")
        return _version_from_row(row)

    def reuse(self, name: str, *, user_id: str) -> str:
        skill = self.get(name)
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO skill_reuse (name, version, user_id, used_at)
                VALUES (?, ?, ?, ?)
                """,
                (skill.name, skill.version, user_id[:128], _now()),
            )
        return skill.content

    def record_research(
        self,
        name: str,
        query: str,
        summary: str,
        *,
        sources: tuple[tuple[str, str, str], ...],
        refresh: bool = False,
    ) -> SkillVersion:
        query_hash = query_digest(query)
        if not query_hash:
            raise ValueError("Research query must not be empty")
        if not refresh:
            existing = self.find_research(query, skill_name=name)
            if existing is not None:
                return existing
        exists = self._connection.execute(
            "SELECT 1 FROM skill_versions WHERE name = ? LIMIT 1", (name,)
        ).fetchone()
        if exists:
            version = self.revise(
                name,
                summary,
                sources=sources,
                reason="refreshed research with source ledger",
            )
        else:
            version = self.create(
                name,
                summary,
                sources=sources,
                reason="research with source ledger",
            )
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO research_runs (
                    query_hash, skill_name, skill_version, source_count, recorded_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (query_hash, name, version.version, len(sources), _now()),
            )
        return version

    def find_research(
        self, query: str, *, skill_name: str | None = None
    ) -> SkillVersion | None:
        query_hash = query_digest(query)
        if not query_hash:
            return None
        if skill_name is None:
            row = self._connection.execute(
                """
                SELECT skill_name, skill_version FROM research_runs
                WHERE query_hash = ? ORDER BY id DESC LIMIT 1
                """,
                (query_hash,),
            ).fetchone()
        else:
            row = self._connection.execute(
                """
                SELECT skill_name, skill_version FROM research_runs
                WHERE query_hash = ? AND skill_name = ? ORDER BY id DESC LIMIT 1
                """,
                (query_hash, skill_name),
            ).fetchone()
        if row is None:
            return None
        return self.get(str(row[0]), int(row[1]))

    def reuse_summary(self) -> dict[str, int]:
        row = self._connection.execute(
            "SELECT COUNT(*), COUNT(DISTINCT query_hash) FROM research_runs"
        ).fetchone()
        return {"research_runs": row[0] or 0, "unique_queries": row[1] or 0}

    def feedback(
        self, name: str, version: int, *, user_id: str, rating: int
    ) -> None:
        if rating not in {-1, 1}:
            raise ValueError("Skill feedback rating must be +1 or -1")
        self.get(name, version)
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO skill_feedback (name, version, user_id, rating, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (name, version, user_id[:128], rating, _now()),
            )

    def feedback_summary(self, *, since_days: int | None = None) -> dict[str, int]:
        if since_days is None:
            row = self._connection.execute(
                """
                SELECT COUNT(*), SUM(CASE WHEN rating = 1 THEN 1 ELSE 0 END),
                       SUM(CASE WHEN rating = -1 THEN 1 ELSE 0 END)
                FROM skill_feedback
                """
            ).fetchone()
        else:
            if since_days <= 0:
                raise ValueError("since_days must be positive")
            since = datetime.now(UTC).timestamp() - since_days * 24 * 60 * 60
            row = self._connection.execute(
                """
                SELECT COUNT(*), SUM(CASE WHEN rating = 1 THEN 1 ELSE 0 END),
                       SUM(CASE WHEN rating = -1 THEN 1 ELSE 0 END)
                FROM skill_feedback WHERE julianday(created_at) >= julianday(?)
                """,
                (datetime.fromtimestamp(since, UTC).isoformat(),),
            ).fetchone()
        return {
            "total": row[0] or 0,
            "positive": row[1] or 0,
            "negative": row[2] or 0,
        }

    def propose_optimization(
        self, name: str, proposed_content: str, *, reason: str
    ) -> str:
        _validate_content(name, proposed_content)
        if not reason.strip() or len(reason) > 1000:
            raise ValueError("Optimization reason must contain 1 to 1000 characters")
        base = self.get(name)
        proposal_id = uuid.uuid4().hex
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO skill_optimizations (
                    proposal_id, name, base_version, proposed_content, reason, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (proposal_id, name, base.version, proposed_content, reason, _now()),
            )
        return proposal_id

    def apply_optimization(
        self,
        proposal_id: str,
        *,
        approval_id: str | None = None,
        requester: str = "system",
    ) -> SkillVersion:
        row = self._connection.execute(
            """
            SELECT name, base_version, proposed_content, reason, status
            FROM skill_optimizations WHERE proposal_id = ?
            """,
            (proposal_id,),
        ).fetchone()
        if row is None or row[4] != "pending":
            raise ValueError("Optimization proposal is unavailable")
        name, base_version, content, reason, _status = row
        latest = self.get(name)
        if latest.version != base_version:
            raise ValueError("Skill changed after this proposal; review a new proposal")
        self._approvals.require(
            "skill_apply",
            proposal_id,
            f"Apply reversible skill optimization for '{name}'",
            approval_id,
            requester=requester,
        )
        with self._connection:
            version = self._next_version(name)
            result = self._insert_version(name, version, content, f"optimization: {reason}", None)
            self._connection.execute(
                """
                UPDATE skill_optimizations SET status = 'applied', applied_version = ?
                WHERE proposal_id = ? AND status = 'pending'
                """,
                (version, proposal_id),
            )
        return result

    def undo(self, name: str, version: int) -> SkillVersion:
        current = self.get(name)
        if current.version != version:
            raise ValueError("Undo target does not match the current skill version")
        if version <= 1:
            raise ValueError("The initial skill version has no earlier version to restore")
        previous = self.get(name, version - 1)
        with self._connection:
            restored_version = self._next_version(name)
            restored = self._insert_version(
                name,
                restored_version,
                previous.content,
                f"undo of version {version}",
                version - 1,
            )
            sources = self._connection.execute(
                """
                SELECT source_url, source_title, policy_status
                FROM skill_sources WHERE name = ? AND version = ?
                """,
                (name, version - 1),
            ).fetchall()
            self._insert_sources(
                name,
                restored_version,
                tuple((row[0], row[1], row[2]) for row in sources),
            )
            return restored

    def source_history(self, name: str, version: int) -> list[dict[str, str]]:
        rows = self._connection.execute(
            """
            SELECT source_url, source_title, policy_status, recorded_at
            FROM skill_sources WHERE name = ? AND version = ? ORDER BY recorded_at
            """,
            (name, version),
        ).fetchall()
        return [
            {
                "url": row[0],
                "title": row[1],
                "policy_status": row[2],
                "recorded_at": row[3],
            }
            for row in rows
        ]

    def close(self) -> None:
        self._connection.close()

    def _next_version(self, name: str) -> int:
        row = self._connection.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 FROM skill_versions WHERE name = ?",
            (name,),
        ).fetchone()
        return int(row[0])

    def _insert_version(
        self,
        name: str,
        version: int,
        content: str,
        reason: str,
        restored_from: int | None,
    ) -> SkillVersion:
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        created_at = _now()
        self._connection.execute(
            """
            INSERT INTO skill_versions (
                name, version, content, content_hash, created_at, change_reason, restored_from
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (name, version, content, content_hash, created_at, reason, restored_from),
        )
        return SkillVersion(
            name, version, content, content_hash, created_at, reason, restored_from
        )

    def _insert_sources(
        self, name: str, version: int, sources: tuple[tuple[str, str, str], ...]
    ) -> None:
        self._connection.executemany(
            """
            INSERT INTO skill_sources (name, version, source_url, source_title, policy_status, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [(name, version, url, title, policy, _now()) for url, title, policy in sources],
        )


def _validate_content(name: str, content: str) -> None:
    if not _NAME.fullmatch(name):
        raise ValueError("Skill name contains invalid characters")
    if not content.strip() or len(content.encode("utf-8")) > MAX_SKILL_BYTES:
        raise ValueError("Skill content must be non-empty and no larger than 64 KiB")


def _validate_sources(sources: tuple[tuple[str, str, str], ...]) -> None:
    for url, title, _policy in sources:
        parts = urlsplit(url)
        if (
            not _valid_source_locator(parts)
            or not title.strip()
            or len(title) > 300
        ):
            raise ValueError("Each source needs a valid locator and concise title")


def _valid_source_locator(parts: SplitResult) -> bool:
    if parts.scheme in {"https", "http"}:
        return bool(parts.hostname) and parts.username is None and parts.password is None
    if parts.scheme == "local":
        return bool(parts.netloc and parts.path) and ".." not in parts.path.split("/")
    if parts.scheme == "skill":
        return bool(parts.netloc and re.fullmatch(r"/v[1-9][0-9]*", parts.path))
    return False


def query_digest(query: str) -> str:
    normalized_query = " ".join(query.casefold().split())
    if not normalized_query:
        return ""
    return hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()


def _version_from_row(row: tuple[object, ...]) -> SkillVersion:
    return SkillVersion(
        name=str(row[0]),
        version=int(row[1]),
        content=str(row[2]),
        content_hash=str(row[3]),
        created_at=str(row[4]),
        change_reason=str(row[5]),
        restored_from=None if row[6] is None else int(row[6]),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat()
