"""Bounded asyncio task scheduling with cancellation and deduplicated research."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from autofreeagent.approvals import ApprovalRequired
from autofreeagent.skills import query_digest
from autofreeagent.state_storage import prepare_database_file


class TaskRejected(ValueError):
    """A task did not satisfy scheduler safety or capacity limits."""


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    steps: tuple[dict[str, Any], ...]
    requires_gui: bool = False
    owner_id: int | None = None


@dataclass
class ScheduledTask:
    task_id: str
    owner_id: int | None = None
    status: str = "queued"
    started_at: str | None = None
    finished_at: str | None = None
    results: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    completed_steps: int = 0
    approval_request_id: str | None = None
    results_available: bool = True


@dataclass(frozen=True)
class ResearchReuse:
    skill_name: str
    skill_version: int
    source_count: int


class TaskScheduler:
    def __init__(
        self,
        executor: Any,
        *,
        task_root: str,
        max_concurrency: int = 3,
        max_steps: int = 10,
        timeout_seconds: int = 120,
        database_path: str = ":memory:",
    ) -> None:
        if max_concurrency < 1 or max_steps < 1 or timeout_seconds < 1:
            raise ValueError("Concurrency, step, and timeout limits must be positive")
        self._executor = executor
        self._task_root = task_root
        self._max_steps = max_steps
        self._timeout_seconds = timeout_seconds
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._gui_lock = asyncio.Lock()
        self._tasks: dict[str, ScheduledTask] = {}
        self._running: dict[str, asyncio.Task[None]] = {}
        self._task_specs: dict[str, TaskSpec] = {}
        self._research_lock = asyncio.Lock()
        self._research_cache: dict[str, Any] = {}
        self._research_inflight: dict[str, asyncio.Future[Any]] = {}
        prepare_database_file(database_path)
        self._connection = sqlite3.connect(database_path, timeout=5.0)
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS task_runs (
                task_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                submitted_at TEXT NOT NULL,
                started_at TEXT,
                finished_at TEXT,
                step_count INTEGER NOT NULL,
                completed_steps INTEGER NOT NULL,
                requires_gui INTEGER NOT NULL,
                error_category TEXT,
                owner_id INTEGER,
                result_available INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        columns = {
            row[1] for row in self._connection.execute("PRAGMA table_info(task_runs)")
        }
        if "owner_id" not in columns:
            self._connection.execute("ALTER TABLE task_runs ADD COLUMN owner_id INTEGER")
        if "result_available" not in columns:
            self._connection.execute(
                "ALTER TABLE task_runs ADD COLUMN result_available INTEGER NOT NULL DEFAULT 0"
            )
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS research_runs (
                id INTEGER PRIMARY KEY,
                query_hash TEXT NOT NULL,
                skill_name TEXT NOT NULL,
                skill_version INTEGER NOT NULL,
                source_count INTEGER NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        )
        now = datetime.now(UTC).isoformat()
        with self._connection:
            self._connection.execute(
                """
                UPDATE task_runs
                SET status = 'cancelled', finished_at = ?,
                    error_category = 'cancelled_on_restart', result_available = 0
                WHERE status IN ('queued', 'running', 'awaiting_approval')
                """,
                (now,),
            )
        self._connection.commit()

    def submit(self, spec: TaskSpec) -> ScheduledTask:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", spec.task_id):
            raise TaskRejected("Task ID contains invalid characters")
        if not spec.steps or len(spec.steps) > self._max_steps:
            raise TaskRejected(f"Tasks must contain 1 to {self._max_steps} steps")
        if spec.task_id in self._tasks or self._connection.execute(
            "SELECT 1 FROM task_runs WHERE task_id = ?", (spec.task_id,)
        ).fetchone():
            raise TaskRejected("Task ID is already in use")
        spec = TaskSpec(
            spec.task_id,
            tuple(dict(step) for step in spec.steps),
            spec.requires_gui,
            spec.owner_id,
        )
        state = ScheduledTask(task_id=spec.task_id, owner_id=spec.owner_id)
        self._tasks[spec.task_id] = state
        self._persist(spec, state, status="queued")
        task = asyncio.create_task(self._run(spec, state), name=f"task-{spec.task_id}")
        self._running[spec.task_id] = task
        task.add_done_callback(lambda _finished: self._running.pop(spec.task_id, None))
        return state

    async def wait(self, task_id: str) -> ScheduledTask:
        state = self._tasks.get(task_id)
        if state is None:
            raise TaskRejected("Task was not found")
        task = self._running.get(task_id)
        if task is not None:
            await task
        return state

    async def cancel(self, task_id: str) -> bool:
        task = self._running.get(task_id)
        if task is None:
            state = self._tasks.get(task_id)
            if state is None or state.status != "awaiting_approval":
                return False
            state.status = "cancelled"
            state.finished_at = datetime.now(UTC).isoformat()
            self._update_state(state)
            return True
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return True

    def resume_approved(self, approval_id: str) -> bool:
        for task_id, state in self._tasks.items():
            if state.status != "awaiting_approval" or state.approval_request_id != approval_id:
                continue
            state.approval_request_id = None
            state.status = "queued"
            state.finished_at = None
            task = asyncio.create_task(
                self._run(
                    self._spec_for(state),
                    state,
                    approval_for_step=approval_id,
                ),
                name=f"task-{task_id}-retry",
            )
            self._running[task_id] = task
            task.add_done_callback(lambda _finished, task_id=task_id: self._running.pop(task_id, None))
            self._update_state(state)
            return True
        return False

    def deny_approval(self, approval_id: str) -> bool:
        for state in self._tasks.values():
            if (
                state.status == "awaiting_approval"
                and state.approval_request_id == approval_id
            ):
                state.approval_request_id = None
                state.status = "denied"
                state.finished_at = datetime.now(UTC).isoformat()
                self._update_state(state)
                return True
        return False

    def get_task(self, task_id: str, *, owner_id: int) -> ScheduledTask | None:
        state = self._tasks.get(task_id)
        if state is not None:
            return state if state.owner_id == owner_id else None
        row = self._connection.execute(
            """
            SELECT owner_id, status, started_at, finished_at, completed_steps,
                   error_category, result_available
            FROM task_runs WHERE task_id = ?
            """,
            (task_id,),
        ).fetchone()
        if row is None or row[0] is None or int(row[0]) != owner_id:
            return None
        error_messages = {
            "cancelled_on_restart": (
                "Task was cancelled after restart; operation plans are not persisted."
            ),
            "cancelled_on_shutdown": (
                "Task was cancelled during shutdown; operation plans are not persisted."
            ),
            "cancelled_by_user": "Task was cancelled by its owner.",
            "task_step_failed": "Task step failed.",
            "timeout": "Task exceeded its wall-clock time limit.",
        }
        return ScheduledTask(
            task_id=task_id,
            owner_id=owner_id,
            status=str(row[1]),
            started_at=row[2],
            finished_at=row[3],
            completed_steps=int(row[4]),
            error=error_messages.get(row[5]),
            results_available=bool(row[6]),
        )

    def list_tasks(self) -> list[ScheduledTask]:
        return list(self._tasks.values())

    async def run_research(
        self, query: str, researcher: Callable[[str], Awaitable[Any]]
    ) -> Any:
        normalized = " ".join(query.casefold().split())
        if not normalized:
            raise TaskRejected("Research query must not be empty")
        key = query_digest(normalized)
        cached_reference = self._connection.execute(
            """
            SELECT skill_name, skill_version, source_count
            FROM research_runs WHERE query_hash = ?
            ORDER BY id DESC LIMIT 1
            """,
            (key,),
        ).fetchone()
        if cached_reference is not None:
            return ResearchReuse(
                str(cached_reference[0]),
                int(cached_reference[1]),
                int(cached_reference[2]),
            )
        async with self._research_lock:
            if key in self._research_cache:
                return self._research_cache[key]
            future = self._research_inflight.get(key)
            if future is None:
                future = asyncio.get_running_loop().create_future()
                self._research_inflight[key] = future
                owner = True
            else:
                owner = False

        if not owner:
            return await future
        try:
            result = await researcher(query)
        except asyncio.CancelledError as exc:
            async with self._research_lock:
                self._research_inflight.pop(key, None)
                if not future.done():
                    future.set_exception(exc)
                    future.exception()
            raise
        except Exception as exc:
            async with self._research_lock:
                self._research_inflight.pop(key, None)
                if not future.done():
                    future.set_exception(exc)
                    future.exception()
            raise
        async with self._research_lock:
            self._research_cache[key] = result
            self._research_inflight.pop(key, None)
            if not future.done():
                future.set_result(result)
        return result

    def _spec_for(self, state: ScheduledTask) -> TaskSpec:
        return self._task_specs[state.task_id]

    async def _run(
        self,
        spec: TaskSpec,
        state: ScheduledTask,
        *,
        approval_for_step: str | None = None,
    ) -> None:
        self._task_specs[spec.task_id] = spec
        state.status = "running"
        if state.started_at is None:
            state.started_at = datetime.now(UTC).isoformat()
        self._update_state(state)
        lock = self._gui_lock if spec.requires_gui else _NullAsyncLock()
        try:
            async with asyncio.timeout(self._timeout_seconds):
                async with self._semaphore:
                    async with lock:
                        while state.completed_steps < len(spec.steps):
                            index = state.completed_steps
                            step = spec.steps[index]
                            try:
                                result = await self._executor.execute(
                                    spec.task_id,
                                    step,
                                    approval_id=(
                                        approval_for_step
                                        if index == state.completed_steps
                                        else None
                                    ),
                                    requester=str(spec.owner_id or "system"),
                                )
                            except ApprovalRequired as exc:
                                state.status = "awaiting_approval"
                                state.approval_request_id = exc.request_id
                                self._update_state(state)
                                return
                            state.results.append(result)
                            state.completed_steps += 1
                            self._update_state(state)
        except asyncio.CancelledError:
            state.status = "cancelled"
            state.error = "Task was cancelled by its owner."
            raise
        except TimeoutError:
            state.status = "timed_out"
            state.error = "Task exceeded its wall-clock time limit"
        except Exception as exc:
            state.status = "failed"
            state.error = "Task step failed"
        else:
            state.status = "completed"
        finally:
            state.finished_at = datetime.now(UTC).isoformat()
            self._update_state(state)

    def _persist(
        self, spec: TaskSpec, state: ScheduledTask, *, status: str
    ) -> None:
        with self._connection:
            self._connection.execute(
                """
                INSERT INTO task_runs (
                    task_id, status, submitted_at, step_count, completed_steps,
                    requires_gui, error_category, owner_id, result_available
                ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, 0)
                """,
                (
                    spec.task_id,
                    status,
                    datetime.now(UTC).isoformat(),
                    len(spec.steps),
                    state.completed_steps,
                    int(spec.requires_gui),
                    spec.owner_id,
                ),
            )

    def _update_state(self, state: ScheduledTask) -> None:
        with self._connection:
            self._connection.execute(
                """
                UPDATE task_runs SET status = ?, started_at = ?, finished_at = ?,
                    completed_steps = ?, error_category = ?, owner_id = ?,
                    result_available = 0
                WHERE task_id = ?
                """,
                (
                    state.status,
                    state.started_at,
                    state.finished_at,
                    state.completed_steps,
                    _error_category(state),
                    state.owner_id,
                    state.task_id,
                ),
            )

    def weekly_summary(self) -> dict[str, int]:
        since = (datetime.now(UTC).timestamp() - 7 * 24 * 60 * 60)
        rows = self._connection.execute(
            """
            SELECT status, COUNT(*) FROM task_runs
            WHERE julianday(submitted_at) >= julianday(?)
            GROUP BY status
            """,
            (datetime.fromtimestamp(since, UTC).isoformat(),),
        ).fetchall()
        return {str(status): int(count) for status, count in rows}

    async def shutdown(self) -> None:
        running = list(self._running.values())
        for task in running:
            task.cancel()
        results = await asyncio.gather(*running, return_exceptions=True)
        if any(
            isinstance(result, BaseException)
            and not isinstance(result, asyncio.CancelledError)
            for result in results
        ):
            raise RuntimeError("A task failed while the scheduler was shutting down")
        for state in self._tasks.values():
            if state.status == "awaiting_approval":
                state.status = "cancelled"
                state.error = "Task was cancelled during process shutdown."
                state.finished_at = datetime.now(UTC).isoformat()
                self._update_state(state)
        self.close()

    def close(self) -> None:
        self._connection.close()


class _NullAsyncLock:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        return None


def _error_category(state: ScheduledTask) -> str | None:
    if state.status == "cancelled":
        if state.error == "cancelled_on_restart":
            return "cancelled_on_restart"
        if state.error == "Task was cancelled by its owner.":
            return "cancelled_by_user"
        if state.error == "Task was cancelled during process shutdown.":
            return "cancelled_on_shutdown"
        return "cancelled"
    if state.status == "failed":
        return "task_step_failed"
    if state.status == "timed_out":
        return "timeout"
    return None
