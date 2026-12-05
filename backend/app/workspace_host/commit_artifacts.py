"""Repository commit packs with independent links in each consuming task."""

import errno
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from time import perf_counter

from loguru import logger

from app.domains.task.services import task_git_snapshot_store as git_store
from app.domains.task.services import task_snapshot_store as files

from .layout import inside, read_json, write_json


class CommitArtifacts:
    def __init__(self, layout):
        self.layout = layout
        self.root = inside(layout.root, layout.root / "artifacts")

    def materialize(self, consumer, key: str, entries: list[dict]):
        from app.domains.workspace_collaboration.git_objects import GitObjects

        started = perf_counter()
        wanted = {item["oid"]: item for item in entries}
        if not wanted:
            return {}
        name = hashlib.sha256(json.dumps([1, key, sorted(wanted)]).encode()).hexdigest()
        parent = self.root / "commits" / name[0]
        parent.mkdir(parents=True, exist_ok=True)
        target = inside(parent, parent / name)
        with self.layout.lock("commit-artifact", name):
            cached = read_json(target / "objects.json")
            hit = cached is not None
            if cached is None:
                with tempfile.TemporaryDirectory(prefix=".build-", dir=parent) as temporary:
                    pending = Path(temporary) / "artifact"
                    shared = GitObjects(pending, managed=True, fingerprints=self.root / "fingerprints.sqlite3")
                    mapped = shared._persist_committed(entries)
                    cached = {"identities": mapped, "stores": self._stores(pending)}
                    write_json(pending / "objects.json", cached)
                    pending.rename(target)
            os.utime(target / "objects.json", None)
            self._link(consumer, target, cached, wanted)
            identities = cached["identities"]
            result = {(item["git_dir"], item["oid"]): tuple(identities[item["oid"]]) for item in entries}
        if not hit:
            self._trim(parent, target)
        logger.info(
            "Committed snapshot artifacts: hit={} blobs={} elapsed_ms={:.1f}",
            hit,
            len(wanted),
            (perf_counter() - started) * 1000,
        )
        return result

    def _projection(self, repositories, trees):
        identity = [
            [repo["repo_url"], repo["rel_path"], repo["base_commit_sha"], tree]
            for repo, tree in zip(repositories, trees, strict=True)
        ]
        name = hashlib.sha256(json.dumps([1, identity]).encode()).hexdigest()
        directory = inside(self.root, self.root / "projections" / name[:2])
        return name, inside(directory, directory / (name + ".inventory"))

    @staticmethod
    def _read_projection(file):
        digest, _, raw = file.read_bytes().partition(b"\n")
        if hashlib.sha256(raw).hexdigest().encode() != digest:
            raise ValueError("Template checkout inventory digest differs")
        return json.loads(raw)

    def canonical_checkout(self, repositories, trees):
        _, file = self._projection(repositories, trees)
        if not file.is_file():
            return None
        return [
            {**repo, "files": entries}
            for repo, (_, entries) in zip(repositories, self._read_projection(file), strict=True)
        ]

    def project_checkout(self, root, store, repositories, payload, project, *, publish):
        """Reuse the public projection of an immutable template cut."""
        parts = {part["relative"]: part for part in payload["partitions"]}
        selected = [parts.get(repo["rel_path"]) for repo in repositories]
        if not selected or any(not part or not part.get("checkout_template") for part in selected):
            return project(root, store, repositories, payload)
        name, file = self._projection(repositories, [part["tree"] for part in selected])
        if not publish and not file.is_file():
            return project(root, store, repositories, payload)
        directory = file.parent
        directory.mkdir(parents=True, exist_ok=True)
        with self.layout.lock("template-projection", name):
            if not file.is_file():

                def remember(oids, inventory):
                    value = [[ids, repo["files"]] for ids, repo in zip(oids, inventory, strict=True)]
                    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
                    with tempfile.TemporaryDirectory(dir=directory, prefix=".projection-") as staging:
                        temporary = Path(staging) / "inventory"
                        with temporary.open("wb") as pending:
                            pending.write(hashlib.sha256(raw).hexdigest().encode() + b"\n" + raw)
                            pending.flush()
                            os.fsync(pending.fileno())
                        temporary.replace(file)

                return project(root, store, repositories, payload, remember=remember)
            cached = self._read_projection(file)
        inventories, rows = [], []
        for repo, part, (oids, entries) in zip(repositories, selected, cached, strict=True):
            git_dir = part["git_dir"]
            inventories.append({**repo, "files": entries})
            rows.extend(
                (git_dir, oid, entry["sha256"], entry["content_sha256"], entry["size"])
                for oid, entry in zip(oids, entries, strict=True)
            )
        store.git_objects.register(rows)
        return inventories, {"hashed_blobs": 0, "hashed_bytes": 0}

    @staticmethod
    def _stores(root: Path) -> dict:
        return {
            directory.name: git_store.shadow_git(
                str(directory), ["for-each-ref", "--format=%(objectname)", "refs/workspace-review/"]
            )
            .decode()
            .splitlines()
            for directory in root.glob("committed-*.git")
        }

    @staticmethod
    def _copy_object(source: Path, target: Path) -> None:
        if target.exists():
            return
        try:
            os.link(source, target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".object-")
            os.close(fd)
            try:
                shutil.copyfile(source, temporary)
                os.replace(temporary, target)
            finally:
                Path(temporary).unlink(missing_ok=True)

    def _link(self, consumer, artifact: Path, cached: dict, wanted: dict) -> None:
        per_format = {"sha1": [], "sha256": []}
        for oid, item in wanted.items():
            sha, content, size = cached["identities"][oid]
            if size != item["size"]:
                raise ValueError("Shared Git object mapping size differs")
            per_format["sha1" if len(oid) == 40 else "sha256"].append((oid, sha, content, size))
        for algorithm, rows in per_format.items():
            if not rows:
                continue
            name = f"committed-{algorithm}.git"
            target, source = consumer.root / name, artifact / name
            with files.store_lock(str(target)):
                if not (target / "objects").is_dir():
                    git_store.git(str(target), ["init", "--bare", f"--object-format={algorithm}", "."])
                for pack in (source / "objects" / "pack").glob("pack-*"):
                    if pack.suffix in {".pack", ".idx"}:
                        self._copy_object(pack, target / "objects" / "pack" / pack.name)
                for tree in cached["stores"][name]:
                    objects = Path("objects", tree[:2], tree[2:])
                    (target / objects.parent).mkdir(exist_ok=True)
                    self._copy_object(source / objects, target / objects)
                    git_store.shadow_git(str(target), ["update-ref", "refs/workspace-review/" + tree, tree])
                consumer.register([(str(target), *row) for row in rows])

    def _trim(self, parent: Path, recent: Path) -> None:
        from app.domains.task.services.git_worktree_service import GitWorktreeError

        existing = [path for path in parent.iterdir() if path != recent and (path / "objects.json").is_file()]
        ages = []
        for path in existing:
            try:
                ages.append(((path / "objects.json").stat().st_mtime_ns, path))
            except FileNotFoundError:
                continue
        for _, path in sorted(ages)[: max(0, len(ages) - 7)]:
            try:
                with self.layout.lock("commit-artifact", path.name, timeout=0):
                    shutil.rmtree(path, ignore_errors=True)
            except GitWorktreeError as exc:
                if exc.status_code != 503:
                    raise
