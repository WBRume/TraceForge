"""Filesystem locks and path helpers for Git snapshots and collaboration."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import time
from contextlib import contextmanager

DEFAULT_EXCLUDED_SUFFIXES = (".pyc", ".pyo", ".class")


def is_junction(path: str) -> bool:
    if os.name != "nt" or not os.path.lexists(path):
        return False
    info = os.lstat(path)
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) and not stat.S_ISLNK(
        info.st_mode
    )


@contextmanager
def store_lock(root: str):
    """OS lock shared by processes; released automatically on process exit."""
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, ".store.lock"), "a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 180
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as caught_error:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Task snapshot store is busy") from caught_error
                    time.sleep(0.05)
        else:
            import fcntl

            deadline = time.monotonic() + 180
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as caught_error_:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Task snapshot store is busy") from caught_error_
                    time.sleep(0.05)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".manifest-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            # dumps uses the C encoder; dump streams hundreds of thousands of
            # Python chunks for a large manifest. Keep the same bytes/fsync.
            handle.write(json.dumps(payload, ensure_ascii=True, sort_keys=True))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def safe_path(root: str, relative: str) -> str:
    if (
        not relative
        or "\\" in relative
        or ":" in relative
        or any(p.lower() in {"", ".", "..", ".git"} for p in relative.split("/"))
    ):
        raise ValueError(f"Invalid snapshot path: {relative!r}")
    target = os.path.abspath(os.path.join(root, relative))
    if os.path.commonpath([os.path.abspath(root), target]) != os.path.abspath(root):
        raise ValueError("Snapshot path escapes root")
    # Do not traverse a link/junction in a parent directory.
    parent = os.path.dirname(target)
    while parent != os.path.abspath(root):
        if os.path.islink(parent) or is_junction(parent):
            raise ValueError("Snapshot path traverses a link")
        parent = os.path.dirname(parent)
    return target


def validate_relative_path(relative: str) -> str:
    """Validate a Git tree name without consulting a mutable checkout."""
    if (
        not relative
        or "\\" in relative
        or ":" in relative
        or any(p.lower() in {"", ".", "..", ".git"} for p in relative.split("/"))
    ):
        raise ValueError(f"Invalid snapshot path: {relative!r}")
    return relative


class ReadPhasePaths:
    """Validate shared parents once within a read-only filesystem phase.

    Do not reuse this cache across restore mutations. Every caller creates a
    new instance for each tree enumeration; changed files are checked again
    with safe_path immediately before writes.
    """

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.checked = {self.root}

    def __call__(self, relative: str) -> str:
        validate_relative_path(relative)
        target = os.path.abspath(os.path.join(self.root, relative))
        if os.path.commonpath([self.root, target]) != self.root:
            raise ValueError("Snapshot path escapes root")
        parent = os.path.dirname(target)
        pending = []
        while parent not in self.checked:
            try:
                info = os.lstat(parent)
            except (FileNotFoundError, NotADirectoryError):
                pass  # A saved directory can currently be absent or a file.
            else:
                if stat.S_ISLNK(info.st_mode) or (
                    getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                ):
                    raise ValueError("Snapshot path traverses a link")
            pending.append(parent)
            parent = os.path.dirname(parent)
        self.checked.update(pending)
        return target


def excluded(relative: str, policy: dict) -> bool:
    parts = relative.split("/")
    return any(p in policy["excluded_dirs"] for p in parts) or parts[-1].endswith(tuple(policy["excluded_suffixes"]))
