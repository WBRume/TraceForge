import os
import sys
import time

import pytest

from app.core import git_progress, workspace_output
from app.core.subprocess_runner import ProcessTimeoutError, _run_observed


@pytest.fixture(autouse=True)
def memory_output(monkeypatch):
    monkeypatch.setattr(workspace_output, "_redis", lambda: False)


def test_carriage_return_updates_and_credentials_are_redacted():
    progress = git_progress.GitProgress("frames", lambda: False)
    progress.protect("https://alice:known-secret@example.com/repo?key=private-secret")
    stderr = git_progress.GitStderr(progress)
    stderr.feed(b"Receiving objects:   1% (1/100), 1.00 KiB\rReceiving ob")
    stderr.feed(b"jects:   2% (2/100), 2.00 KiB\r\n")
    stderr.feed(b"remote: https://bob:other-secret@example.com/repo?token=url-secret\n")
    stderr.feed(b"remote: Authorization: Bearer header-secret\nremote: known-secret private-secret\n")
    stderr.finish()
    lines = workspace_output.load("frames")["lines"]
    assert len(lines) == 4
    assert "2%" in lines[0] and "1%" not in lines[0]
    assert not any("secret" in line for line in lines)
    assert "https://example.com/repo" in lines[1]


def _worker(script, *, key, timeout, idle, stop=lambda: False):
    return _run_observed(
        [sys.executable, "-u", "-c", script],
        cwd=None,
        env=os.environ.copy(),
        activity=git_progress.GitProgress(key, stop),
        timeout_seconds=timeout,
        idle_seconds=idle,
        decode_text=True,
        input_data=None,
        stdin_file=None,
        stdout_file=None,
    )


@pytest.mark.parametrize("advances", [True, False])
def test_byte_advances_extend_idle_limit_but_repeated_progress_does_not(advances):
    calculation = "i + 1" if advances else "1"
    script = (
        "import sys,time\nfor i in range(8):\n"
        f" sys.stderr.write(f'Receiving objects: 0% (1/20000), {{{calculation}}}.00 KiB | 2.00 KiB/s\\r')\n"
        " time.sleep(.24)\nprint('done')\n"
    )
    if advances:
        assert _worker(script, key="advances", timeout=6, idle=1).stdout.strip() == "done"
    else:
        with pytest.raises(ProcessTimeoutError) as failure:
            _worker(script, key="stalls", timeout=6, idle=1)
        assert failure.value.idle is True
        assert failure.value.timeout_seconds == 1


def test_total_limit_still_applies_to_continuous_progress():
    script = (
        "import sys,time\nfor i in range(80):\n"
        " sys.stderr.write(f'Checking out files: 0% ({i}/20000)\\r')\n time.sleep(.12)\n"
    )
    with pytest.raises(ProcessTimeoutError) as failure:
        _worker(script, key="total", timeout=1.2, idle=1)
    assert failure.value.idle is False


def test_cancellation_stops_parent_and_git_child(tmp_path):
    pid_file = tmp_path / "child-pid"
    child = "import time;time.sleep(20)"
    script = (
        "import subprocess,sys,time\nfrom pathlib import Path\n"
        f"child = subprocess.Popen([sys.executable,'-c',{child!r}])\n"
        f"Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(20)\n"
    )
    with pytest.raises(git_progress.GitProgressCancelled):
        _worker(
            script,
            key="cancel",
            timeout=10,
            idle=None,
            stop=lambda: pid_file.is_file() and bool(pid_file.stat().st_size),
        )
    pid = int(pid_file.read_text())
    import psutil

    deadline = time.monotonic() + 2
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.NoSuchProcess:
            break
        time.sleep(0.02)
    else:
        assert not psutil.pid_exists(pid)
