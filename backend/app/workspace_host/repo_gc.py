"""Durable, node-local maintenance for XFS shared Git repositories."""

import asyncio
import hashlib
import logging
import os
import re
import shutil
import time
from pathlib import Path
from threading import Event
from uuid import uuid4

from app.config import settings
from app.core.filesystem import remove_owned_directory
from app.domains.task.services.git_worktree_service import GitWorktreeError

from . import collaboration, repo_cold
from . import repo_generations as generations
from .layout import inside, read_json, write_json
from .repo_objects import OID, append_pack, commits, copy_missing, sync_directory
from .repo_process import Deferred, GitJob, Load
from .repository import repo_key

logger = logging.getLogger(__name__)
_MIB = 1024**2
_PACK = re.compile(r"(?:pack|loose|cold)-[a-f0-9]{40,64}\.pack")
_PRIVATE = (
    "refs/traceforge/hibernated/",
    "refs/traceforge/initialize/",
    "refs/traceforge/fetch/",
    "refs/traceforge/maintenance/",
    "refs/traceforge/templates/",
)
_PIN = "refs/traceforge/maintenance/"
_TEMPLATE = "refs/traceforge/templates/"
_FRESH_REFERENCES_SECONDS = 7200


def _state(host) -> Path:
    state = inside(host.layout.root / "state", host.layout.root / "state" / "repo-gc")
    state.mkdir(exist_ok=True)
    return state


def request(host, bound_urls, asset_refs, repo_pins, references_at) -> None:
    if bound_urls is None:
        return
    path = _state(host) / "references.json"
    version = references_at if references_at is not None else time.time_ns()
    with host.layout.lock("repo-collect-request"):
        previous = read_json(path, {})
        if version <= previous.get("version", 0):
            return
        urls = sorted(set(bound_urls))
        repo_version = version
        if urls == previous.get("bound_urls") and repo_pins == previous.get("pins"):
            repo_version = generations.repo_epoch(previous)
        write_json(
            path,
            {
                "version": version,
                "repo_version": repo_version,
                "received": time.time(),
                "bound_urls": urls,
                "asset_refs": asset_refs,
                "pins": repo_pins,
            },
        )


def _packs(base):
    for path in (base / "objects" / "pack").iterdir():
        if _PACK.fullmatch(path.name) and not path.is_symlink():
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                continue
            yield path, size


def _loose(base, deadline):
    count = used = 0
    for shard in (base / "objects").iterdir():
        if not re.fullmatch(r"[a-f0-9]{2}", shard.name) or not shard.is_dir() or shard.is_symlink():
            continue
        with os.scandir(shard) as objects:
            for item in objects:
                if OID.fullmatch(shard.name + item.name):
                    try:
                        used += item.stat(follow_symlinks=False).st_size
                        count += 1
                    except FileNotFoundError:
                        pass
                if time.monotonic() >= deadline:
                    return count, used
    return count, used


def _light(base, packs, count, used, schedule, job):
    budget = _MIB * settings.WORKSPACE_REPO_GC_LIGHT_BATCH_MIB
    if schedule.get("redundant"):
        # Git's index opts out of expiration for kept and cruft packs. Every
        # removed pack must already have an indexed copy of every object.
        job(base, "multi-pack-index", "verify")
        job(base, "multi-pack-index", "expire")
        schedule["redundant"] = False
        return
    loose_limit = settings.WORKSPACE_REPO_GC_LIGHT_LOOSE_OBJECTS
    for_loose = count > 0 and (count >= loose_limit or used >= budget)
    batch = []
    total = 0
    for path, size in sorted(packs, key=lambda item: item[1]):
        if size + total > budget:
            break
        if path.with_suffix(".keep").exists() or path.with_suffix(".mtimes").exists():
            continue
        batch.append(path)
        total += size
    if len(batch) >= 2 and (not for_loose or not schedule.get("packed_loose")):
        manifest = "".join(path.name + "\n" for path in batch).encode()
        oid = job(base, "pack-objects", "--stdin-packs", "objects/pack/pack", data=manifest).decode().strip()
        if not OID.fullmatch(oid):
            raise GitWorktreeError("Invalid consolidated pack ID")
        job(base, "multi-pack-index", "write", "--no-incremental", "--no-bitmap", f"--preferred-pack=pack-{oid}.idx")
        schedule["redundant"] = True
        schedule["packed_loose"] = True
    elif for_loose:
        # Git bounds this step by count. Use the sampled mean to size one
        # batch while preserving progress even for a single large object.
        batch_size = max(1, min(loose_limit, budget * count // max(used, 1)))
        job(
            base,
            "-c",
            f"maintenance.loose-objects.batchSize={batch_size}",
            "maintenance",
            "run",
            "--task=loose-objects",
        )
        schedule["packed_loose"] = False


def _refs(host, base, job):
    data = job(base, "for-each-ref", "--format=%(objectname) %(refname)").decode("utf-8", "surrogateescape")
    private_branches = {
        "refs/heads/task/" + path.stem
        for path in (host.layout.root / "state").glob("*.json")
        if any(Path(entry["base"]) == base for entry in read_json(path, {}).get("entries", []))
    }
    return {
        ref: oid
        for oid, ref in (line.split(" ", 1) for line in data.splitlines())
        if not ref.startswith(_PRIVATE) and ref not in private_branches
    }


def _build(source, staged, pins, refs, job):
    if (source / "shallow").exists() or (source / "objects" / "info" / "alternates").exists():
        raise Deferred("source object store has external dependencies")
    algorithm = job(source, "rev-parse", "--show-object-format").decode().strip()
    head = job(source, "symbolic-ref", "HEAD").decode().strip()
    origin = job(source, "config", "--local", "--get", "remote.origin.url").decode().strip()
    staged.mkdir()
    job(
        staged, "init", "--bare", f"--object-format={algorithm}", "--initial-branch=" + head.removeprefix("refs/heads/")
    )
    for key, value in (
        ("remote.origin.url", origin),
        ("remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*"),
        ("maintenance.auto", "false"),
        ("gc.auto", "0"),
        ("core.checkStat", "default"),
        ("core.trustctime", "true"),
    ):
        job(staged, "config", "--local", key, value)
    available = commits(source, pins, job)
    if missing := set(pins) - available:
        logger.info("Skipping %d unavailable fixed commits while building %s", len(missing), source.name)
    refs.update({_PIN + oid: oid for oid in available})
    _transfer_roots(source, staged, refs, set(), job)


def _transfer_roots(source, staged, refs, known, job):
    roots = sorted(set(refs.values()))
    if not roots:
        raise Deferred("missing or invalid repository roots")
    # All roots are resolved on the source. The pack is full and written
    # directly into the new store, so it has no alternates or live pack links.
    append_pack(source, staged, set(roots), known, job)
    updates = "".join(f"create {ref} {oid}\n" for ref, oid in sorted(refs.items()))
    job(staged, "-c", "core.fsync=all", "update-ref", "--stdin", data=updates.encode("utf-8", "surrogateescape"))
    job(staged, "fsck", "--connectivity-only", "--no-reflogs", "--no-dangling")
    for path in (staged, staged.parent):
        sync_directory(path)


def _binding_snapshot(host, key, request_path):
    with host.layout.lock("workspace-bindings", timeout=0.1):
        epoch = generations.workspaces_epoch(host.layout)
    references = read_json(request_path, {})
    if key not in {repo_key(url) for url in references.get("bound_urls", ())} or references.get("pins") is None:
        raise Deferred("repository binding snapshot is unavailable")
    pins = set(references["pins"].get(key, [])) | generations.workspace_pins(host.layout, key)
    return epoch, generations.repo_epoch(references), pins


def _publish(host, key, base, staged, request_path, snapshot):
    try:
        return generations.publish(
            host.layout,
            key,
            base,
            staged,
            workspace_epoch=snapshot[0],
            request_path=request_path,
            request_epoch=snapshot[1],
        )
    except GitWorktreeError as error:
        if error.status_code != 503:
            raise
        return False


def _rotate(host, key, base, request_path, path, schedule, required_bytes, job):
    if generations.route(host.layout, key)["retired"]:
        raise Deferred("a retired generation is still retained")
    available = shutil.disk_usage(base).free
    if available < required_bytes + _MIB * settings.WORKSPACE_REPO_GC_MIN_FREE_MIB:
        raise Deferred("insufficient free space for an independent object store")
    snapshot = _binding_snapshot(host, key, request_path)
    pins = snapshot[2]
    staged = generations.generation(host.layout, key, f"{key}-{uuid4().hex}.git")
    schedule["staging"] = staged.name
    write_json(path, schedule)
    with host.layout.repository_use(base):
        refs = _refs(host, base, job)
        refs.update({_TEMPLATE + oid: oid for oid in commits(base, host.pool.ready_commits(base), job)})
        _build(base, staged, pins, refs, job)
    known = set(refs.values())
    for _ in range(4):
        if _publish(host, key, base, staged, request_path, snapshot):
            schedule["last_heavy"] = time.time()
            logger.info("Published repository generation %s", staged.name)
            return
        if job.stop.wait(0.025):
            raise Deferred("node is stopping")
        snapshot = _binding_snapshot(host, key, request_path)
        with host.layout.repository_use(base):
            additions = commits(base, snapshot[2] - known, job)
        if additions:
            with host.layout.repository_use(base):
                _transfer_roots(base, staged, {_PIN + oid: oid for oid in additions}, known, job)
            known |= additions
    raise Deferred("repository bindings continued to change during publication")


def _clean_staging(host, key, schedule):
    if staged := schedule.get("staging"):
        value = generations.route(host.layout, key)
        if staged == value["current"]:
            schedule["last_heavy"] = value.get("published", time.time())
            schedule.pop("redundant", None)
        elif staged != value["retired"]:
            remove_owned_directory(generations.generation(host.layout, key, staged))
        schedule.pop("staging", None)


def _owned(host, base):
    state = host.layout.root / "state"
    for directory in (state, state / "previews"):
        for path in directory.glob("*.json"):
            if any(Path(entry["base"]) == base for entry in read_json(path, {}).get("entries", [])):
                return True
    worktrees = base / "worktrees"
    return worktrees.is_dir() and next(worktrees.iterdir(), None) is not None


def _ref_parents(name):
    while "/" in name:
        name = name.rpartition("/")[0]
        yield name


def _pending_refs(host, base, source, installed):
    transferred = repo_cold.transferred_branches(host, base)
    occupied_parents = {parent for name in installed for parent in _ref_parents(name)}
    pending = {}
    for name, oid in source.items():
        if (
            name.startswith((*_PRIVATE, "refs/remotes/origin/"))
            or installed.get(name) == oid
            or f"{oid} {name}" in transferred
        ):
            continue
        digest = hashlib.sha256(name.encode("utf-8", "surrogateescape")).hexdigest()
        archive = f"refs/traceforge/retired/{base.stem}/{digest}/{oid}"
        if installed.get(archive) == oid:
            continue
        # Keep both tips when the destination already uses this name or prefix.
        if name in installed or name in occupied_parents or any(parent in installed for parent in _ref_parents(name)):
            name = archive
        pending[name] = oid
    return pending


def _orphaned_refs(host, base, current):
    return bool(_pending_refs(host, base, repo_cold.refs_at(base, ()), repo_cold.refs_at(current, ())))


def _has_pins(source, destination, pins):
    available = commits(source, pins)
    return commits(destination, available) == available


def _retire(host, key, base, request_path=None, references=None, *, unused=False, job=None):
    layout = host.layout
    value = generations.route(layout, key)
    if unused and (value["current"] != base.name or value["retired"]):
        return False
    version = generations.activity(layout, base)
    with layout.repository_use(base):
        if base.is_dir() and _owned(host, base):
            return False
        workspace_epoch = generations.workspaces_epoch(layout)
        pins = generations.workspace_pins(layout, key) | set(((references or {}).get("pins") or {}).get(key, []))
        if unused and pins:
            return False
        if not unused and base.is_dir():
            collaboration.preserve_generation(host, base, job)
            current = generations.current(layout, key)
            with layout.repository_use(current):
                if not _has_pins(base, current, pins) or _orphaned_refs(host, base, current):
                    return False
            host.pool.adopt_legacy(base)
    with (
        layout.lock("repo-route", key, timeout=0),
        layout.repository_use(base, shared=False, timeout=0),
        layout.lock("workspace-bindings", timeout=0),
        layout.lock("repo-collect-request", timeout=0),
    ):
        if (
            value != generations.route(layout, key)
            or version != generations.activity(layout, base)
            or workspace_epoch != generations.workspaces_epoch(layout)
            or (
                references and generations.repo_epoch(references) != generations.repo_epoch(read_json(request_path, {}))
            )
        ):
            return False
        pools = {key, base.stem} if unused else {base.stem} - {key}
        for target in (*(layout.scoped("templates", layout.root / "templates" / name) for name in pools), base):
            if target.is_dir():
                trash = layout.root / "trash" / f"repo-{target.name}-{uuid4().hex}"
                target.rename(trash)
                os.utime(trash, None)
        if not unused:
            generations.forget_retired(layout, key, base)
    if not unused:
        remove_owned_directory(repo_cold.receipts(host, base))
    return True


def rollback_clone(host, base: Path) -> None:
    try:
        with host.layout.lock("repo-maintenance-worker", timeout=0):
            _retire(host, generations.key_for(base.name), base, unused=True)
    except (GitWorktreeError, OSError) as error:
        if getattr(error, "status_code", None) != 503:
            logger.warning("Unbound clone cleanup deferred for %s: %s", base.name, error)


def _choose(state, bound, now):
    candidates = []
    for key in bound:
        path = state / f"{key}.json"
        schedule = read_json(path, {"last_heavy": now})
        if schedule.get("next_at", 0) <= now:
            candidates.append((schedule.get("next_at", 0), key, path, schedule))
    return min(candidates, default=None, key=lambda item: item[:2])


def _maintain(host, state, bound, references, request_path, stop, lock_fd, load):
    now = time.time()
    selection = _choose(state, bound, now)
    if not selection:
        return
    _, key, path, schedule = selection
    previous_reason = schedule.pop("deferred", None)
    try:
        _clean_staging(host, key, schedule)
        base = generations.current(host.layout, key)
        if not base.is_dir():
            return
        with host.layout.repository_use(base):
            packs = list(_packs(base))
            count, used = _loose(base, time.monotonic() + 1)
        new_interval = settings.WORKSPACE_REPO_GC_INTERVAL_HOURS * 3600
        last_heavy = schedule.get("last_heavy", schedule.get("next_at", now) - new_interval)
        schedule.setdefault("last_heavy", last_heavy)
        cruft_bytes = sum(size for pack, size in packs if pack.with_suffix(".mtimes").exists())
        heavy = (
            now >= last_heavy + new_interval
            or used >= _MIB * settings.WORKSPACE_REPO_GC_HEAVY_LOOSE_MIB
            or cruft_bytes >= _MIB * settings.WORKSPACE_REPO_GC_HEAVY_CRUFT_MIB
            # Cold transfers are compacted by the light pass. Counting them as
            # build pressure could immediately rotate the same retained tasks again.
            or sum(not pack.name.startswith("cold-") for pack, _ in packs) >= settings.WORKSPACE_REPO_GC_HEAVY_PACKS
        )
        if heavy and references["pins"] is not None and now >= schedule.get("retry_heavy_at", 0):
            try:
                job = GitJob(host.layout.transfers, stop, lock_fd, load, heavy=True)
                _rotate(
                    host,
                    key,
                    base,
                    request_path,
                    path,
                    schedule,
                    used + sum(size for _, size in packs),
                    job,
                )
                schedule.pop("redundant", None)
                return
            except (Deferred, GitWorktreeError, OSError) as error:
                schedule["deferred"] = str(error)
                schedule["retry_heavy_at"] = now + 300
                if previous_reason != str(error):
                    logger.info("Repository rotation deferred for %s: %s", key, error)
            finally:
                _clean_staging(host, key, schedule)
        with host.layout.repository_use(base):
            _light(base, packs, count, used, schedule, GitJob(host.layout.transfers, stop, lock_fd, load, heavy=False))
    except (Deferred, GitWorktreeError, OSError) as error:
        schedule["deferred"] = str(error)
        if previous_reason != str(error):
            logger.info("Repository maintenance deferred for %s: %s", key, error)
    finally:
        schedule["next_at"] = time.time() + settings.WORKSPACE_REPO_GC_LIGHT_INTERVAL_SECONDS
        schedule.setdefault("last_heavy", now)
        write_json(path, schedule)


def _drain_retired(host, key, old, current, references, request_path, job):
    with host._use_repositories([old, current]):
        pins = set(references["pins"].get(key, [])) | generations.workspace_pins(host.layout, key)
        installed = repo_cold.refs_at(current, (), job)
        refs = _pending_refs(host, old, _refs(host, old, job), installed)
        existing = commits(old, pins, job)
        refs.update({_PIN + oid: oid for oid in existing - commits(current, existing, job)})
        if refs:
            copy_missing(old, current, set(refs.values()), job, anchors=repo_cold.commit_anchors(installed))
            repo_cold.publish_refs(host.layout, current, refs)
    repo_cold.migrate_batch(host, old, current, job)
    _retire(host, key, old, request_path, references, job=job)


def _collect_repositories(host, bound, references, request_path, stop, lock_fd, load):
    root = host.layout.root / "repos"
    for key in sorted({key for base in root.iterdir() if (key := generations.key_for(base.name))}):
        value = generations.route(host.layout, key)
        base = generations.current(host.layout, key)
        try:
            if retired := value["retired"]:
                physical = generations.generation(host.layout, key, retired)
                job = GitJob(host.layout.transfers, stop, lock_fd, load, heavy=True)
                if not _retire(host, key, physical, request_path, references, job=job) and not load.busy():
                    _drain_retired(host, key, physical, base, references, request_path, job)
            elif key not in bound and base.is_dir():
                cutoff = time.time() - settings.WORKSPACE_UNUSED_REPO_TTL_HOURS * 3600
                if base.stat().st_mtime < cutoff:
                    _retire(host, key, base, request_path, references, unused=True)
        except (Deferred, GitWorktreeError, OSError, ValueError) as error:
            if getattr(error, "status_code", None) != 503:
                logger.warning("Repository retirement deferred for %s: %s", key, error)


def run_once(host, stop: Event, load: Load) -> None:
    state = _state(host)
    request_path = state / "references.json"
    try:
        with host.layout.lock("repo-maintenance-worker", timeout=0) as lock_fd:
            references = read_json(request_path, {})
            cleanup_path = state / "cleanup.json"
            cleanup = read_json(cleanup_path, {})
            references_fresh = time.time() - references.get("received", 0) <= _FRESH_REFERENCES_SECONDS
            if time.time() >= cleanup.get("next", 0):
                fresh = references_fresh and references.get("version") != cleanup.get("version")
                host._collect_cleanup(references.get("asset_refs") if fresh else None)
                write_json(
                    cleanup_path,
                    {
                        "next": time.time() + settings.WORKSPACE_MAINTENANCE_INTERVAL_SECONDS,
                        "version": references.get("version"),
                    },
                )
            if stop.is_set() or not references_fresh:
                return
            bound = {repo_key(url) for url in references["bound_urls"]}
            if time.time() >= cleanup.get("next", 0) and references.get("pins") is not None:
                _collect_repositories(host, bound, references, request_path, stop, lock_fd, load)
            if settings.WORKSPACE_REPO_GC_INTERVAL_HOURS and not load.busy():
                _maintain(host, state, bound, references, request_path, stop, lock_fd, load)
    except GitWorktreeError as error:
        if error.status_code != 503:
            raise


async def run_worker(host) -> None:
    if not host.pool:
        return
    stop = Event()
    load = Load(host.layout)
    while True:
        run = asyncio.create_task(asyncio.to_thread(run_once, host, stop, load))
        try:
            await asyncio.shield(run)
            await asyncio.sleep(min(5, settings.WORKSPACE_REPO_GC_LIGHT_INTERVAL_SECONDS))
        except asyncio.CancelledError:
            stop.set()
            await asyncio.gather(run, return_exceptions=True)
            raise
        except Exception:
            logger.exception("Workspace node maintenance failed")
            await asyncio.sleep(5)
