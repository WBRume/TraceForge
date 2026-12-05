"""
统一的同步子进程执行内核（硬超时 + 进程组回收）。

设计目标：任何 subprocess 都不允许无超时地占用 offload 线程。

- 每个子进程以独立进程组启动（Windows CREATE_NEW_PROCESS_GROUP /
  POSIX start_new_session），超时时整组回收：Windows ``taskkill /F /T``、
  POSIX ``os.killpg(SIGKILL)``，避免 credential helper 等孙进程残留；
- 超时后二次 ``communicate(5s)`` 收尸，随后抛 ``ProcessTimeoutError``；
- ``run_git`` 额外注入 GIT_TERMINAL_PROMPT=0 等防挂环境变量
  （参照 skill/github_import_service 的既有实现），杜绝凭据弹窗挂死。

本模块只负责进程执行与回收；各业务方在其上保留各自的异常语义
（check=False 返回 CompletedProcess，由调用方按需 raise）。
"""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
from collections.abc import Iterable, Mapping
from contextlib import ExitStack, contextmanager
from queue import Empty, Full, Queue
from threading import Event, Thread, Timer
from typing import BinaryIO

from app.config import settings
from app.core import git_progress

GIT_REPOSITORY_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
)


class ProcessRunnerError(RuntimeError):
    """子进程执行失败（非零退出）。"""

    def __init__(self, message: str, *, returncode: int, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class ProcessTimeoutError(RuntimeError):
    """子进程超时；进程树已被回收。

    注意：不要把命令列表存到 ``args`` 属性（会覆盖 BaseException.args，
    破坏 str(exc)），此处命名为 ``command``。
    """

    def __init__(self, message: str, *, timeout_seconds: float, command: list[str], idle: bool = False) -> None:
        super().__init__(message)
        self.timeout_seconds = timeout_seconds
        self.command = command
        self.idle = idle


def _process_group_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def terminate_process_tree(process: subprocess.Popen, *, include_exited_group: bool = False) -> None:
    """终止整个进程组（Windows 树杀 / POSIX 进程组 SIGKILL）。"""
    if (os.name == "nt" or not include_exited_group) and process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if process.poll() is None:
            process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.kill()
        except OSError:
            pass


def _git_safe_env(extra: Mapping[str, str] | None = None, *, unset: Iterable[str] = ()) -> dict:
    env = os.environ.copy()
    for key in unset:
        env.pop(key, None)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "Never",
            "GIT_ASKPASS": "echo",
            "SSH_ASKPASS": "echo",
        }
    )
    if extra:
        env.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return env


def _reap_after_kill(process: subprocess.Popen) -> None:
    try:
        process.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
    except Exception:
        pass


def run_process(
    args: list[str],
    *,
    cwd: str | None = None,
    timeout_seconds: float | None = None,
    env: Mapping[str, str] | None = None,
    decode_text: bool = True,
    input_data: str | bytes | None = None,
    stdin_file: BinaryIO | None = None,
    stdout_file: BinaryIO | None = None,
) -> subprocess.CompletedProcess:
    """执行子进程（独立进程组 + 硬超时 + 超时整组回收）。

    timeout_seconds 缺省取 settings.GIT_COMMAND_TIMEOUT_SECONDS；
    传 None 之外的正值覆盖。超时抛 ProcessTimeoutError，进程树已回收。
    """
    timeout = timeout_seconds
    if timeout is None:
        timeout = float(getattr(settings, "GIT_COMMAND_TIMEOUT_SECONDS", 180) or 180)
    timeout = max(1.0, float(timeout))

    popen_kwargs: dict = {
        "cwd": cwd,
        "stdout": stdout_file if stdout_file is not None else subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if input_data is not None:
        popen_kwargs["stdin"] = subprocess.PIPE
    if stdin_file is not None:
        if input_data is not None:
            raise ValueError("Specify stdin_file or input_data, not both")
        popen_kwargs["stdin"] = stdin_file
    if decode_text:
        popen_kwargs.update(text=True, encoding="utf-8", errors="replace")
    if env is not None:
        popen_kwargs["env"] = dict(env)
    popen_kwargs.update(_process_group_kwargs())

    process = subprocess.Popen(list(args), **popen_kwargs)
    try:
        stdout, stderr = process.communicate(input=input_data, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        terminate_process_tree(process)
        _reap_after_kill(process)
        raise ProcessTimeoutError(
            f"Process timed out after {timeout:g}s: {' '.join(str(a) for a in args[:4])}",
            timeout_seconds=timeout,
            command=[str(a) for a in args],
        ) from exc

    return subprocess.CompletedProcess(
        args=list(args),
        returncode=process.returncode,
        stdout=stdout if decode_text else (stdout or b""),
        stderr=stderr if decode_text else (stderr or b""),
    )


def run_git(
    args: list[str],
    *,
    cwd: str | None = None,
    timeout_seconds: float | None = None,
    env_extra: Mapping[str, str] | None = None,
    unset_env: Iterable[str] = (),
    decode_text: bool = True,
    input_data: str | bytes | None = None,
    stdin_file: BinaryIO | None = None,
    stdout_file: BinaryIO | None = None,
) -> subprocess.CompletedProcess:
    """执行 git 命令：防挂 env + 独立进程组 + 硬超时（详见 run_process）。"""
    command = ["git", *args]
    env = _git_safe_env(env_extra, unset=unset_env)
    if (activity := git_progress.current()) is not None:
        operation = args[0]
        tracked = operation in {"clone", "fetch", "checkout", "reset"}
        if operation in {"clone", "fetch", "checkout"} and "--progress" not in args:
            command.insert(2, "--progress")
        for argument in args:
            activity.protect(argument)
        if tracked:
            activity.announce(f"git {operation}")
        # These diagnostics can contain transport headers, payloads, or argv.
        # The provisioning terminal only exposes Git's regular stderr.
        for key in tuple(env):
            if key.startswith(("GIT_TRACE", "GCM_TRACE")) or key == "GIT_CURL_VERBOSE":
                env.pop(key)
        env.update(LC_ALL="C", GIT_PROGRESS_DELAY="0")
        return _run_observed(
            command,
            cwd=cwd,
            env=env,
            activity=activity,
            timeout_seconds=(
                settings.WORKSPACE_GIT_MAX_TIMEOUT_SECONDS
                if tracked
                else timeout_seconds or settings.GIT_COMMAND_TIMEOUT_SECONDS
            ),
            idle_seconds=settings.WORKSPACE_GIT_IDLE_TIMEOUT_SECONDS if tracked else None,
            decode_text=decode_text,
            input_data=input_data,
            stdin_file=stdin_file,
            stdout_file=stdout_file,
        )
    return run_process(
        command,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        env=env,
        decode_text=decode_text,
        input_data=input_data,
        stdin_file=stdin_file,
        stdout_file=stdout_file,
    )


def _read_stderr(pipe: BinaryIO, chunks: Queue[bytes | None], stopped: Event) -> None:
    def send(value: bytes | None) -> None:
        while not stopped.is_set():
            try:
                chunks.put(value, timeout=0.2)
                return
            except Full:
                pass

    try:
        while not stopped.is_set() and (data := os.read(pipe.fileno(), 8192)):
            send(data)
    except OSError:
        pass
    finally:
        send(None)


def _run_observed(
    command, *, cwd, env, activity, timeout_seconds, idle_seconds, decode_text, input_data, stdin_file, stdout_file
) -> subprocess.CompletedProcess:
    activity.checkpoint(force=True)
    with ExitStack() as resources:
        if input_data is not None:
            if stdin_file is not None:
                raise ValueError("Specify stdin_file or input_data, not both")
            stdin_file = resources.enter_context(tempfile.TemporaryFile())
            stdin_file.write(input_data.encode() if isinstance(input_data, str) else input_data)
            stdin_file.seek(0)
        output = stdout_file if stdout_file is not None else resources.enter_context(tempfile.TemporaryFile())
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=stdin_file if stdin_file is not None else subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.PIPE,
            **_process_group_kwargs(),
        )
        capture = git_progress.GitStderr(activity)
        deadline = time.monotonic() + timeout_seconds
        chunks: Queue[bytes | None] = Queue(maxsize=32)
        stopped = Event()
        reader = Thread(target=_read_stderr, args=(process.stderr, chunks, stopped), daemon=True)
        reader.start()
        try:
            eof = False
            while not (eof and process.poll() is not None):
                try:
                    chunk = chunks.get(timeout=0.2)
                except Empty:
                    pass
                else:
                    if chunk is None:
                        eof = True
                    else:
                        capture.feed(chunk)
                activity.checkpoint()
                now = time.monotonic()
                idle = idle_seconds is not None and now - capture.activity_at >= idle_seconds
                if now >= deadline or idle:
                    limit = idle_seconds if idle else timeout_seconds
                    raise ProcessTimeoutError(
                        f"Git command {'idle' if idle else 'total'} timeout after {limit:g}s",
                        timeout_seconds=limit,
                        command=command,
                        idle=idle,
                    )
                activity.flush()
        except BaseException:
            terminate_process_tree(process, include_exited_group=True)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            raise
        finally:
            stopped.set()
            reader.join(timeout=1)
            if not reader.is_alive():
                process.stderr.close()
            stderr = capture.finish()
        stdout = b""
        if stdout_file is None:
            output.seek(0)
            stdout = output.read()
        return subprocess.CompletedProcess(
            command,
            process.returncode,
            stdout.decode("utf-8", "replace") if decode_text else stdout,
            stderr if decode_text else stderr.encode(),
        )


@contextmanager
def git_stdout(args: list[str], *, cwd: str, request: bytes):
    """Own a bounded Git stream even when both sides exceed pipe capacity."""
    with tempfile.TemporaryFile() as commands:
        commands.write(request)
        commands.seek(0)
        with subprocess.Popen(
            ["git", *args],
            cwd=cwd,
            stdin=commands,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_git_safe_env(unset=GIT_REPOSITORY_ENV_VARS),
            **_process_group_kwargs(),
        ) as process:
            timeout = max(1.0, float(settings.GIT_COMMAND_TIMEOUT_SECONDS))
            watchdog = Timer(timeout, terminate_process_tree, args=(process,))
            watchdog.daemon = True
            watchdog.start()
            try:
                yield process.stdout
            finally:
                watchdog.cancel()
                if process.poll() is None:
                    terminate_process_tree(process)
                    if process.poll() is None:
                        process.kill()


def check_completed(
    result: subprocess.CompletedProcess,
    *,
    error: type[Exception],
    message_prefix: str,
    code: str | None = None,
) -> subprocess.CompletedProcess:
    """check=True 语义的统一收口：非零退出时抛调用方领域异常。"""
    if result.returncode == 0:
        return result
    stdout = result.stdout if isinstance(result.stdout, str) else (result.stdout or b"").decode("utf-8", "replace")
    stderr = result.stderr if isinstance(result.stderr, str) else (result.stderr or b"").decode("utf-8", "replace")
    detail = (stderr or stdout or "git command failed").strip()[-500:]
    if code is not None:
        raise error(f"{message_prefix}: {detail}", code=code)
    raise error(f"{message_prefix}: {detail}")
