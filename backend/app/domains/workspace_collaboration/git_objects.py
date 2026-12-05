"""Protocol SHA256 identities backed by the task's immutable Git objects."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from itertools import chain
from pathlib import Path
from typing import BinaryIO

from app.core.subprocess_runner import GIT_REPOSITORY_ENV_VARS, git_stdout, run_git
from app.domains.task.services import task_git_snapshot_store as git_store
from app.domains.task.services import task_snapshot_store as files

from . import identity
from .fingerprints import Fingerprints


def _verified_download(source: BinaryIO, expected: str, size: int, chunk_size: int):
    digest = hashlib.sha256()
    remaining = size
    block = b""
    while remaining:
        block = source.read(min(chunk_size, remaining))
        if not block:
            raise ValueError("Collaboration object is incomplete")
        digest.update(block)
        remaining -= len(block)
        if remaining:
            yield block
    # Keeping the last chunk back makes a checksum failure an incomplete HTTP body.
    if source.read(1) != b"\n" or digest.hexdigest() != expected:
        raise ValueError("Collaboration object checksum failed")
    if block:
        yield block


def require_content(content: str | None) -> str:
    """The store schema guarantees a content digest; a missing value means corruption."""
    if content is None:
        raise ValueError("Collaboration object store is corrupt: content digest is missing")
    return content


def file_identity(source: BinaryIO) -> tuple[str, str, int]:
    """Calculate the raw and LF-normalized digests without retaining the file."""
    from app.workspace_host.binary import chunks

    source.seek(0)
    prefix = source.read(identity.BINARY_PROBE)
    binary = identity.is_binary(prefix)
    raw_digest, text_digest = hashlib.sha256(), hashlib.sha256()
    trailing_cr = False
    size = 0
    for block in chain((prefix,), chunks(source)):
        raw_digest.update(block)
        size += len(block)
        if not binary:
            if trailing_cr:
                block = b"\r" + block
            trailing_cr = block.endswith(b"\r")
            text_digest.update(identity.lf_text(block[:-1] if trailing_cr else block))
    if trailing_cr:
        text_digest.update(b"\n")
    source.seek(0)
    return raw_digest.hexdigest(), (raw_digest if binary else text_digest).hexdigest(), size


class GitObjects:
    def __init__(
        self, metadata_root: Path, *, managed: bool = False, legacy_sources=None, fingerprints=None, artifacts=None
    ):
        self.root = metadata_root
        self.managed = managed
        self.legacy_sources = legacy_sources
        self.fingerprints = Fingerprints(fingerprints) if fingerprints else None
        self.artifacts = artifacts
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "git-objects.sqlite3"
        with self.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS objects (git_dir TEXT, oid TEXT, sha256 TEXT, size INTEGER, "
                "content_sha256 TEXT NOT NULL, PRIMARY KEY (git_dir, oid))"
            )
            db.execute("CREATE INDEX IF NOT EXISTS by_sha256 ON objects(sha256)")
            db.execute("CREATE INDEX IF NOT EXISTS by_oid ON objects(oid)")

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.database, timeout=30)
        try:
            connection.execute("PRAGMA cache_size=-16384")
            with connection:
                yield connection
        finally:
            connection.close()

    def shared_root(self) -> Path:
        binding = self.root / "git-store.json"
        return Path(json.loads(binding.read_text(encoding="utf-8"))["object_store"]) if binding.exists() else self.root

    def bind(self, initial_checkpoint: str, task_root: str) -> None:
        checkpoint = Path(initial_checkpoint).resolve(strict=True)
        payload = json.loads((checkpoint / "worktree.json").read_text(encoding="utf-8"))
        shared = checkpoint.parent
        if (
            payload.get("version") != git_store.VERSION
            or Path(payload["task_root"]).resolve() != Path(task_root).resolve()
        ):
            raise ValueError("Initial snapshot identity differs")
        if Path(payload["object_store"]).resolve() != shared:
            raise ValueError("Initial snapshot store differs")
        for part in payload["partitions"]:
            directory = Path(part["git_dir"]).resolve(strict=True)
            if not directory.is_relative_to(shared) or not (directory / "index").is_file():
                raise ValueError("Initial snapshot index is unavailable")
            owner = json.loads((directory / "owner.json").read_text(encoding="utf-8"))
            if Path(owner["root"]).resolve() != Path(task_root).resolve() or owner["relative"] != part["relative"]:
                raise ValueError("Initial snapshot index ownership differs")
        target = self.root / "git-store.json"
        value = {"object_store": str(shared), "task_root": str(Path(task_root).resolve())}
        if target.exists() and json.loads(target.read_text(encoding="utf-8")) != value:
            raise ValueError("Collaboration Git store ownership changed")
        files.write_json(str(target), value)

    def _lookup(self, column, values):
        query = f"SELECT sha256,git_dir,oid,size,content_sha256 FROM objects WHERE {column} IN ("
        with self.connect() as db:
            for offset in range(0, len(values), 400):
                batch = values[offset : offset + 400]
                yield from db.execute(query + ",".join("?" for _ in batch) + ")", batch)

    def _readable_rows(self, rows):
        result, legacy, durable = {}, [], {}
        committed = {str(self.root / f"committed-{fmt}.git") for fmt in ("sha1", "sha256")}
        for sha, directory, oid, size, content in rows:
            if self.managed:
                if directory not in durable:
                    durable[directory] = Path(directory).is_relative_to(self.root.parent.parent)
                if not durable[directory]:
                    legacy.append((sha, directory, oid, size, content))
                    continue
            if not self.managed or sha not in result or directory in committed:
                result[sha] = (directory, oid, size, require_content(content))
        return result, legacy

    def known(self, hashes: list[str]) -> dict[str, tuple[str, str, int, str]]:
        result, legacy = self._readable_rows(self._lookup("sha256", hashes))
        unresolved = [row for row in legacy if row[0] not in result]
        if unresolved and self.legacy_sources is not None:
            # A generation can be retired between listing old rows and taking a
            # lease. The retirement path publishes durable rows before unlinking it.
            with self.legacy_sources() as sources:
                shadows = (str(path) for path in (self.shared_root() / "shadow").glob("*") if path.is_dir())
                self._seal_rows(unresolved, chain(sources, shadows))
            recovered, _ = self._readable_rows(self._lookup("sha256", list({row[0] for row in unresolved})))
            result.update(recovered)
        return result

    def register(self, entries: list[tuple[str, str, str, str, int]]) -> None:
        with self.connect() as db:
            db.executemany(
                "INSERT OR REPLACE INTO objects(git_dir,oid,sha256,content_sha256,size) VALUES(?,?,?,?,?)", entries
            )

    def export(self, entries: list[dict]) -> tuple[dict[tuple[str, str], tuple[str, str, int]], dict]:
        """Batch-read only previously unseen immutable Git blobs."""
        wanted = {(item["git_dir"], item["oid"]): item for item in entries}
        mapped, mapped_known, pending, reused, registered = {}, {}, {}, [], set()
        for sha, directory, oid, size, content in self._lookup("oid", list({oid for _, oid in wanted})):
            mapped_known[oid] = (sha, size, require_content(content))
            registered.add((directory, oid))
        if self.fingerprints:
            missing_oids = {oid for _, oid in wanted} - mapped_known.keys()
            mapped_known.update(self.fingerprints.lookup(sorted(missing_oids)))
        for (directory, oid), item in wanted.items():
            known = mapped_known.get(oid)
            if known is None:
                pending[directory, oid] = item
                continue
            sha, size, content = known
            if size != item["size"]:
                raise ValueError("Git object mapping size differs")
            mapped[directory, oid] = (sha, content, size)
            if (directory, oid) not in registered:
                reused.append((directory, oid, sha, content, size))
        new_rows = []
        bytes_read = 0
        for directory in {key[0] for key in pending}:
            group = [item for key, item in pending.items() if key[0] == directory]
            for oid, raw in git_store.read_blobs(directory, [(item["oid"], item["size"]) for item in group]):
                if raw.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
                    raise ValueError("Unmaterialized Git LFS object")
                sha = hashlib.sha256(raw).hexdigest()
                content = identity.content_digest(raw)
                mapped[directory, oid] = (sha, content, len(raw))
                new_rows.append((directory, oid, sha, content, len(raw)))
                bytes_read += len(raw)
        if reused or new_rows:
            self.register([*reused, *new_rows])
        if self.fingerprints:
            self.fingerprints.remember(new_rows)
        return mapped, {"hashed_blobs": len(new_rows), "hashed_bytes": bytes_read}

    def export_committed(self, entries: list[dict], *, commit_key: str | None = None) -> dict:
        if self.artifacts and commit_key:
            return self.artifacts.materialize(self, commit_key, entries)
        if not self.managed:
            return self.export(entries)[0]
        stored = self._persist_committed(entries)
        return {(item["git_dir"], item["oid"]): stored[item["oid"]] for item in entries}

    def _persist_committed(self, entries, run=git_store.shadow_git):
        groups = {}
        for item in entries:
            oid = item["oid"]
            if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", oid):
                raise ValueError("Invalid collaboration Git object ID")
            groups.setdefault("sha1" if len(oid) == 40 else "sha256", {})[oid] = item
        result = {}
        for algorithm, wanted in groups.items():
            target = self.root / f"committed-{algorithm}.git"
            directory = str(target)
            with files.store_lock(directory):
                missing = set(wanted) - {
                    oid for _, source, oid, _, _ in self._lookup("oid", list(wanted)) if source == directory
                }
                if missing:
                    if not (target / "objects").is_dir():
                        git_store.git(directory, ["init", "--bare", f"--object-format={algorithm}", "."])
                    sources = {}
                    for oid in sorted(missing):
                        sources.setdefault(wanted[oid]["git_dir"], []).append(oid)
                    for source, oids in sources.items():
                        run(
                            source,
                            [
                                "-c",
                                "core.fsync=all",
                                "--no-replace-objects",
                                "pack-objects",
                                "--non-empty",
                                "--window=0",
                                str(target / "objects" / "pack" / "pack"),
                            ],
                            ("\n".join(oids) + "\n").encode(),
                        )
                    # The tree and ref keep every copied blob reachable in this
                    # task-owned store, independently of Git worktrees and undo.
                    tree = (
                        run(
                            directory,
                            ["-c", "core.fsync=all", "mktree"],
                            "".join(f"100644 blob {oid}\t{oid}\n" for oid in sorted(missing)).encode(),
                        )
                        .decode()
                        .strip()
                    )
                    run(directory, ["-c", "core.fsync=all", "update-ref", "refs/workspace-review/" + tree, tree])
                mapped, _ = self.export([{**item, "git_dir": directory} for item in wanted.values()])
                result.update((oid, value) for (_, oid), value in mapped.items())
        return result

    def seal_generation(self, source: Path, run) -> None:
        """Save old baseline index entries while their common Git store still exists."""
        prefix = source.as_posix()
        with self.connect() as db:
            rows = list(
                db.execute(
                    "SELECT sha256,git_dir,oid,size,content_sha256 FROM objects "
                    "WHERE git_dir=? OR (git_dir>=? AND git_dir<?)",
                    (prefix, prefix + "/", prefix + "0"),
                )
            )
        self._seal_rows(rows, (str(source),), run)

    def _seal_rows(self, rows, sources, run=git_store.shadow_git):
        sizes = {oid: size for _, _, oid, size, _ in rows}
        entries = []
        for directory in sources:
            if not sizes:
                break
            available = (
                run(
                    directory,
                    ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
                    ("\n".join(sizes) + "\n").encode(),
                )
                .decode()
                .splitlines()
            )
            for line in available:
                oid, kind, *size = line.split()
                if kind == "blob" and oid in sizes and int(size[0]) == sizes[oid]:
                    entries.append({"git_dir": directory, "oid": oid, "size": sizes.pop(oid)})
        stored = self._persist_committed(entries, run)
        sealed = []
        for sha, directory, oid, size, content in rows:
            if oid in stored:
                if stored[oid] != (sha, content, size):
                    raise ValueError("Collaboration baseline object identity differs")
                sealed.append((directory, oid))
        with self.connect() as db:
            db.executemany("DELETE FROM objects WHERE git_dir=? AND oid=?", sealed)

    def put(self, raw: bytes, sha256: str) -> None:
        if sha256 in self.known([sha256]):
            return
        self.import_bytes([(sha256, raw)])

    def put_file(self, source: BinaryIO, expected: str) -> int:
        from .content import MAX_OBJECT_BYTES

        digest, content_digest, size = file_identity(source)
        if digest != expected or size > MAX_OBJECT_BYTES:
            raise ValueError("Collaboration object digest or size does not match raw bytes")
        if digest in self.known([digest]):
            return size
        shared = self.shared_root()
        directory = shared / "collaboration-transfer.git"
        with files.store_lock(str(shared)):
            if not (directory / "objects").is_dir():
                directory.mkdir(exist_ok=True)
                git_store.git(str(directory), ["init", "--bare", "."])
        oid = (
            git_store.shadow_git(
                str(directory), ["-c", "core.bigFileThreshold=1m", "hash-object", "-w", "--stdin"], stdin_file=source
            )
            .decode()
            .strip()
        )
        git_store.shadow_git(str(directory), ["update-ref", f"refs/workspace-transfer/{digest}", oid])
        self.register([(str(directory), oid, digest, content_digest, size)])
        return size

    def copy_to(self, sha256: str, output: BinaryIO) -> int:
        item = self.known([sha256]).get(sha256)
        if item is None:
            raise FileNotFoundError(sha256)
        directory, oid, size, _content = item
        result = run_git(
            ["--git-dir=.", "-c", "core.longpaths=true", "cat-file", "blob", oid],
            cwd=directory,
            decode_text=False,
            unset_env=GIT_REPOSITORY_ENV_VARS,
            stdout_file=output,
        )
        actual, _, length = file_identity(output)
        if result.returncode or actual != sha256 or length != size:
            raise ValueError("Collaboration object checksum failed")
        return size

    @contextmanager
    def download(self, sha256: str):
        from app.workspace_host import binary

        from .content import MAX_OBJECT_BYTES

        item = self.known([sha256]).get(sha256)
        if item is None:
            raise FileNotFoundError(sha256)
        directory, oid, size, _content = item
        if not 0 <= size <= MAX_OBJECT_BYTES:
            raise ValueError("Collaboration object exceeds transfer limit")
        with git_stdout(
            ["--git-dir=.", "-c", "core.longpaths=true", "cat-file", "--batch"],
            cwd=directory,
            request=oid.encode() + b"\n",
        ) as source:
            if source.readline(128).split() != [oid.encode(), b"blob", str(size).encode()]:
                raise ValueError("Collaboration object Git metadata differs")
            yield binary.Download(_verified_download(source, sha256, size, binary.CHUNK_BYTES), size)

    def import_bytes(self, values) -> None:
        """Pack incoming bytes in one Git operation with bounded memory."""
        shared = self.shared_root()
        with files.store_lock(str(shared)):
            directory = shared / "collaboration-transfer.git"
            if not directory.exists():
                directory.mkdir()
                git_store.git(str(directory), ["init", "--bare", "."])
            with tempfile.TemporaryDirectory(prefix="incoming-", dir=directory) as temporary:
                stream_path, marks_path = Path(temporary, "stream"), Path(temporary, "marks")
                rows = []
                with stream_path.open("wb") as stream:
                    for number, (sha256, raw) in enumerate(values, 1):
                        if len(raw) > 64 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != sha256:
                            raise ValueError("Object digest or size does not match raw bytes")
                        stream.write(f"blob\nmark :{number}\ndata {len(raw)}\n".encode())
                        stream.write(raw)
                        stream.write(b"\n")
                        rows.append((sha256, identity.content_digest(raw), len(raw)))
                    stream.write(b"done\n")
                if not rows:
                    return
                with stream_path.open("rb") as stream:
                    git_store.shadow_git(
                        str(directory),
                        [
                            "-c",
                            "core.fsync=committed",
                            "fast-import",
                            "--quiet",
                            "--done",
                            "--export-marks=" + os.path.relpath(marks_path, directory),
                        ],
                        stdin_file=stream,
                    )
                marks = dict(line.split() for line in marks_path.read_text().splitlines())
                imported = [
                    (str(directory), marks[":" + str(number)], sha, content, size)
                    for number, (sha, content, size) in enumerate(rows, 1)
                ]
                git_store.shadow_git(
                    str(directory),
                    ["update-ref", "--stdin"],
                    "".join(
                        f"update refs/workspace-transfer/{sha} {oid}\n" for _, oid, sha, _content, _size in imported
                    ).encode(),
                )
                self.register(imported)

    def read(self, sha256: str) -> bytes:
        item = self.known([sha256]).get(sha256)
        if item is None:
            raise FileNotFoundError(sha256)
        directory, oid, size, _content = item
        raw = next(git_store.read_blobs(directory, [(oid, size)]))[1]
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise ValueError("Collaboration object checksum failed")
        return raw

    def read_many(self, known: dict[str, tuple[str, str, int, str]]) -> dict[str, bytes]:
        """One verified read per object directory for a bounded input batch."""
        result = {}
        groups: dict[str, dict[str, tuple[str, int]]] = {}
        for sha, (directory, oid, size, _content) in known.items():
            groups.setdefault(directory, {})[oid] = (sha, size)
        for directory, entries in groups.items():
            for oid, raw in git_store.read_blobs(directory, [(oid, value[1]) for oid, value in entries.items()]):
                sha = entries[oid][0]
                if hashlib.sha256(raw).hexdigest() != sha:
                    raise ValueError("Collaboration object checksum failed")
                result[sha] = raw
        return result

    def verify(self, hashes: list[str]) -> dict[str, tuple[str, str, int, str]]:
        known = self.known(hashes)
        groups = {}
        for sha, (directory, oid, size, _content) in known.items():
            groups.setdefault(directory, {})[oid] = (sha, size)

        for directory, objects in groups.items():
            rows = git_store.shadow_git(
                directory,
                ["cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
                "".join(oid + "\n" for oid in objects).encode(),
            ).splitlines()
            if len(rows) != len(objects):
                raise ValueError("Git object inventory is incomplete")
            for row in rows:
                values = row.decode().split()
                if len(values) != 3 or values[1] != "blob" or values[0] not in objects:
                    raise ValueError("Collaboration Git object is unavailable")
                if int(values[2]) != objects[values[0]][1]:
                    raise ValueError("Collaboration Git object size differs")
        return known
