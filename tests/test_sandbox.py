import asyncio
import json
import os

import pytest

from autofreeagent.approvals import ApprovalLedger, ApprovalRequired
from autofreeagent.sandbox import DockerSandboxExecutor, SandboxError, SandboxUnavailable
from autofreeagent.sandbox_worker import OperationError, perform_operation


def test_worker_supports_workspace_search_and_safe_file_operations(tmp_path):
    workspace = tmp_path / "job"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("Alpha\nPrivate project\n", encoding="utf-8")

    assert perform_operation(workspace, {"operation": "list_files"}) == {
        "files": ["notes.txt"]
    }
    matches = perform_operation(
        workspace, {"operation": "search_text", "query": "private"}
    )
    assert matches["matches"][0]["line"] == 2
    assert perform_operation(
        workspace,
        {"operation": "write_text", "path": "new.txt", "text": "safe"},
    )["written"]
    with pytest.raises(OperationError):
        perform_operation(
            workspace,
            {"operation": "write_text", "path": "notes.txt", "text": "overwrite"},
        )
    assert perform_operation(
        workspace,
        {"operation": "overwrite_text", "path": "notes.txt", "text": "approved"},
    )["overwritten"]


@pytest.mark.parametrize("path", ["../outside.txt", "C:/outside.txt", "/etc/passwd"])
def test_worker_rejects_paths_outside_workspace(tmp_path, path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(OperationError):
        perform_operation(workspace, {"operation": "read_text", "path": path})


def test_worker_reports_missing_ffmpeg_without_host_fallback(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "input.mp4").write_bytes(b"not-media")

    def missing_ffmpeg(*_args, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr("autofreeagent.sandbox_worker.subprocess.run", missing_ffmpeg)
    with pytest.raises(OperationError, match="ffmpeg is unavailable in the sandbox"):
        perform_operation(
            workspace,
            {
                "operation": "ffmpeg_extract_audio",
                "input": "input.mp4",
                "output": "output.mp3",
            },
        )


@pytest.mark.asyncio
async def test_missing_docker_refuses_execution_without_host_fallback(tmp_path, monkeypatch):
    approvals = ApprovalLedger(":memory:")
    monkeypatch.setattr("autofreeagent.sandbox.shutil.which", lambda _binary: None)
    executor = DockerSandboxExecutor(
        str(tmp_path / "tasks"), approvals, docker_binary="docker-not-installed"
    )

    with pytest.raises(SandboxUnavailable, match="without host execution"):
        await executor.execute("task-1", {"operation": "list_files"})
    assert not (tmp_path / "tasks" / "task-1").exists()
    approvals.close()


@pytest.mark.asyncio
async def test_docker_invocation_is_locked_down_and_uses_no_shell(tmp_path, monkeypatch):
    approvals = ApprovalLedger(":memory:")
    monkeypatch.setattr("autofreeagent.sandbox.shutil.which", lambda _binary: "docker.exe")
    captured = {}

    class Process:
        returncode = 0

        async def communicate(self, payload):
            captured["payload"] = payload
            return b'{"ok":true,"result":{"files":[]}}', b""

    async def spawn(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    executor = DockerSandboxExecutor(str(tmp_path / "tasks"), approvals)

    result = await executor.execute("task-1", {"operation": "list_files"})

    assert result == {"files": []}
    assert "--network=none" in captured["args"]
    assert "--read-only" in captured["args"]
    assert "--cap-drop=ALL" in captured["args"]
    expected_user = (
        f"--user={os.getuid()}:{os.getgid()}"
        if os.name == "posix"
        else "--user=65532:65532"
    )
    assert expected_user in captured["args"]
    assert captured["kwargs"] == {
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    assert json.loads(captured["payload"]) == {"operation": "list_files"}
    approvals.close()


@pytest.mark.asyncio
async def test_cancelling_docker_operation_terminates_the_worker_process(tmp_path, monkeypatch):
    approvals = ApprovalLedger(":memory:")
    monkeypatch.setattr("autofreeagent.sandbox.shutil.which", lambda _binary: "docker.exe")

    class Process:
        returncode = None
        killed = False

        async def communicate(self, _payload):
            await asyncio.Future()

        def kill(self):
            self.killed = True
            self.returncode = -9

        async def wait(self):
            return self.returncode

    process = Process()

    async def spawn(*_args, **_kwargs):
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    executor = DockerSandboxExecutor(str(tmp_path / "tasks"), approvals)
    execution = asyncio.create_task(
        executor.execute("task-1", {"operation": "list_files"})
    )
    await asyncio.sleep(0)
    execution.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execution
    assert process.killed
    approvals.close()


@pytest.mark.asyncio
async def test_delete_requires_single_use_approval_before_container_starts(tmp_path):
    approvals = ApprovalLedger(":memory:")
    executor = DockerSandboxExecutor(str(tmp_path / "tasks"), approvals)
    with pytest.raises(ApprovalRequired) as request:
        await executor.execute(
            "task-1", {"operation": "delete_file", "path": "notes.txt"}, requester="42"
        )
    assert len(approvals.pending(requester="42")) == 1
    approvals.close()
