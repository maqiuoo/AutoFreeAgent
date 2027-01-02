"""Constrained worker protocol used only inside the Docker sandbox image."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

MAX_TEXT_BYTES = 64 * 1024
MAX_RESULTS = 200
_SAFE_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,127}\Z")


class OperationError(ValueError):
    """The requested bounded workspace operation is invalid."""


def perform_operation(workspace: Path, request: dict[str, Any]) -> dict[str, object]:
    root = workspace.resolve()
    operation = request.get("operation")
    if operation == "list_files":
        entries = []
        for path in sorted(root.rglob("*")):
            if path.is_file() and _inside(root, path):
                entries.append(path.relative_to(root).as_posix())
                if len(entries) >= MAX_RESULTS:
                    break
        return {"files": entries}
    if operation == "read_text":
        path = _safe_path(root, request.get("path"))
        if not path.is_file():
            raise OperationError("Only existing regular files may be read")
        content = path.read_bytes()
        if len(content) > MAX_TEXT_BYTES:
            raise OperationError("Text file exceeds the 64 KiB read limit")
        return {"path": path.relative_to(root).as_posix(), "text": content.decode("utf-8")}
    if operation == "write_text":
        path = _safe_path(root, request.get("path"))
        if path.exists():
            raise OperationError("Target already exists; use the approved overwrite operation")
        text = request.get("text")
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise OperationError("Text content must be a string no larger than 64 KiB")
        if not path.parent.is_dir():
            raise OperationError("Parent directory must already exist in the task workspace")
        with path.open("x", encoding="utf-8", newline="\n") as output:
            output.write(text)
        return {"path": path.relative_to(root).as_posix(), "written": True}
    if operation == "overwrite_text":
        path = _safe_path(root, request.get("path"))
        if not path.is_file():
            raise OperationError("Only existing regular files may be overwritten")
        text = request.get("text")
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            raise OperationError("Text content must be a string no larger than 64 KiB")
        with path.open("w", encoding="utf-8", newline="\n") as output:
            output.write(text)
        return {"path": path.relative_to(root).as_posix(), "overwritten": True}
    if operation == "delete_file":
        path = _safe_path(root, request.get("path"))
        if not path.is_file():
            raise OperationError("Only existing regular files may be deleted")
        path.unlink()
        return {"path": path.relative_to(root).as_posix(), "deleted": True}
    if operation == "search_text":
        needle = request.get("query")
        if not isinstance(needle, str) or not needle or len(needle) > 500:
            raise OperationError("Search query must contain 1 to 500 characters")
        matches = []
        for path in sorted(root.rglob("*")):
            if not path.is_file() or not _inside(root, path):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for line_number, line in enumerate(text.splitlines(), start=1):
                if needle.casefold() in line.casefold():
                    matches.append(
                        {
                            "path": path.relative_to(root).as_posix(),
                            "line": line_number,
                            "text": line[:500],
                        }
                    )
                    if len(matches) >= MAX_RESULTS:
                        return {"matches": matches, "truncated": True}
        return {"matches": matches, "truncated": False}
    if operation == "ffmpeg_extract_audio":
        input_path = _safe_path(root, request.get("input"))
        output_path = _safe_path(root, request.get("output"))
        if not input_path.is_file() or output_path.exists():
            raise OperationError("Input must exist and output must not already exist")
        if input_path.suffix.lower() not in {".mp4", ".mov", ".mkv", ".webm"}:
            raise OperationError("Only common video file extensions are supported")
        if output_path.suffix.lower() != ".mp3":
            raise OperationError("Audio extraction output must use the .mp3 extension")
        try:
            result = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-i",
                    str(input_path),
                    "-vn",
                    "-acodec",
                    "libmp3lame",
                    str(output_path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except FileNotFoundError:
            raise OperationError(
                "ffmpeg is unavailable in the sandbox; rebuild the project image"
            ) from None
        except subprocess.TimeoutExpired:
            raise OperationError("ffmpeg exceeded its 30-second limit") from None
        if result.returncode != 0:
            raise OperationError("ffmpeg could not process the selected workspace file")
        return {"input": input_path.name, "output": output_path.name, "converted": True}
    raise OperationError("Unsupported workspace operation")


def _safe_path(root: Path, raw_path: object) -> Path:
    if not isinstance(raw_path, str) or not raw_path or len(raw_path) > 240:
        raise OperationError("Workspace path is required and must be at most 240 characters")
    candidate = (root / raw_path).resolve()
    if not _inside(root, candidate):
        raise OperationError("Workspace path must remain inside this task")
    return candidate


def _inside(root: Path, candidate: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def main() -> None:
    try:
        raw_request = sys.stdin.buffer.read(MAX_TEXT_BYTES + 1)
        if len(raw_request) > MAX_TEXT_BYTES:
            raise OperationError("Request exceeds the worker input limit")
        request = json.loads(raw_request)
        if not isinstance(request, dict):
            raise OperationError("Worker input must be a JSON object")
        result = perform_operation(Path("/workspace"), request)
        response = {"ok": True, "result": result}
    except (OperationError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        response = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(response, ensure_ascii=False))


if __name__ == "__main__":
    main()
