"""Read cloud results without joining collaboration or touching a local checkout."""

import json
import os
import tempfile
from pathlib import Path

from app.core.subprocess_runner import GIT_REPOSITORY_ENV_VARS, run_git
from app.domains.task.models.session_turn import TaskSessionTurn, TaskSessionTurnStatus
from app.domains.task.services import task_git_snapshot_store as git_store
from app.domains.task.services import task_snapshot_store as snapshot_files

from . import content, identity, manifest_store, service, session, workspace_review
from .models import CollaborationSnapshot, CollaborationState


def _crlf_checkout_paths(root, commit, names):
    """Read pinned checkout attributes without running clean/smudge filters."""
    if not names:
        return set()
    with tempfile.TemporaryDirectory(prefix="tf-review-attributes-") as temporary:
        options = {
            "cwd": str(root),
            "env_extra": {"GIT_INDEX_FILE": str(Path(temporary) / "index"), "GIT_ATTR_NOSYSTEM": "1"},
            "unset_env": GIT_REPOSITORY_ENV_VARS,
            "decode_text": False,
        }
        loaded = run_git(["read-tree", commit], **options)
        if loaded.returncode:
            raise ValueError("Unable to read committed checkout attributes")
        result = run_git(
            ["-c", "core.attributesFile=" + os.devnull, "check-attr", "--cached", "-z", "--stdin", "text", "eol"],
            input_data=b"\0".join(name.encode() for name in names) + b"\0",
            **options,
        )
        if result.returncode:
            raise ValueError("Unable to read committed checkout attributes")
        values = result.stdout.rstrip(b"\0").split(b"\0")
        attrs = {}
        for name, attribute, value in zip(values[0::3], values[1::3], values[2::3], strict=True):
            attrs.setdefault(name.decode(), {})[attribute] = value
        return {
            name for name, value in attrs.items() if value.get(b"eol") == b"crlf" and value.get(b"text") != b"unset"
        }


def _checkout_file(store, name, item, mapped, crlf_paths):
    sha, content = mapped[item["git_dir"], item["oid"]][0], mapped[item["git_dir"], item["oid"]][1]
    size = item["size"]
    if name in crlf_paths and item["mode"] in {"100644", "100755"}:
        raw = store.read(sha)
        # Existing CR bytes and binary blobs are never normalized. Only apply
        # the pinned, explicit LF -> CRLF checkout rule; no arbitrary filters.
        if b"\r" not in raw and b"\0" not in raw[:8000] and b"\n" in raw:
            raw = raw.replace(b"\n", b"\r\n")
            sha, size, content = store.put(raw), len(raw), identity.content_digest(raw)
    return {"path": name, "sha256": sha, "content_sha256": content, "size": size, "mode": item["mode"]}


def committed_baseline(db, task, _user_id):
    """Cache the pinned remote Git tree for cumulative review, without scanning files."""
    service._check_task(task)
    repositories = service.repository_metadata(db, task)
    key = baseline_key(repositories)
    saved = saved_baseline(db, task.id, key)
    if saved:
        return manifest_store.read_manifest(db, saved)
    store = service._ensure_store(db, task)
    return publish_baseline(db, task, key, build_baseline(task, store, repositories))


def baseline_key(repositories):
    return content.digest(["content-identity", repositories])


def saved_baseline(db, task_id, key):
    previous = db.query(CollaborationSnapshot).filter_by(task_id=task_id, source="REVIEW_BASELINE").all()
    return next((row for row in previous if row.manifest_json.get("review_key") == key), None)


def build_baseline(task, store, repositories, *, canonical=False):
    return (
        store.execute("committed", repositories=repositories, **({"canonical": True} if canonical else {}))
        if store.host
        else committed_inventory(task.project_path, repositories, store, canonical=canonical)
    )


def publish_baseline(db, task, key, inventory):
    metadata = CollaborationState(
        workspace_revision=0,
        session_generation=task.session_generation or 0,
        session_revision=task.session_revision or 0,
        repository_set_digest=key,
    )
    manifest = service._snapshot(db, task, metadata, "REVIEW_BASELINE", inventory)
    row = db.get(CollaborationSnapshot, manifest["snapshot_id"])
    row.manifest_json = {**row.manifest_json, "review_key": key}
    return manifest


def committed_inventory(task_root, repositories, store, *, canonical=False):
    exported, public = [], []
    for repo in repositories:
        root = Path(task_root) / repo["rel_path"]
        directory = content.git(root, ["rev-parse", "--absolute-git-dir"]).decode().strip()
        entries = git_store.tree_entries(
            {"git_dir": directory, "tree": repo["base_commit_sha"], "relative": "."},
            str(root),
            paths=snapshot_files.validate_relative_path,
        )
        prefix = repo["rel_path"] + "/"
        nested = [r["rel_path"][len(prefix) :] for r in repositories if r["rel_path"].startswith(prefix)]
        scoped = []
        for name, item in sorted(entries.items()):
            if content._excluded_export(name, entries, nested):
                continue
            content.validate_path(name)
            if item["size"] > content.MAX_OBJECT_BYTES:
                raise ValueError("Review file exceeds 64 MiB")
            scoped.append((name, item))
            public.append(item)
        crlf_paths = (
            set() if canonical else _crlf_checkout_paths(root, repo["base_commit_sha"], [name for name, _ in scoped])
        )
        exported.append((repo, scoped, crlf_paths))
    if content.manifest_exceeds_limit(store, len(public), sum(item["size"] for item in public)):
        raise ValueError("Review snapshot exceeds limits")
    result = []
    for repo, scoped, crlf_paths in exported:
        key = content.digest([repo["repo_url"], repo["base_commit_sha"]]) if repo.get("repo_url") else None
        mapped = store.git_objects.export_committed([item for _, item in scoped], commit_key=key)
        result.append(
            {**repo, "files": [_checkout_file(store, name, item, mapped, crlf_paths) for name, item in scoped]}
        )
    return result


def _ignored_at_checkpoint(names, entries, untracked):
    """Use the recorded ignore files, even if the Agent changed .gitignore.

    Only ignore rules are materialized, never a second checkout or a whole-tree
    content scan. The shadow Git object database is queried without its index.
    """
    if not untracked:
        return set()
    with tempfile.TemporaryDirectory(prefix="tf-review-ignore-") as temporary:
        rules = {name: item for name, item in names.items() if Path(name).name == ".gitignore"}
        for directory in {item["git_dir"] for item in rules.values()}:
            group = {name: item for name, item in rules.items() if item["git_dir"] == directory}
            blobs = dict(
                git_store.read_blobs(directory, list({(item["oid"], item["size"]) for item in group.values()}))
            )
            for name, item in group.items():
                content.validate_path(name)
                target = Path(temporary) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(blobs[item["oid"]])
        directory = next(iter(entries.values()))["git_dir"]
        result = run_git(
            ["--git-dir=" + directory, "--work-tree=" + temporary, "check-ignore", "--no-index", "--stdin", "-z"],
            cwd=temporary,
            input_data="\0".join(untracked).encode() + b"\0",
            decode_text=False,
        )
        if result.returncode not in {0, 1}:
            raise ValueError("Unable to filter checkpoint ignore rules")
        return {name.decode() for name in result.stdout.split(b"\0") if name}


def _checkpoint_inventory(path, task, repositories, store):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if (
        payload.get("version") != git_store.VERSION
        or Path(payload["task_root"]).resolve() != Path(task.project_path).resolve()
    ):
        service._fail("REVIEW_BASELINE_UNAVAILABLE", "This task has no compatible Git baseline for comparison")
    entries = git_store.entries(payload, paths=snapshot_files.validate_relative_path)
    tracked = set(payload.get("tracked", []))
    exported, public = [], []
    for repo in repositories:
        prefix = repo["rel_path"] + "/"
        nested = [r["rel_path"][len(prefix) :] for r in repositories if r["rel_path"].startswith(prefix)]
        names = {name[len(prefix) :]: item for name, item in entries.items() if name.startswith(prefix)}
        repo_tracked = {name[len(prefix) :] for name in tracked if name.startswith(prefix)}
        untracked = sorted(names.keys() - repo_tracked)
        ignored = _ignored_at_checkpoint(names, entries, untracked)
        if untracked:
            result = run_git(
                ["check-ignore", "--no-index", "--stdin", "-z"],
                cwd=str(Path(task.project_path) / repo["rel_path"]),
                input_data="\0".join(untracked).encode() + b"\0",
                decode_text=False,
            )
            if result.returncode not in {0, 1}:
                raise ValueError("Unable to filter private snapshot files")
            ignored |= {name.decode() for name in result.stdout.split(b"\0") if name}
        scoped = []
        for name, item in sorted(names.items()):
            if name in ignored or content._excluded_export(name, repo_tracked, nested):
                continue
            content.validate_path(name)
            if item["size"] > content.MAX_OBJECT_BYTES:
                raise ValueError("Review file exceeds 64 MiB")
            scoped.append((name, item))
            public.append(item)
        exported.append((repo, scoped))
    if content.manifest_exceeds_limit(store, len(public), sum(item["size"] for item in public)):
        raise ValueError("Review snapshot exceeds limits")
    mapped, _ = store.git_objects.export(public)
    return [
        {
            **repo,
            "files": [
                {
                    "path": name,
                    "sha256": mapped[item["git_dir"], item["oid"]][0],
                    "content_sha256": mapped[item["git_dir"], item["oid"]][1],
                    "size": item["size"],
                    "mode": item["mode"],
                }
                for name, item in scoped
            ],
        }
        for repo, scoped in exported
    ]


def _entries(manifest: dict) -> dict[tuple[str, str], dict]:
    return {
        (repo["task_repository_id"], file["path"]): file for repo in manifest["repositories"] for file in repo["files"]
    }


def diff(db, task, user_id, scope: str = "cumulative"):
    """Changed files between a baseline and the cloud cut.

    ``scope="cumulative"`` compares the pinned remote baseline with the cloud cut;
    ``scope="round"`` compares the input this round started from with the cloud cut.
    Either way the payload is proportional to the change set: a two-file review no
    longer downloads two fifteen-thousand-file manifests to discover it.
    """
    if scope not in {"cumulative", "round"}:
        service._fail("REVIEW_SCOPE_INVALID", "Unknown review scope")
    service._check_task(task)
    if not service.has_repository_bindings(db, task):
        files, running = workspace_review.diff(db, task, [], scope)
        return {
            "scope": scope,
            "baseline_snapshot_id": None,
            "cloud_snapshot_id": None,
            "protocol_version": 2,
            "repositories": [],
            "files": files,
            "running": running,
        }
    state = service._state(db, task.id)
    if scope == "cumulative":
        baseline = committed_baseline(db, task, user_id)
        cloud = session.latest_snapshot(db, task, user_id, None)
        running = bool(state and state.enabled and state.sync_phase in service.ACTIVE_PHASES)
    else:
        baseline, cloud, running = _round(db, task, user_id)
    old, new = _entries(baseline), _entries(cloud)
    repositories = [
        {
            "task_repository_id": repo["task_repository_id"],
            "repo_slug": repo["repo_slug"],
            "branch_name": repo["branch_name"],
        }
        for repo in cloud["repositories"]
    ]
    slugs = {repo["task_repository_id"]: repo["repo_slug"] for repo in repositories}
    files = []
    for key in sorted(set(old) | set(new)):
        left, right = old.get(key), new.get(key)
        # Identity ignores the checkout form, so a CRLF checkout is not a change.
        if identity.same_file(left, right):
            continue
        task_repository_id, path = key
        files.append(
            {
                "task_repository_id": task_repository_id,
                "repo_slug": slugs.get(task_repository_id, task_repository_id),
                "path": path,
                "change": "D" if not right else "A" if not left else "M",
                "left": left,
                "right": right,
            }
        )
    root_files, root_running = workspace_review.diff(
        db, task, [repo["rel_path"] for repo in cloud["repositories"]], scope
    )
    files.extend(root_files)
    running = running or root_running
    return {
        "scope": scope,
        "baseline_snapshot_id": baseline["snapshot_id"],
        "cloud_snapshot_id": cloud["snapshot_id"],
        "protocol_version": cloud["protocol_version"],
        "repositories": repositories,
        "files": files,
        "running": running,
    }


def _round(db, task, _user_id):
    """The cut this round started from, the cloud cut and whether a round is running."""
    state = service._state(db, task.id)
    if state and state.enabled:
        cloud = session.latest_snapshot(db, task, _user_id, None)
        baseline = service.get_snapshot(db, task.id, state.input_snapshot_id or state.snapshot_id)
        return baseline, cloud, state.sync_phase in service.ACTIVE_PHASES

    repositories = service.repository_metadata(db, task)
    store = service._ensure_store(db, task)
    turn = (
        db.query(TaskSessionTurn)
        .filter_by(
            task_id=task.id,
            session_generation=task.session_generation,
            status=TaskSessionTurnStatus.ACTIVE,
        )
        .order_by(TaskSessionTurn.turn_index.desc())
        .first()
    )
    if not turn and (task.session_generation or 0) > 1:
        # A baseline update starts a new session generation. Until a turn starts,
        # its merged code is task output, not edits made by an Agent this round.
        try:
            cloud = session.latest_snapshot(db, task, _user_id, None)
        except service.CollaborationError as exc:
            if exc.code != "WRITER_ACTIVE":
                raise
        else:
            return cloud, cloud, False
    path = (
        turn.worktree_snapshot_path
        if turn
        else str(Path(task.task_meta_json["initial_workspace_checkpoint"]) / "worktree.json")
    )
    if not path:
        service._fail("REVIEW_BASELINE_UNAVAILABLE", "This turn has no recorded workspace baseline")
    key = content.digest(["content-identity", path, task.session_generation, task.session_revision])
    previous = db.query(CollaborationSnapshot).filter_by(task_id=task.id, source="REVIEW_INPUT").all()
    saved = next((row for row in previous if row.manifest_json.get("review_key") == key), None)
    if saved:
        baseline = manifest_store.read_manifest(db, saved)
    else:
        metadata = CollaborationState(
            workspace_revision=0,
            session_generation=task.session_generation or 0,
            session_revision=task.session_revision or 0,
            repository_set_digest=content.digest(repositories),
        )
        inventory = (
            store.execute(
                "checkpoint",
                checkpoint=turn.checkpoint_path if turn else task.task_meta_json["initial_workspace_checkpoint"],
                repositories=repositories,
            )
            if store.host
            else _checkpoint_inventory(path, task, repositories, store)
        )
        baseline = service._snapshot(db, task, metadata, "REVIEW_INPUT", inventory)
        row = db.get(CollaborationSnapshot, baseline["snapshot_id"])
        row.manifest_json = {**row.manifest_json, "review_key": key}
    try:
        # Never publish a final result cut while the Agent still owns the workspace.
        service._assert_no_writer(db, task.id, read_only=True)
    except service.CollaborationError as exc:
        if exc.code != "WRITER_ACTIVE":
            raise
        return baseline, baseline, True
    return baseline, session.latest_snapshot(db, task, _user_id, None), False
