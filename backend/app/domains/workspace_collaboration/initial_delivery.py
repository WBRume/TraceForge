"""Publish the initial cloud cut relative to the canonical Git checkout."""

import hashlib
import json
from base64 import b64encode
from time import perf_counter

from loguru import logger


def response(snapshot_header: dict, delivery: dict) -> dict:
    return {
        "checkout": delivery["checkout"],
        "target": {**snapshot_header, "repositories": delivery["changes"]},
    }


def read(db, task_id: str, snapshot_id: str) -> dict:
    from . import service

    snapshot = service.snapshot_record(db, task_id, snapshot_id)
    delivery = snapshot.manifest_json.get("checkout_delivery")
    if not delivery:
        raise service.CollaborationError("CHECKOUT_DELIVERY_NOT_FOUND", "Initial checkout delivery not found", 404)
    header = {key: value for key, value in snapshot.manifest_json.items() if key != "checkout_delivery"}
    return response(header, delivery)


def files_digest(files: list[dict]) -> str:
    rows = [
        [entry["path"], entry["sha256"], entry["content_sha256"], entry["size"], entry["mode"]]
        for entry in sorted(files, key=lambda entry: entry["path"])
    ]
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def between(base: list[dict], target: list[dict]) -> tuple[list[dict], list[dict]]:
    previous = {repo["task_repository_id"]: repo for repo in base}
    proofs, changes = [], []
    for repo in target:
        identifier = repo["task_repository_id"]
        committed = previous[identifier]["files"]
        proofs.append(
            {
                "task_repository_id": identifier,
                "base_commit_sha": repo["base_commit_sha"],
                "files_digest": files_digest(committed),
            }
        )
        if committed is repo["files"]:
            changes.append({**repo, "files": [], "deleted": []})
        else:
            remaining = {row["path"]: row for row in committed}
            changed = [row for row in repo["files"] if remaining.pop(row["path"], None) != row]
            changes.append({**repo, "files": changed, "deleted": list(remaining)})
    return proofs, changes


def _is_committed_cut(task_root, current, payload, trees) -> bool:
    from . import content

    parts = {part["relative"]: part["tree"] for part in payload["partitions"]}
    for repo, tree in zip(current, trees, strict=True):
        root = task_root / repo["rel_path"]
        revision = repo["base_commit_sha"]
        if tree != parts.get(repo["rel_path"]):
            return False
        # The same immutable tree proves object bytes and modes. Check scope
        # separately because snapshot export also uses the live index/ignore rules.
        prefix = repo["rel_path"] + "/"
        nested = [item["rel_path"][len(prefix) :] for item in current if item["rel_path"].startswith(prefix)]
        entries = dict.fromkeys(
            content.git(root, ["ls-tree", "-r", "-z", "--name-only", revision]).decode().split("\0")[:-1]
        )
        public = {name for name in entries if not content._excluded_export(name, entries, nested)}
        if public != {file["path"] for file in repo["files"]}:
            return False
    return True


def capture(task_root, store, repositories: list[dict], snapshot_id: str) -> dict:
    from . import content, manifest_store

    started = perf_counter()
    current, payload = content.capture_cut(task_root, store, repositories, stable=True)
    captured = perf_counter()
    trees = [
        content.git(task_root / repo["rel_path"], ["rev-parse", repo["base_commit_sha"] + "^{tree}"]).decode().strip()
        for repo in repositories
    ]
    canonical = (
        current
        if _is_committed_cut(task_root, current, payload, trees)
        else store.canonical_checkout(task_root, repositories, trees)
    )
    committed = perf_counter()
    proofs, changes = between(canonical, current)
    digest, packed = manifest_store.pack_repositories(current)
    content.attach_capture(store.root, digest, snapshot_id)
    logger.info(
        "Collaboration checkout delivery: task={} files={} changed={} captured_ms={:.1f} committed_ms={:.1f} delta_ms={:.1f}",
        store.task_id,
        sum(len(repo["files"]) for repo in current),
        sum(len(repo["files"]) + len(repo["deleted"]) for repo in changes),
        (captured - started) * 1000,
        (committed - captured) * 1000,
        (perf_counter() - committed) * 1000,
    )
    return {"digest": digest, "packed": b64encode(packed).decode("ascii"), "checkout": proofs, "changes": changes}
