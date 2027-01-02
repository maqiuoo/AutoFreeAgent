"""Filesystem preparation for local SQLite state."""

from __future__ import annotations

import os
from pathlib import Path


def prepare_database_file(database_path: str) -> None:
    if database_path == ":memory:":
        return
    path = Path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "posix":
        return
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if path.is_file():
            path.chmod(0o600)
    else:
        os.close(descriptor)
