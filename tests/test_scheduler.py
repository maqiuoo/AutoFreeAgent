import asyncio
import sqlite3

import pytest

from autofreeagent.approvals import ApprovalLedger
from autofreeagent.scheduler import ResearchReuse, TaskRejected, TaskScheduler, TaskSpec
from autofreeagent.skills import SkillLibrary


class SlowExecutor:
    def __init__(self):
        self.active = 0
        self.max_active = 0

    async def execute(self, _task_id, step, *, approval_id=None, requester="system"):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(step.get("sleep", 0))
            return {"operation": step["operation"]}
        finally:
            self.active -= 1


@pytest.mark.asyncio
async def test_scheduler_caps_concurrency_and_persists_metadata(tmp_path):
    executor = SlowExecutor()
    scheduler = TaskScheduler(
        executor,
        task_root=str(tmp_path / "tasks"),
        max_concurrency=2,
        database_path=str(tmp_path / "state.sqlite3"),
    )
    states = [
        scheduler.submit(
            TaskSpec(f"task-{number}", ({"operation": "list_files", "sleep": 0.02},), owner_id=42)
        )
        for number in range(4)
    ]
    results = await asyncio.gather(
        *(scheduler.wait(state.task_id) for state in states)
    )

    assert executor.max_active == 2
    assert all(state.status == "completed" for state in results)
    assert scheduler.weekly_summary() == {"completed": 4}
    assert scheduler.get_task("task-1", owner_id=42) is not None
    assert scheduler.get_task("task-1", owner_id=99) is None
    with pytest.raises(TaskRejected):
        scheduler.submit(TaskSpec("bad", tuple({"operation": "x"} for _ in range(11))))
    scheduler.close()


@pytest.mark.asyncio
async def test_scheduler_cancellation_and_research_deduplication(tmp_path):
    executor = SlowExecutor()
    scheduler = TaskScheduler(executor, task_root=str(tmp_path / "tasks"))
    state = scheduler.submit(
        TaskSpec("cancel-me", ({"operation": "list_files", "sleep": 5},))
    )
    await asyncio.sleep(0)
    assert await scheduler.cancel(state.task_id)
    assert state.status == "cancelled"

    calls = 0

    async def researcher(query):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return {"source": query}

    first, second = await asyncio.gather(
        scheduler.run_research("Same query", researcher),
        scheduler.run_research(" same   query ", researcher),
    )
    assert first == second
    assert calls == 1
    scheduler.close()


@pytest.mark.asyncio
async def test_scheduler_resumes_only_after_matching_approval(tmp_path):
    approvals = ApprovalLedger(str(tmp_path / "state.sqlite3"))

    class ApprovalExecutor:
        async def execute(self, _task_id, _step, *, approval_id=None, requester="system"):
            approvals.require(
                "delete",
                "task:target",
                "Delete approved workspace file",
                approval_id,
                requester=requester,
            )
            return {"deleted": True}

    scheduler = TaskScheduler(
        ApprovalExecutor(),
        task_root=str(tmp_path / "tasks"),
        database_path=str(tmp_path / "state.sqlite3"),
    )
    state = scheduler.submit(
        TaskSpec("needs-approval", ({"operation": "delete_file"},), owner_id=42)
    )
    await scheduler.wait(state.task_id)
    assert state.status == "awaiting_approval"
    approval_id = state.approval_request_id
    assert approval_id is not None
    approvals.decide(approval_id, approved=True, requester="42")
    assert scheduler.resume_approved(approval_id)
    await scheduler.wait(state.task_id)
    assert state.status == "completed"
    approvals.close()
    scheduler.close()


@pytest.mark.asyncio
async def test_scheduler_persists_owner_status_and_cancels_interrupted_work_on_restart(tmp_path):
    database = str(tmp_path / "restart.sqlite3")
    scheduler = TaskScheduler(
        SlowExecutor(),
        task_root=str(tmp_path / "tasks"),
        database_path=database,
    )
    state = scheduler.submit(
        TaskSpec("interrupted-task", ({"operation": "list_files"},), owner_id=42)
    )
    await scheduler.wait(state.task_id)
    scheduler.close()

    connection = sqlite3.connect(database)
    connection.execute(
        """
        UPDATE task_runs
        SET status = 'running', finished_at = NULL, result_available = 0
        WHERE task_id = 'interrupted-task'
        """
    )
    connection.commit()
    connection.close()

    restarted = TaskScheduler(
        SlowExecutor(),
        task_root=str(tmp_path / "tasks"),
        database_path=database,
    )
    history = restarted.get_task("interrupted-task", owner_id=42)
    assert history is not None
    assert history.status == "cancelled"
    assert "cancelled after restart" in history.error
    assert history.completed_steps == 1
    assert not history.results_available
    assert restarted.get_task("interrupted-task", owner_id=99) is None
    restarted.close()


@pytest.mark.asyncio
async def test_research_dedup_uses_saved_skill_reference_after_scheduler_restart(tmp_path):
    database = str(tmp_path / "research.sqlite3")
    approvals = ApprovalLedger(database)
    library = SkillLibrary(database, approvals)
    scheduler = TaskScheduler(
        SlowExecutor(),
        task_root=str(tmp_path / "tasks"),
        database_path=database,
    )

    async def research(query):
        library.record_research(
            "saved_research",
            query,
            "A locally saved citation-backed result.",
            sources=(),
        )
        return "saved"

    assert await scheduler.run_research("A query", research) == "saved"
    scheduler.close()
    restarted = TaskScheduler(
        SlowExecutor(),
        task_root=str(tmp_path / "tasks"),
        database_path=database,
    )
    called = False

    async def must_not_research(_query):
        nonlocal called
        called = True
        raise AssertionError("a saved query must use its recorded reference")

    reused = await restarted.run_research(" a  query ", must_not_research)
    assert reused == ResearchReuse("saved_research", 1, 0)
    assert not called
    restarted.close()
    library.close()
    approvals.close()
