"""Measure physical allocation and template reuse on a dedicated XFS test path.

Run from backend with python -m benchmarks.workspace_reflink --root /data/test.
The default materializes 52 tasks from a repository with 2560 MiB of files.
"""

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.workspace_host.host import WorkspaceHost
from app.workspace_host.operations import dispatch
from app.workspace_host.repository import git, revision


def seed(host: WorkspaceHost, size_mib: int) -> Path:
    repo = host.layout.root / "imports" / "bench"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "core.compression", "1")
    git(repo, "config", "user.name", "TraceForge Benchmark")
    git(repo, "config", "user.email", "bench@example.test")
    chunk = b"workspace-reflink".ljust(1024 * 1024, b".")
    for offset in range(0, size_mib, 40):
        with (repo / f"data-{offset:04d}.bin").open("wb") as handle:
            handle.write(offset.to_bytes(4, "little"))
            for _ in range(min(size_mib - offset, 40)):
                handle.write(chunk)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Large base")
    for index in range(5):
        git(repo, "checkout", "-B", f"line-{index}", "main")
        (repo / "branch.txt").write_text(f"line-{index}\n", encoding="ascii")
        git(repo, "add", "branch.txt")
        git(repo, "commit", "-m", f"Branch {index}")
    git(repo, "checkout", "main")
    return repo


def measure(path: Path, size_mib: int, tasks: int, workers: int) -> dict:
    host = WorkspaceHost(str(path / "node"), "xfs_reflink", "bench", 3)
    current = seed(host, size_mib)
    workspace = str(host.layout.root / "workspaces" / "bench")

    def create(task_id, branch):
        started = time.monotonic()
        dispatch(
            host,
            "task.register",
            {
                "task_id": task_id,
                "workspace_path": workspace,
                "repositories": [{"relative": "bench", "url": str(current), "ref": branch}],
            },
        )
        registered = time.monotonic()
        dispatch(host, "task.materialize", {"task_id": task_id})
        created = time.monotonic()
        worktree = host.layout.task(task_id) / "bench"
        if git(worktree, "status", "--porcelain"):
            raise RuntimeError(f"Dirty worktree: {task_id}")
        return {
            "register": registered - started,
            "checkout": created - registered,
            "status": time.monotonic() - created,
        }

    create("historical", "main")
    old = host.layout.task("historical") / "bench"
    historical_head = revision(old, "HEAD")
    before = shutil.disk_usage(path)
    df_before = subprocess.check_output(["df", "-h", str(path)], text=True)
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        times = list(
            executor.map(
                lambda offset: create(f"task-{offset}", f"line-{min(offset * 5 // tasks, 4)}"),
                range(tasks),
            )
        )
    elapsed = time.monotonic() - started
    after = shutil.disk_usage(path)
    df_after = subprocess.check_output(["df", "-h", str(path)], text=True)
    templates = list((host.layout.root / "templates").glob("*/*/.ready"))
    if len(templates) != 3 or revision(old, "HEAD") != historical_head:
        raise RuntimeError("Template pool limit or history pinning failed")
    if any(file.parent.name == historical_head for file in templates):
        raise RuntimeError("Historical template was not evicted")
    extents = subprocess.check_output(["xfs_io", "-c", "fiemap -v", str(old / "data-0000.bin")], text=True)
    flags = [int(value, 16) for value in re.findall(r"0x[0-9a-fA-F]+", extents)]
    if not any(value & 0x2000 for value in flags):
        raise RuntimeError("Expected a shared XFS extent")
    return {
        "tasks": tasks,
        "workers": workers,
        "repository_mib": size_mib,
        "templates": len(templates),
        "logical_bytes": tasks * size_mib * 1024**2,
        "additional_filesystem_bytes": after.used - before.used,
        "wall_seconds": round(elapsed, 3),
        "checkout_max_seconds": round(max(t["checkout"] for t in times), 3),
        "git_status_max_seconds": round(max(t["status"] for t in times), 3),
        "df_before": df_before,
        "df_after": df_after,
        "shared_extent_sample": extents,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--size-mib", type=int, default=2560)
    parser.add_argument("--tasks", type=int, default=52)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    if args.size_mib <= 0 or args.tasks < 5 or not 1 <= args.workers <= args.tasks:
        parser.error("provide a positive size, at least five tasks and a valid worker count")
    with tempfile.TemporaryDirectory(
        prefix="traceforge-reflink-bench-", dir=args.root.resolve(strict=True)
    ) as temporary:
        print(json.dumps(measure(Path(temporary), args.size_mib, args.tasks, args.workers), indent=2), flush=True)


if __name__ == "__main__":
    main()
