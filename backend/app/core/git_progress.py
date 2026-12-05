"""Observe provision Git commands without adding writes to the job table."""

import re
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import parse_qsl, unquote, urlsplit

from app.core import workspace_output
from app.core.git_failures import redact

_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_PROGRESS = re.compile(r"^(?:(?:remote: )*)([\w -]+):\s+(.*)$", re.ASCII)
_COUNTER = re.compile(r"\((\d{1,16})/\d+\)")
_START_COUNTER = re.compile(r"^(\d{1,16})\s*(?:%|,|$)")
_TRANSFER = re.compile(r"[, ](\d{1,16}(?:\.\d{1,6})?)\s+([KMGT]i?B|B)(?![/\w])", re.IGNORECASE)
_BYTE_UNITS = {"b": 1, **{f"{unit}ib": 1024**power for power, unit in enumerate("kmgt", 1)}}
_BYTE_UNITS.update({f"{unit}b": 1000**power for power, unit in enumerate("kmgt", 1)})
_GIT_PROGRESS_STAGES = {
    "enumerating objects",
    "counting objects",
    "compressing objects",
    "receiving objects",
    "resolving deltas",
    "unpacking objects",
    "updating files",
    "checking out files",
    "filtering content",
    "writing objects",
}
_MAX_LINE_BYTES = 8192


class GitProgressCancelled(RuntimeError):
    """The owner requested cancellation of a provisioning Git operation."""


class GitProgress:
    def __init__(self, key: str, cancel_check: Callable[[], bool], *, on_repository=None):
        self.key = key
        self.cancel_check = cancel_check
        self.on_repository = on_repository
        self._lines: deque[str] = deque(maxlen=workspace_output.OUTPUT_LINES)
        self._current = ""
        self._repository: tuple[int, int] | None = None
        self._secrets: set[str] = set()
        self._dirty = False
        self._next_publish = 0.0
        self._next_check = 0.0

    def checkpoint(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if force or now >= self._next_check:
            self._next_check = now + 0.5
            if self.cancel_check():
                raise GitProgressCancelled("Workspace preparation cancelled")

    def protect(self, source: str) -> None:
        if "://" not in source:
            return
        try:
            url = urlsplit(source)
            self._secrets.update(
                candidate
                for value in (url.password, url.username, *(value for _, value in parse_qsl(url.query)))
                if value
                for candidate in (value, unquote(value))
                if len(candidate) >= 4
            )
        except ValueError:
            pass

    def clean(self, text: str) -> str:
        value = redact(_CONTROL.sub("", _ANSI.sub("", text))).strip()
        for secret in sorted(self._secrets, key=len, reverse=True):
            value = value.replace(secret, "[redacted]")
        return value[:1000]

    def line(self, text: str, *, replace: bool = False) -> None:
        if replace:
            if self._current == text:
                return
            self._current = text
        else:
            if not text and not self._current:
                return
            self._lines.append(text or self._current)
            self._current = ""
        self._dirty = True

    def announce(self, text: str) -> None:
        if self._current:
            self.line("")
        self.line(self.clean(text))
        self.flush(force=True)

    def repository(self, index: int, total: int, name: str, source: str, ref: str = "") -> None:
        self.checkpoint(force=True)
        self.protect(source)
        position = (index, total)
        if position != self._repository:
            self._repository = position
            self.announce(f"[{index}/{total}] {name}" + (f" ({ref})" if ref else ""))
            if self.on_repository:
                self.on_repository(index, total, self.clean(name), self.clean(ref))

    def flush(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not self._dirty or (not force and now < self._next_publish):
            return
        self._dirty = False
        self._next_publish = now + 1
        lines = list(self._lines)
        if self._current:
            lines.append(self._current)
        workspace_output.store(
            self.key,
            {
                "revision": str(time.time_ns()),
                "lines": lines[-workspace_output.OUTPUT_LINES :],
                "repository": self._repository,
            },
        )


class GitStderr:
    """Frame byte chunks on CR/LF and count only increasing Git work counters."""

    def __init__(self, progress: GitProgress):
        self.progress = progress
        self.activity_at = time.monotonic()
        self._metrics: dict[str, tuple[int, int]] = {}
        self._tail: deque[str] = deque(maxlen=24)
        self._pending = bytearray()
        self._overlong = False

    def feed(self, chunk: bytes) -> None:
        for part in re.split(rb"([\r\n])", chunk):
            if part in (b"\r", b"\n"):
                self._emit(replace=part == b"\r")
            elif len(self._pending) + len(part) <= _MAX_LINE_BYTES and not self._overlong:
                self._pending.extend(part)
            else:
                self._pending.clear()
                self._overlong = True

    def _emit(self, *, replace: bool = False) -> None:
        if self._overlong:
            value = "[Git output line omitted]"
        else:
            value = self.progress.clean(self._pending.decode("utf-8", "replace"))
        self._pending.clear()
        self._overlong = False
        if not value and replace:
            return
        if value:
            self._tail.append(value)
            self._check_activity(value)
        self.progress.line(value, replace=replace)

    def _check_activity(self, line: str) -> None:
        match = _PROGRESS.match(line)
        if not match or (stage := match[1].casefold()) not in _GIT_PROGRESS_STAGES:
            return
        counter = _COUNTER.search(match[2]) or _START_COUNTER.match(match[2])
        size = _TRANSFER.search(match[2])
        count = int(counter[1]) if counter else 0
        transferred = int(float(size[1]) * _BYTE_UNITS[size[2].lower()]) if size else 0
        prior_count, prior_bytes = self._metrics.get(stage, (-1, -1))
        if count > prior_count or transferred > prior_bytes:
            self._metrics[stage] = (max(count, prior_count), max(transferred, prior_bytes))
            self.activity_at = time.monotonic()

    def finish(self) -> str:
        if self._pending or self._overlong:
            self._emit()
        self.progress.line("")
        self.progress.flush(force=True)
        return "\n".join(self._tail)


_active: ContextVar[GitProgress | None] = ContextVar("workspace_git_progress", default=None)


def current() -> GitProgress | None:
    return _active.get()


@contextmanager
def observe(progress: GitProgress):
    token = _active.set(progress)
    try:
        yield
    finally:
        _active.reset(token)
        progress.flush(force=True)
