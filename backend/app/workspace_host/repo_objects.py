"""Inspect and transfer objects between independent node-owned Git stores."""

import os
import re
from pathlib import Path

from app.domains.task.services.git_worktree_service import GitWorktreeError

from .repository import git_bytes

OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")


def object_types(repo, oids, run=git_bytes):
    valid = {oid for oid in oids if isinstance(oid, str) and OID.fullmatch(oid)}
    if not valid:
        return {}
    data = ("\n".join(sorted(valid)) + "\n").encode()
    rows = run(repo, "cat-file", "--batch-check=%(objectname) %(objecttype)", data=data).splitlines()
    return {oid: kind for oid, kind in (row.decode().split() for row in rows) if oid in valid and kind != "missing"}


def commits(repo, oids, run=git_bytes):
    return {oid for oid, kind in object_types(repo, oids, run).items() if kind == "commit"}


def append_pack(source: Path, destination: Path, roots: set[str], known: set[str], run, *, prefix="pack"):
    if not roots:
        return
    if any(not isinstance(oid, str) or not OID.fullmatch(oid) for oid in roots):
        raise GitWorktreeError("Repository transfer contains invalid object IDs")
    data = "\n".join([*sorted(roots), *("^" + oid for oid in sorted(known))]) + "\n"
    run(
        source,
        "-c",
        "core.fsync=all",
        "--no-replace-objects",
        "pack-objects",
        "--revs",
        "--non-empty",
        str(destination / "objects" / "pack" / prefix),
        data=data.encode(),
    )
    sync_directory(destination / "objects" / "pack")


def sync_directory(path: Path) -> None:
    handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def copy_missing(source: Path, destination: Path, roots: set[str], run, *, anchors=()):
    """Copy the closure of missing objects without duplicating known history."""
    present = object_types(destination, roots, run)
    missing = roots - present.keys()
    if not missing:
        return
    known = commits(source, {*anchors, *(oid for oid, kind in present.items() if kind == "commit")}, run)
    if set(object_types(source, missing, run)) != missing:
        raise GitWorktreeError("Source generation is missing required task objects")
    append_pack(source, destination, missing, known, run, prefix="cold")
    if set(object_types(destination, missing, run)) != missing:
        raise GitWorktreeError("Destination generation is missing required task objects")
