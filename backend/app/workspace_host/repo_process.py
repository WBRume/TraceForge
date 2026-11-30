"""Run node maintenance Git processes with bounded runtime and low priority."""

import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from threading import Event

from app.config import settings
from app.core.subprocess_runner import GIT_REPOSITORY_ENV_VARS, _git_safe_env
from app.domains.task.services.git_worktree_service import GitWorktreeError

from .cgroup_cpu import counters


class Deferred(Exception):
    """The current maintenance budget cannot accommodate this work."""


class Load:
    def __init__(self, layout):
        self.layout = layout
        device = layout.root.stat().st_dev
        self.device = Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}/stat")
        self.cpu_counters = counters()
        self.previous = self._read()
        self.checked_at = 0.0
        self.overloaded = False

    def _read(self):
        with Path("/proc/stat").open() as source:
            times = [int(value) for value in source.readline().split()[1:9]]
        # CPU iowait is reported separately from idle in /proc/stat.
        disk = self.device.read_text().split() if self.device.is_file() else []
        scoped = {}
        for counter in self.cpu_counters:
            try:
                if sample := counter.read():
                    scoped[counter] = sample
            except (OSError, ValueError, KeyError, ZeroDivisionError):
                continue
        return time.monotonic(), sum(times), sum(times[3:5]), int(disk[9]) if disk else 0, scoped

    def busy(self) -> bool:
        if self.layout.repository_under_pressure():
            return True
        if time.monotonic() - self.checked_at < 1:
            return self.overloaded
        try:
            sample = self._read()
        except (OSError, ValueError):
            return True
        elapsed = sample[0] - self.previous[0]
        if elapsed >= 0.5:
            cpu_ticks = sample[1] - self.previous[1]
            idle_ticks = sample[2] - self.previous[2]
            cpu = 100 * (1 - idle_ticks / cpu_ticks) if cpu_ticks > 0 else 0
            for counter, (seconds, limit) in sample[4].items():
                if counter in self.previous[4]:
                    cpu = max(cpu, 100 * (seconds - self.previous[4][counter][0]) / (elapsed * limit))
            io = (sample[3] - self.previous[3]) / (10 * elapsed)
            self.overloaded = (
                cpu >= settings.WORKSPACE_REPO_GC_MAX_CPU_PERCENT or io >= settings.WORKSPACE_REPO_GC_MAX_IO_PERCENT
            )
            self.previous = sample
            self.checked_at = sample[0]
        return self.overloaded


class GitJob:
    def __init__(self, root: Path, stop: Event, lock_fd: int, load: Load, *, heavy: bool):
        self.stop = stop
        self.lock_fd = lock_fd
        self.load = load
        self.heavy = heavy
        self.root = root
        seconds = settings.WORKSPACE_REPO_GC_HEAVY_SECONDS if heavy else settings.WORKSPACE_REPO_GC_LIGHT_SECONDS
        self.deadline = time.monotonic() + seconds

    def __call__(self, cwd: Path, *args: str, data: bytes = b"", env=None) -> bytes:
        self._check_budget()
        while self.load.busy():
            if not self.heavy:
                raise Deferred("foreground CPU or I/O pressure")
            self.stop.wait(0.2)
            self._check_budget()
        command = ["git", "-c", "pack.threads=1", "-c", "pack.windowMemory=64m", *args]
        if nice := shutil.which("nice"):
            command = [nice, "-n", "15", *command]
        if ionice := shutil.which("ionice"):
            command = [ionice, "-c", "3", *command]
        env = _git_safe_env(env, unset=GIT_REPOSITORY_ENV_VARS)
        with (
            tempfile.TemporaryFile(dir=self.root) as stdin,
            tempfile.TemporaryFile(dir=self.root) as stdout,
            tempfile.TemporaryFile(dir=self.root) as stderr,
        ):
            stdin.write(data)
            stdin.seek(0)
            with subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
                pass_fds=(self.lock_fd,),
            ) as process:
                try:
                    self._wait(process)
                finally:
                    if process.poll() is None:
                        _stop(process)
                if process.returncode:
                    stderr.seek(0)
                    detail = stderr.read(512).decode("utf-8", "replace").strip()
                    detail = re.sub(r"(https?://)[^/\s@]+@", r"\1", detail)
                    raise GitWorktreeError(f"Repository maintenance Git command failed ({args[0]}): {detail}")
                stdout.seek(0)
                return stdout.read()

    def _check_budget(self):
        if self.stop.is_set() or time.monotonic() >= self.deadline:
            raise Deferred("stopped or exceeded its time budget")

    def _wait(self, process: subprocess.Popen) -> None:
        paused = False
        disk_checked_at = 0.0
        while process.poll() is None:
            if self.stop.wait(0.05) or time.monotonic() >= self.deadline:
                raise Deferred("stopped or exceeded its time budget")
            if self.heavy and time.monotonic() - disk_checked_at >= 1:
                disk_checked_at = time.monotonic()
                if shutil.disk_usage(self.root).free < settings.WORKSPACE_REPO_GC_MIN_FREE_MIB * 1024**2:
                    raise Deferred("free space fell below the node reserve")
            busy = self.load.busy()
            if busy and not self.heavy:
                raise Deferred("foreground CPU or I/O pressure")
            if self.heavy and busy != paused:
                _signal(process, signal.SIGSTOP if busy else signal.SIGCONT)
                paused = busy


def _signal(process: subprocess.Popen, signum: int) -> None:
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        pass


def _stop(process: subprocess.Popen) -> None:
    _signal(process, signal.SIGTERM)
    _signal(process, signal.SIGCONT)
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
    _signal(process, signal.SIGKILL)
    process.wait()
