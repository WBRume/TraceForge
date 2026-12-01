"""Move fully hibernated task bindings off a retired Git generation."""

import hashlib
import logging
import os
from pathlib import Path

from app.domains.task.services.git_worktree_service import GitWorktreeError, task_branch_name
from app.domains.task.services.task_git_snapshot_store import VERSION
from app.domains.task.services.task_session_snapshot_service import _sha256_file

from . import cold
from . import repo_generations as generations
from .client import compensation_name
from .layout import inside, read_json, write_json
from .repo_objects import copy_missing
from .repo_process import Deferred
from .repository import git_bytes

logger = logging.getLogger(__name__)
BATCH_SIZE = 8


def receipts(host, source: Path) -> Path:
    root = host.layout.root / "state" / "repo-migrations"
    return inside(root, root / source.stem)


def transferred_branches(host, source: Path) -> set[str]:
    return {
        f"{saved['branch_oid']} refs/heads/{task_branch_name(path.stem)}"
        for path in receipts(host, source).glob("*.json")
        if (saved := read_json(path, {})).get("branch_oid")
    }


def refs_at(repo, prefixes, run=git_bytes) -> dict[str, str]:
    out = run(repo, "for-each-ref", "--format=%(refname) %(objectname)", *prefixes)
    return dict(line.split(" ", 1) for line in out.decode("utf-8", "surrogateescape").splitlines())


def commit_anchors(refs):
    return {oid for name, oid in refs.items() if name.startswith(("refs/heads/", "refs/remotes/", "refs/tags/"))}


def _ref_transaction(refs, existing, previous):
    commands, claimed = [], {}
    for ref, oid in refs.items():
        old = existing.get(ref)
        owned = old in previous.get(ref, ())
        if old is None:
            commands.append(f"create {ref} {oid}\n")
        elif old != oid:
            if not owned:
                raise Deferred("destination ref differs from the retired generation")
            commands.append(f"update {ref} {oid} {old}\n")
        if old is None or owned:
            # Keep both sides of a prepared ref transaction across a crash.
            claimed[ref] = sorted({oid, *([old] if old else [])})
    return "".join(commands), claimed


def publish_refs(layout, destination, refs, *, receipt=None, branch_oid=None) -> None:
    if not refs:
        return
    with layout.repository_lock(destination, timeout=0):
        existing = refs_at(destination, refs)
        staged = read_json(receipt, {}) if receipt else {}
        previous = staged.get("refs", {}) if staged.get("destination") == str(destination) else {}
        commands, claimed = _ref_transaction(refs, existing, previous)
        if receipt:
            write_json(receipt, {"branch_oid": branch_oid, "destination": str(destination), "refs": claimed})
        if commands:
            git_bytes(
                destination,
                "-c",
                "core.fsync=reference",
                "update-ref",
                "--stdin",
                data=commands.encode("utf-8", "surrogateescape"),
            )


def _checkout_roots(host, task_id):
    root = host.layout.task(task_id)
    updates = host.layout.root / "snapshots" / "repository-updates" / task_id
    return root, updates


def _linked_paths(source, run):
    return tuple(
        Path(os.fsdecode(record[9:]))
        for record in run(source, "worktree", "list", "--porcelain", "-z").split(b"\0")
        if record.startswith(b"worktree ")
    )


def _cold_entry(state, source):
    if not state or not state.get("ready") or not state.get("cold") or state.get("cold_phase") not in (None, "COLD"):
        return None
    return next((entry for entry in state["entries"] if Path(entry["base"]) == source), None)


def _checkpoints(host, task_id):
    root = host.layout.root / "snapshots"
    for task in root.glob(f"*/{task_id}_*"):
        for turn in host.layout.scoped("snapshots", task).glob("turn-*"):
            yield turn
            yield from (child for child in turn.iterdir() if child.is_dir() and compensation_name(child.name))


def _index_objects(host, source, checkpoint, repo, run):
    index = inside(host.layout.scoped("snapshots", checkpoint), repo["index_copy"])
    if _sha256_file(str(index)) != repo.get("index_sha256"):
        raise Deferred("snapshot index checksum differs")
    rows = run(source, "ls-files", "--stage", "--sparse", "-z", env={"GIT_INDEX_FILE": str(index)})
    headers = (row.split(b"\t", 1)[0].split() for row in rows.split(b"\0") if row)
    return {oid.decode() for mode, oid, _ in headers if mode != b"160000"}


def _snapshot_roots(host, task_id, source, worktree, entry, run):
    roots, seen_indexes = set(), set()
    parents = generations.previous_admin_dirs(host.layout, source, entry) | {str(source / "worktrees")}
    for checkpoint in _checkpoints(host, task_id):
        manifest = host.layout.scoped("snapshots", checkpoint / "worktree.json")
        saved = read_json(manifest, {})
        if saved.get("version") != VERSION:
            continue
        for repo in saved.get("repositories", ()):
            if Path(repo["repo_path"]) != worktree:
                continue
            if str(Path(repo["git_dir"]).parent) not in parents:
                raise Deferred("snapshot Git directory is outside this task's generation history")
            if repo.get("head"):
                roots.add(repo["head"])
            if not repo.get("index_copy"):
                continue
            digest = repo["index_sha256"]
            if digest not in seen_indexes:
                roots.update(_index_objects(host, source, checkpoint, repo, run))
                seen_indexes.add(digest)
    return roots


def _task_objects(host, task_id, state, entry, source, root, run):
    branch = "refs/heads/" + task_branch_name(task_id)
    worktree = inside(root, root / entry["relative"], equal=True)
    initialize = "refs/traceforge/initialize/" + hashlib.sha256(os.fsencode(worktree)).hexdigest()
    saved = state["cold"][entry["relative"]]
    checkpoint = saved if isinstance(saved, str) else saved["commit"]
    ref = branch if isinstance(saved, str) else saved.get("ref")
    refs = refs_at(source, [branch, cold.cold_ref(task_id), initialize], run)
    refs = {name: oid for name, oid in refs.items() if name in (branch, cold.cold_ref(task_id), initialize)}
    original_branch = refs.get(branch)
    if ref == branch:
        head = run(source, "rev-parse", checkpoint + "^1").decode().strip()
        if original_branch and original_branch != head:
            raise Deferred("task branch changed after hibernation")
        refs[branch] = head
    refs[cold.cold_ref(task_id)] = checkpoint
    roots = {entry["sha"], *refs.values(), *_snapshot_roots(host, task_id, source, worktree, entry, run)}
    return refs, roots, original_branch


def _version(path: Path):
    stat = path.stat()
    return stat.st_ino, stat.st_mtime_ns


def _move_binding(host, path, source, destination, linked, run):
    task_id, layout = path.stem, host.layout
    root, updates = _checkout_roots(host, task_id)
    if any(path.is_relative_to(root) or path.is_relative_to(updates) for path in linked):
        return
    with layout.lock("task", task_id, timeout=0):
        state = read_json(path)
        entry = _cold_entry(state, source)
        if entry is None or root.exists():
            return
        version = _version(path)
    with host._use_repositories([source, destination]):
        refs, roots, original_branch = _task_objects(host, task_id, state, entry, source, root, run)
        installed = refs_at(destination, ("refs/heads", "refs/remotes", "refs/tags"), run)
        copy_missing(source, destination, roots, run, anchors=commit_anchors(installed))
        # The foreground acquires the task lock first. This recheck is a try
        # lock so a wake-up can always complete while the pack is being copied.
        with layout.lock("task", task_id, timeout=0):
            if not path.exists() or _version(path) != version or root.exists():
                return
            publish_refs(
                layout, destination, refs, receipt=receipts(host, source) / path.name, branch_oid=original_branch
            )
            generations.note_binding(layout, destination)
            entry["previous_bases"] = sorted({*entry.get("previous_bases", ()), str(source)} - {str(destination)})
            entry["base"] = str(destination)
            entry["created"] = False
            write_json(path, state)


def migrate_batch(host, source, destination, job) -> None:
    state = host.layout.root / "state"
    root = receipts(host, source)
    root.mkdir(exist_ok=True, parents=True)
    cursor_path = root / ".cursor"
    cursor = read_json(cursor_path, "")
    candidates = sorted(path for path in state.glob("*.json") if _cold_entry(read_json(path), source))
    ordered = [
        *[path for path in candidates if path.name > cursor],
        *[path for path in candidates if path.name <= cursor],
    ]
    if not ordered:
        return
    linked = _linked_paths(source, job)
    for path in ordered[:BATCH_SIZE]:
        if job.stop.is_set() or job.load.busy():
            break
        try:
            _move_binding(host, path, source, destination, linked, job)
        except (Deferred, GitWorktreeError, OSError, ValueError, KeyError) as error:
            if getattr(error, "status_code", None) != 503:
                logger.info("Cold task migration deferred for %s: %s", path.stem, error)
        write_json(cursor_path, path.name)
