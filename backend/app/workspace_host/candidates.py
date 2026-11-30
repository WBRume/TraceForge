"""Reflink-backed disposable checkouts for repository updates."""

import shutil
from contextlib import nullcontext
from functools import partial
from pathlib import Path

from app.domains.task.services.repository_updates import git as update_git

from .layout import inside
from .repository import git


def register(host, base: Path, destination: Path, sha: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    git(base, "worktree", "add", "--no-checkout", "--detach", str(destination), sha)


def populate(host, base: Path, destination: Path, sha: str, *, repo_locked: bool = False) -> None:
    with nullcontext() if repo_locked else host.layout.repository_lock(base):
        git(destination, "update-ref", "--no-deref", "HEAD", sha)
    host.storage.populate(base, destination, sha)


def remove(host, base: Path, destination: Path, *, repo_locked: bool = False) -> None:
    if (destination / ".git").is_file():
        if host.pool:
            guard = host.layout.repository_use(base)
        else:
            guard = nullcontext() if repo_locked else host.layout.repository_lock(base)
        with guard:
            host._remove_worktree(base, destination)
    elif destination.is_dir():
        shutil.rmtree(destination)


def prepare(host, base: Path, source: Path, destination: Path, repo: dict) -> dict:
    try:
        remove(host, base, destination)
        with host.layout.repository_use(base):
            return update_git.prepare(
                source,
                destination,
                url=repo["url"],
                branch=repo["branch"],
                baseline=repo["baseline"],
                ref_type=repo.get("ref_type") or "BRANCH",
                register=partial(register, host, base),
                populate=partial(populate, host, base),
                lock_repo=partial(host.layout.repository_lock, base),
            )
    except BaseException:
        remove(host, base, destination)
        raise


def adapt(host, base: Path, destination: Path, repo: dict) -> None:
    try:
        remove(host, base, destination)
        with host.layout.repository_use(base):
            with host.layout.repository_lock(base):
                register(host, base, destination, repo["target"])
                for name, field in [("task", "task_commit"), ("base", "base")]:
                    git(destination, "update-ref", update_git.candidate_ref(repo, name), repo[field])
            populate(host, base, destination, repo["target"])
    except BaseException:
        remove(host, base, destination)
        raise


def discard(host, task_id: str, directory: Path, *, keep_journal: bool = False) -> None:
    if not directory.is_dir():
        return
    state = host.require_state(task_id)
    candidates = [item for item in directory.iterdir() if item.is_dir() and not item.is_symlink()]
    for root in candidates:
        if root.name != "candidate" and not root.name.startswith("a-"):
            continue
        for base, _, entry in host._entries(task_id, state):
            remove(host, base, inside(root, root / entry["relative"], equal=True))
        if root.is_dir():
            shutil.rmtree(root)
    if not keep_journal and directory.is_dir():
        shutil.rmtree(directory)


def discard_task(host, task_id: str) -> None:
    parent = host.layout.root / "snapshots" / "repository-updates"
    root = inside(parent, parent / task_id)
    if root.is_dir():
        for directory in root.iterdir():
            if directory.is_dir() and not directory.is_symlink():
                discard(host, task_id, inside(root, directory))
