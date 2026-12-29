"""Docker-only execution for bounded task workspace operations."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

from autofreeagent.approvals import ApprovalLedger

_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
_ALLOWED_OPERATIONS = frozenset(
    {
        "list_files",
        "read_text",
        "write_text",
        "overwrite_text",
        "delete_file",
        "search_text",
        "ffmpeg_extract_audio",
    }
)


class SandboxError(RuntimeError):
    """A safe sandbox execution failure."""


class SandboxUnavailable(SandboxError):
    """Docker is unavailable; host execution is never used as a fallback."""


class DockerSandboxExecutor:
    def __init__(
        self,
        workspace_root: str,
        approvals: ApprovalLedger,
        *,
        image: str = "autofreeagent-sandbox:local",
        docker_binary: str = "docker",
        timeout_seconds: int = 120,
    ) -> None:
        self._workspace_root = Path(workspace_root).resolve()
        self._approvals = approvals
        self._image = image
        self._docker_binary = shutil.which(docker_binary) or docker_binary
        self._timeout_seconds = timeout_seconds

    async def execute(
        self,
        task_id: str,
        request: dict[str, Any],
        *,
        approval_id: str | None = None,
        requester: str = "system",
    ) -> dict[str, Any]:
        if not _TASK_ID.fullmatch(task_id):
            raise SandboxError("Task ID contains invalid characters")
        operation = request.get("operation")
        if operation not in _ALLOWED_OPERATIONS:
            raise SandboxError("Only documented workspace operations are allowed")
        if operation == "delete_file":
            self._approvals.require(
                "delete",
                f"{task_id}:{request.get('path', '')}",
                f"Delete a file in task workspace '{task_id}'",
                approval_id,
                requester=requester,
            )
        if operation == "overwrite_text":
            self._approvals.require(
                "overwrite",
                f"{task_id}:{request.get('path', '')}",
                f"Write a new file in task workspace '{task_id}'",
                approval_id,
                requester=requester,
            )

        executable = shutil.which(self._docker_binary)
        if executable is None:
            raise SandboxUnavailable(
                "Docker CLI is unavailable; task refused without host execution"
            )

        workspace = (self._workspace_root / task_id).resolve()
        if not workspace.is_relative_to(self._workspace_root):
            raise SandboxError("Task workspace escaped the configured task root")
        workspace.mkdir(parents=True, exist_ok=True)
        if not workspace.is_dir():
            raise SandboxError("Task workspace is not a directory")
        mount_source = workspace.as_posix()
        if "," in mount_source or "\n" in mount_source:
            raise SandboxError("Task workspace path cannot be represented safely in Docker mount syntax")

        command = [
            executable,
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--pids-limit=64",
            "--memory=512m",
            "--cpus=1",
            "--tmpfs=/tmp:rw,noexec,nosuid,size=64m",
            "--mount",
            f"type=bind,source={mount_source},target=/workspace",
            "--workdir=/workspace",
            f"--user={_container_user()}",
            self._image,
            "python",
            "/app/worker.py",
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError:
            raise SandboxUnavailable(
                "Docker could not be started; task refused without host execution"
            ) from None

        try:
            stdout, _stderr = await asyncio.wait_for(
                process.communicate(
                    json.dumps(request, ensure_ascii=False).encode("utf-8")
                ),
                timeout=self._timeout_seconds,
            )
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise SandboxError("Docker task exceeded its wall-clock time limit") from None
        except asyncio.CancelledError:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            raise
        if process.returncode != 0:
            raise SandboxError("Docker task failed; container diagnostics are withheld")
        if len(stdout) > 128 * 1024:
            raise SandboxError("Docker task returned more than 128 KiB")
        try:
            response = json.loads(stdout)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise SandboxError("Docker worker returned an invalid response") from None
        if not isinstance(response, dict) or not response.get("ok"):
            error = response.get("error", "workspace operation failed") if isinstance(response, dict) else "workspace operation failed"
            raise SandboxError(str(error)[:500])
        result = response.get("result")
        if not isinstance(result, dict):
            raise SandboxError("Docker worker returned an invalid result")
        return result


def _container_user() -> str:
    if os.name == "posix" and hasattr(os, "getuid") and hasattr(os, "getgid"):
        return f"{os.getuid()}:{os.getgid()}"
    return "65532:65532"
