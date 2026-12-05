"""Node-owned paths and advisory locks shared by API and workspace-agent workers."""

import errno
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from uuid import uuid4

from app.core import git_progress
from app.domains.task.services.git_worktree_service import GitWorktreeError


def segment(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", value) or value.endswith("."):
        raise GitWorktreeError("工作区资源标识无效。", status_code=400)
    return value


def inside(root: Path, value: str | Path, *, equal: bool = False) -> Path:
    path = Path(value)
    if (
        not path.is_absolute()
        or ".." in path.parts
        or not path.is_relative_to(root)
        or (path == root and not equal)
        or path.resolve() != path
    ):
        raise GitWorktreeError("路径超出工作区资源范围或经过符号链接。", status_code=400)
    return path


def relative(value: str) -> str:
    path = PurePosixPath(value)
    if value == ".":
        return value
    if (
        not value
        or path.is_absolute()
        or any(part in {".", "..", ".git"} for part in value.lower().split("/"))
        or any(char in value for char in "\\\x00:")
    ):
        raise GitWorktreeError("任务相对路径无效。", status_code=400)
    return path.as_posix()


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def write_json(path: Path, value) -> None:
    temporary = path.with_name(f".{path.name}-{uuid4().hex}")
    try:
        with temporary.open("x", encoding="utf-8") as output:
            json.dump(value, output, ensure_ascii=True, separators=(",", ":"))
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


class Layout:
    namespaces = (
        "workspaces",
        "repos",
        "templates",
        "tasks",
        "snapshots",
        "assets",
        "previews",
        "imports",
        "transfers",
        "state",
        "locks",
        "receipts",
        "trash",
    )

    def __init__(self, root: str):
        path = Path(root)
        if not path.is_absolute() or path.parent == path or path.resolve() != path:
            raise ValueError("WORKSPACE_DATA_ROOT must be an absolute, dedicated directory with no symlinks")
        self.root = path
        self._repo_contention_at = float("-inf")
        for name in self.namespaces:
            directory = inside(path, path / name)
            directory.mkdir(parents=True, exist_ok=True, mode=0o750)

    def scoped(self, name: str, value: str | Path) -> Path:
        return inside(self.root / name, value)

    def task(self, task_id: str) -> Path:
        return self.scoped("tasks", self.root / "tasks" / segment(task_id))

    def task_state(self, task_id: str) -> Path:
        return self.scoped("state", self.root / "state" / f"{segment(task_id)}.json")

    @property
    def transfers(self) -> Path:
        return inside(self.root, self.root / "transfers")

    def repository_lock(self, path: Path, *, timeout: float = 300):
        return self.lock("repo", os.path.normcase(str(path)), timeout=timeout)

    def repository_use(self, path: Path, *, shared: bool = True, timeout: float = 300):
        return self.lock("repo-use", os.path.normcase(str(path)), shared=shared, timeout=timeout)

    def operation_lock(self, operation_id: str, *, timeout: float):
        # UUID prefixes bound the number of lock files independently of receipt retention.
        return self.lock("operation", operation_id[:4], timeout=timeout)

    def repository_under_pressure(self) -> bool:
        return time.monotonic() - self._repo_contention_at < 2

    @contextmanager
    def lock(self, *key: str, shared: bool = False, timeout: float = 300):
        digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()
        lock = self.scoped("locks", self.root / "locks" / digest)
        with lock.open("a+b") as handle:
            started = time.monotonic()
            until = started + timeout
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        handle.seek(0)
                        mode = msvcrt.LK_NBRLCK if shared else msvcrt.LK_NBLCK
                        msvcrt.locking(handle.fileno(), mode, 1)
                    else:
                        import fcntl

                        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
                        fcntl.flock(handle.fileno(), mode | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    if (activity := git_progress.current()) is not None and timeout > 0:
                        activity.checkpoint()
                    if time.monotonic() >= until:
                        code = "WORKSPACE_REPO_LOCK_TIMEOUT" if key[0].startswith("repo") else "WORKSPACE_RESOURCE_BUSY"
                        raise GitWorktreeError(
                            "工作区资源正忙，请稍后重试。", status_code=503, code=code, timeout_seconds=timeout
                        ) from exc
                    time.sleep(0.025)
            try:
                if key[0] in {"repo", "repo-use", "repo-route", "repo-fetch"} and time.monotonic() - started > 0.1:
                    self._repo_contention_at = time.monotonic()
                yield handle.fileno()
            finally:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                # On POSIX the last close releases flock, including inherited
                # descriptors held by maintenance subprocesses.
