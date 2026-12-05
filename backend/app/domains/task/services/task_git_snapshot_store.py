"""Persistent raw-byte Git snapshots. Callers hold the task object-store lock.

Source indexes seed the first capture; subsequent captures reuse the private
index. Git failures never trigger a full-copy fallback. No source index, refs,
configuration, or working files are changed by capture.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import BinaryIO

from loguru import logger

from app.core.subprocess_runner import GIT_REPOSITORY_ENV_VARS, run_git
from app.domains.task.services import snapshot_restore_capture, snapshot_restore_files
from app.domains.task.services import task_snapshot_store as files

VERSION = 4
ATTRIBUTES = b"* -text -filter -ident -working-tree-encoding -eol\n"


class UnsupportedSnapshotVersion(ValueError):
    pass


def read_manifest(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict) or payload.get("version") != VERSION:
        raise UnsupportedSnapshotVersion("Unsupported checkpoint version")
    return payload


def read_blobs(directory: str, objects: list[tuple[str, int]], *, max_blob_size: int | None = 64 * 1024 * 1024):
    """Read raw immutable blobs in bounded batches, never one process per file."""
    batch, total = [], 0
    for item in [*objects, ("", 0)]:
        oid, size = item
        if size < 0 or (max_blob_size is not None and size > max_blob_size):
            raise ValueError("Snapshot blob exceeds transfer limits")
        if batch and (not oid or total + size > 32 * 1024 * 1024 or len(batch) >= 1000):
            raw = shadow_git(directory, ["cat-file", "--batch"], "".join(value[0] + "\n" for value in batch).encode())
            offset = 0
            for expected, expected_size in batch:
                end = raw.index(b"\n", offset)
                header = raw[offset:end].split()
                if header != [expected.encode(), b"blob", str(expected_size).encode()]:
                    raise ValueError("Snapshot blob identity differs")
                offset = end + 1
                value = raw[offset : offset + expected_size]
                if len(value) != expected_size or raw[offset + expected_size : offset + expected_size + 1] != b"\n":
                    raise ValueError("Snapshot blob is incomplete")
                algorithm = hashlib.sha1 if len(expected) == 40 else hashlib.sha256
                if algorithm(b"blob " + str(expected_size).encode() + b"\0" + value).hexdigest() != expected:
                    raise ValueError("Snapshot blob checksum differs")
                yield expected, value
                offset += expected_size + 1
            if offset != len(raw):
                raise ValueError("Unexpected snapshot blob output")
            batch, total = [], 0
        if oid:
            batch.append(item)
            total += size


def git(
    root: str,
    args: list[str],
    data: bytes | None = None,
    *,
    stdin_file: BinaryIO | None = None,
    stdout_file: BinaryIO | None = None,
) -> bytes:
    result = run_git(
        args,
        cwd=root,
        decode_text=False,
        input_data=data,
        stdin_file=stdin_file,
        stdout_file=stdout_file,
        unset_env=GIT_REPOSITORY_ENV_VARS,
    )
    if result.returncode:
        raise ValueError(f"Snapshot Git {args[0]} failed: {result.stderr.decode('utf-8', 'replace')[-500:]}")
    return result.stdout


def shadow_git(
    directory: str,
    args: list[str],
    data: bytes | None = None,
    *,
    stdin_file: BinaryIO | None = None,
    stdout_file: BinaryIO | None = None,
) -> bytes:
    """Keep GIT_DIR short; Git checks its UTF-8 length even with longpaths enabled."""
    return git(
        directory,
        ["--git-dir=.", "-c", "core.longpaths=true", *args],
        data,
        stdin_file=stdin_file,
        stdout_file=stdout_file,
    )


def nul(paths) -> bytes:
    return b"".join(os.fsencode(p) + b"\0" for p in paths)


def scan(
    root: str, policy: dict, *, sealed: frozenset[str] = frozenset()
) -> tuple[list[str], list[str], dict[str, os.stat_result]]:
    """One scandir pass; DirEntry supplies cached Windows stat information.

    Parents are inspected before recursion, so enumerated children need no
    repeated ancestry walks. Explicit tracked paths outside this walk still
    pass safe_path before access.
    """
    repos: list[str] = []
    directories: list[str] = []
    leaves: dict[str, os.stat_result] = {}

    def visit(directory: str, prefix: str = "") -> None:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.lower() == ".git":
                    repos.append(directory)
                    continue
                relative = prefix + entry.name
                if files.excluded(relative, policy):
                    continue
                if ":" in entry.name or "\\" in entry.name:
                    raise ValueError(f"Unsupported snapshot path: {relative}")
                info = entry.stat(follow_symlinks=False)
                if (
                    getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                ) and not stat.S_ISLNK(info.st_mode):
                    raise ValueError(f"Protected junction is unsupported: {relative}")
                if stat.S_ISDIR(info.st_mode):
                    directories.append(relative)
                    if relative not in sealed:
                        visit(entry.path, relative + "/")
                elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                    leaves[relative] = info
                else:
                    raise ValueError(f"Unsupported snapshot file: {relative}")

    visit(root)
    return repos, directories, leaves


class Shadow:
    def __init__(self, root: str, object_store: str, relative: str, source: str | None, *, object_format: str = "sha1"):
        self.root = root
        self.relative = relative
        self.cwd = os.path.join(root, relative) if relative != "." else root
        key = hashlib.sha256(relative.encode()).hexdigest()[:24]
        self.directory = os.path.join(object_store, "shadow", key)
        self.source = source
        self.object_format = object_format
        self.source_objects: str | None = None
        self.cold = not os.path.exists(self.directory)

    def run(self, args: list[str], data: bytes | None = None) -> bytes:
        # Every setting that matters is pinned per invocation: the repository
        # config file is never written by us, so a cold shadow costs one process.
        return shadow_git(
            self.directory,
            [
                "--work-tree=" + self.cwd,
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.safecrlf=false",
                "-c",
                "core.attributesFile=",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=",
                "-c",
                "gc.auto=0",
                *args,
            ],
            data,
        )

    def initialize(self) -> None:
        if not self.cold:
            # Missing/corrupt state is an error, not an invitation to initialize.
            with open(os.path.join(self.directory, "owner.json"), encoding="utf-8") as handle:
                owner = json.load(handle)
            if owner != {"root": self.root, "relative": self.relative}:
                raise ValueError("Snapshot index ownership differs")
            if not os.path.isfile(os.path.join(self.directory, "index")):
                raise ValueError("Snapshot index is missing")
            if os.path.exists(os.path.join(self.directory, "objects", "info", "alternates")):
                raise ValueError("Snapshot initialization did not finish")
            return
        fmt, objects, index = self.object_format, None, None
        if self.source:
            fmt, objects, index = (
                git(
                    self.source,
                    [
                        "rev-parse",
                        "--show-object-format",
                        "--path-format=absolute",
                        "--git-path",
                        "objects",
                        "--git-path",
                        "index",
                    ],
                )
                .decode()
                .splitlines()
            )
            self.source_objects = objects
        os.makedirs(self.directory, exist_ok=True)
        self.run(["init", "--object-format=" + fmt, "."])
        Path(self.directory, "info", "attributes").write_bytes(ATTRIBUTES)
        if self.source:
            Path(self.directory, "objects", "info", "alternates").write_bytes(
                (objects.replace("\\", "/") + "\n").encode("utf-8")
            )
            if os.path.isfile(index):
                shutil.copyfile(index, os.path.join(self.directory, "index"))
                # Expand split indexes before detaching the source dependency.
                shared_indexes = list(Path(index).parent.glob("sharedindex.*"))
                for shared in shared_indexes:
                    shutil.copyfile(shared, Path(self.directory, shared.name))
                if shared_indexes:
                    self.run(["update-index", "--no-split-index"])
        if not os.path.isfile(os.path.join(self.directory, "index")):
            self.run(["read-tree", "--empty"])
        files.write_json(os.path.join(self.directory, "owner.json"), {"root": self.root, "relative": self.relative})

    def _exclude_transformed_entries(self, protected, names, remove, config=None):
        # Reuse only entries whose source representation is raw bytes.
        attrs = git(
            self.source,
            ["check-attr", "-z", "--stdin", "text", "filter", "ident", "working-tree-encoding", "eol"],
            nul(protected),
        ).split(b"\0")
        conversion = set()
        for i in range(0, len(attrs) - 2, 3):
            if attrs[i + 2] not in (b"unspecified", b"unset"):
                if attrs[i + 1] in (b"text", b"eol"):
                    conversion.add(os.fsdecode(attrs[i]))
                else:
                    remove.add(os.fsdecode(attrs[i]))
        if config is None:
            config = git(self.source, ["config", "--list", "--null"])
        if any(
            row.lower().startswith(b"core.autocrlf\n") and row.split(b"\n", 1)[1].lower() not in (b"false", b"0")
            for row in config.split(b"\0")
        ):
            conversion.update(names)
        if conversion:
            # Native Git inspects EOLs without creating new objects. LF or
            # binary bytes identical to the index need no conversion copy.
            equal_eol = set()
            for row in git(self.source, ["ls-files", "--eol", "-z"]).split(b"\0"):
                if not row:
                    continue
                fields, name = row.split(b"\t", 1)
                indexed_eol, work_eol = fields.split()[:2]
                if indexed_eol[2:] == work_eol[2:] and work_eol[2:] in (b"lf", b"none", b"-text"):
                    equal_eol.add(os.fsdecode(name))
            remove.update(conversion - equal_eol)

    def _windows_modes(self, entries, source_index=None) -> list[str]:
        link_placeholders = []
        if os.name == "nt" and self.source:
            source_modes = {}
            if source_index is None:
                source_index = git(self.source, ["ls-files", "--stage", "-z"])
            for row in source_index.split(b"\0"):
                if row:
                    header, name = row.split(b"\t", 1)
                    source_modes[name] = header.split()[0]
            updates = []
            for header, name in entries:
                mode, oid, stage = header.split()
                expected = source_modes.get(name, mode)
                if expected in {b"100644", b"100755", b"120000"} and mode != expected and stage == b"0":
                    updates.append(expected + b" " + oid + b"\t" + name + b"\0")
            if updates:
                self.run(["update-index", "-z", "--index-info"], b"".join(updates))
            link_placeholders = [
                os.fsdecode(name)
                for name, mode in source_modes.items()
                if mode == b"120000"
                and os.path.isfile(os.path.join(self.cwd, os.fsdecode(name)))
                and not os.path.islink(os.path.join(self.cwd, os.fsdecode(name)))
            ]
        return link_placeholders

    def capture(self, protected: list[str], ref: str, *, force_raw: bool = False) -> dict:
        self.initialize()
        config = None
        if os.name == "nt" and self.source:
            config = git(self.source, ["config", "--list", "--null"])
            self.run(["config", "core.symlinks", "false" if b"core.symlinks\nfalse\0" in config else "true"])
        indexed = self.run(["ls-files", "--stage", "-z"])
        entries = [row.split(b"\t", 1) for row in indexed.split(b"\0") if row]
        # A cold index is an independent byte-for-byte copy of the source index.
        link_placeholders = self._windows_modes(entries, indexed if self.cold else None)
        if any(row[0].split()[2] != b"0" for row in entries):
            raise ValueError("Snapshot source index has unresolved conflicts")
        names = {os.fsdecode(row[1]) for row in entries}
        if names and self.cold:
            self.run(["update-index", "--no-assume-unchanged", "-z", "--stdin"], nul(sorted(names)))
            self.run(["update-index", "--no-skip-worktree", "-z", "--stdin"], nul(sorted(names)))
        remove = names - set(protected)
        if self.cold and self.source and protected:
            self._exclude_transformed_entries(protected, names, remove, config)

        if remove:
            self.run(["update-index", "--force-remove", "-z", "--stdin"], nul(sorted(remove)))
        dirty = {os.fsdecode(p) for p in self.run(["diff-files", "--name-only", "-z"]).split(b"\0") if p}
        changed = sorted(set(protected) & (dirty | (set(protected) - (names - remove))))
        if changed:
            self.import_blobs(changed)
        if force_raw and protected:
            # Windows Git stat caches can miss equal-sized edits whose mtime
            # was restored. Renormalize forces Git itself to read raw bytes;
            # our highest-precedence info/attributes disables all conversions.
            self.run(["add", "--renormalize", "-f", "--pathspec-from-file=-", "--pathspec-file-nul"], nul(protected))
        # Populate stat entries without creating one loose object per file.
        self.run(["update-index", "--refresh"])
        tree = self.run(["write-tree"]).decode().strip()
        if not protected:
            # Git can return its implicit empty-tree hash without storing it.
            tree = self.run(["hash-object", "-t", "tree", "-w", "--stdin"], b"").decode().strip()
        self.run(["update-ref", ref, tree])
        if self.cold and self.source:
            self.solidify(tree)
            os.remove(os.path.join(self.directory, "objects", "info", "alternates"))
            self.run(["fsck", "--connectivity-only", "--no-dangling", tree])
        return {
            "relative": self.relative,
            "git_dir": self.directory,
            "tree": tree,
            "ref": ref,
            "link_placeholders": link_placeholders,
        }

    def solidify(self, tree: str) -> None:
        """Share immutable Git objects on one volume; never link live files.

        Hardlinks own an independent directory entry, so deleting/pruning the
        source cannot invalidate a snapshot. Cross-volume stores deliberately
        use Git repack instead. Other link errors remain fatal.
        """
        source = self.source_objects
        if source is None:
            source = git(self.source, ["rev-parse", "--path-format=absolute", "--git-path", "objects"]).decode().strip()
        roots = [source]
        for line in git(self.source, ["count-objects", "-v"]).decode().splitlines():
            if line.startswith("alternate: "):
                roots.append(line[len("alternate: ") :])
        target = Path(self.directory, "objects")
        if any(os.stat(root).st_dev != target.stat().st_dev for root in roots):
            self.run(["repack", "-a", "-d", "--window=0"])
            return
        # A seeded cache-tree may reuse source tree objects as well as blobs.
        needed = set(self.run(["rev-list", "--objects", "--no-object-names", tree]).decode().splitlines())
        try:
            self._link_objects(roots, target, needed)
        except OSError as exc:
            # Separate Docker bind mounts can share st_dev yet reject links.
            if exc.errno != errno.EXDEV:
                raise
            self.run(["repack", "-a", "-d", "--window=0"])

    @staticmethod
    def _link_objects(roots: list[str], target: Path, needed: set[str]) -> None:
        for root in roots:
            # Packed objects are immutable; only pack and index are necessary.
            for packed in Path(root, "pack").glob("pack-*"):
                if packed.suffix not in (".pack", ".idx"):
                    continue
                destination = target / "pack" / packed.name
                if not destination.exists():
                    os.link(packed, destination)
            for prefix in {oid[:2] for oid in needed}:
                shard = Path(root, prefix)
                if not shard.is_dir():
                    continue
                with os.scandir(shard) as objects:
                    for loose in objects:
                        if prefix + loose.name not in needed:
                            continue
                        destination = target / prefix / loose.name
                        if not destination.exists():
                            destination.parent.mkdir(exist_ok=True)
                            os.link(loose.path, destination)

    def import_blobs(self, changed: list[str], *, source_modes: dict[str, str] | None = None) -> None:
        """Feed raw contents to Git's pack writer, using bounded memory.

        fast-import writes a pack for the whole batch. Exported marks supply
        object IDs to update-index; user attributes/filters never run.
        """
        supplied_modes = source_modes is not None
        source_modes = source_modes if supplied_modes else {}
        if not supplied_modes and os.name == "nt" and self.source:
            scope = ["--", *changed] if len(changed) < 500 else []
            for row in git(self.source, ["--literal-pathspecs", "ls-files", "--stage", "-z", *scope]).split(b"\0"):
                if row:
                    header, name = row.split(b"\t", 1)
                    source_modes[os.fsdecode(name)] = header.split()[0].decode()
        with tempfile.TemporaryDirectory(prefix=".import-", dir=self.directory) as temporary:
            stream_path = os.path.join(temporary, "blobs")
            marks_path = os.path.join(temporary, "marks")
            modes = []
            total_bytes = 0
            with open(stream_path, "wb") as stream:
                for number, relative in enumerate(changed, 1):
                    full = files.safe_path(self.cwd, relative)
                    before = os.lstat(full)
                    if stat.S_ISLNK(before.st_mode):
                        data = os.fsencode(os.readlink(full))
                        size, mode = len(data), "120000"
                    elif stat.S_ISREG(before.st_mode):
                        data = None
                        size = before.st_size
                        mode = (
                            source_modes.get(relative, "100644")
                            if os.name == "nt"
                            else "100755"
                            if before.st_mode & 0o111
                            else "100644"
                        )
                    else:
                        raise ValueError(f"Unsupported snapshot file: {relative}")
                    modes.append(mode)
                    total_bytes += size
                    stream.write(f"blob\nmark :{number}\ndata {size}\n".encode())
                    if data is None:
                        with open(full, "rb") as source:
                            shutil.copyfileobj(source, stream, 1024 * 1024)
                    else:
                        stream.write(data)
                    after = os.lstat(full)
                    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_ino) != (
                        after.st_size,
                        after.st_mtime_ns,
                        after.st_ctime_ns,
                        after.st_ino,
                    ):
                        raise ValueError(f"File changed during snapshot: {relative}")
                    stream.write(b"\n")
                stream.write(b"done\n")
            with open(stream_path, "rb") as stream:
                shadow_git(
                    self.directory,
                    [
                        "-c",
                        "core.fsync=committed",
                        "fast-import",
                        "--quiet",
                        "--done",
                        "--export-marks=" + os.path.relpath(marks_path, self.directory),
                    ],
                    stdin_file=stream,
                )
            marks = dict(line.split() for line in Path(marks_path).read_text().splitlines())
            index = b"".join(
                f"{mode} {marks[':' + str(number)]}\t".encode() + os.fsencode(relative) + b"\0"
                for number, (relative, mode) in enumerate(zip(changed, modes, strict=False), 1)
            )
            self.run(["update-index", "-z", "--index-info"], index)
            logger.info("Snapshot packed: changed_files={} bytes={}", len(changed), total_bytes)

    def capture_paths(
        self,
        previous: dict,
        existing: list[str],
        removed: list[str],
        ref: str,
        *,
        source_modes: dict[str, str] | None = None,
        retain: bool = True,
    ) -> dict:
        """Refresh named paths against an immutable tree, without a worktree walk."""
        self.initialize()
        if self.cold or previous["git_dir"] != self.directory:
            raise ValueError("Incremental snapshot index is unavailable")
        self.run(["read-tree", "-m", previous["tree"]])
        if removed:
            self.run(["update-index", "--force-remove", "-z", "--stdin"], nul(removed))
        if existing:
            self.import_blobs(existing, source_modes=source_modes)
        tree = self.run(["write-tree"]).decode().strip()
        if retain:
            self.run(["update-ref", ref, tree])
        return {**previous, "tree": tree, "ref": ref}


def tree_entries(
    part: dict, root: str, paths: Callable[[str], object] | None = None, selected: list[str] | None = None
) -> dict:
    paths = paths or files.ReadPhasePaths(root)
    if selected == []:
        return {}
    out = shadow_git(
        part["git_dir"],
        [
            "--literal-pathspecs",
            "ls-tree",
            "-r",
            "-l",
            "-z",
            part["tree"],
            *(["--", *selected] if selected is not None else []),
        ],
    )
    result = {}
    for row in out.split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        if kind != b"blob":
            raise ValueError("Snapshot contains an unexpanded nested repository")
        relative = os.fsdecode(name)
        if part["relative"] != ".":
            relative = part["relative"] + "/" + relative
        paths(relative)
        result[relative] = {"oid": oid.decode(), "git_dir": part["git_dir"], "mode": mode.decode(), "size": int(size)}
    return result


def capture(
    root: str,
    repo_rels: list[str],
    checkpoint: str,
    object_store: str,
    policy: dict,
    extra_tracked: set[str] | None = None,
    *,
    force_raw: bool = False,
    capture_controls: bool = True,
) -> dict:
    from app.domains.task.services import task_session_snapshot_service as service

    started = time.perf_counter()
    root = os.path.abspath(root)
    discovered, directories, leaves = scan(root, policy)
    repositories = service._candidate_repo_paths(root, [*repo_rels, *(os.path.relpath(p, root) for p in discovered)])
    if set(discovered) - set(repositories):
        raise ValueError("Invalid repository control entry")
    tracked = service._tracked_paths(root, repositories) | (extra_tracked or set())
    for rel in tracked - leaves.keys():
        full = files.safe_path(root, rel)
        if os.path.lexists(full):
            info = os.lstat(full)
            if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                leaves[rel] = info
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Unsupported tracked file: {rel}")
    protected = sorted(leaves)
    scanned = time.perf_counter()
    logger.info("Snapshot scan complete: files={} scan_ms={:.1f}", len(protected), (scanned - started) * 1000)
    partition_sources = {os.path.relpath(repo, root).replace("\\", "/"): repo for repo in repositories}
    partition_sources.setdefault(".", None)
    groups: dict[str, list[str]] = {key: [] for key in partition_sources}
    ordered = sorted(partition_sources, key=len, reverse=True)
    modes = {}
    for rel in protected:
        group = next(p for p in ordered if p == "." or rel.startswith(p + "/"))
        groups[group].append(rel if group == "." else rel[len(group) + 1 :])
        modes[rel] = stat.S_IMODE(leaves[rel].st_mode)
    token = hashlib.sha256(os.path.abspath(checkpoint).encode()).hexdigest()
    parts = []
    for relative, source in partition_sources.items():
        if relative == "." and source is None and not groups[relative] and repositories:
            # Nested repositories already own all bytes; directories remain in the manifest.
            continue
        parts.append(
            Shadow(root, object_store, relative, source).capture(
                groups[relative], "refs/workspace/" + token, force_raw=force_raw
            )
        )
    metadata_dir = os.path.join(checkpoint, "git")
    os.makedirs(metadata_dir, exist_ok=True)
    payload = {
        "version": VERSION,
        "task_root": root,
        "object_store": object_store,
        "policy": policy,
        "tracked": sorted(tracked),
        "partitions": parts,
        "directories": directories,
        "modes": modes,
        "directory_links": [
            rel
            for rel, info in leaves.items()
            if stat.S_ISLNK(info.st_mode)
            and getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0)
        ],
        "link_placeholders": [
            ((part["relative"] + "/") if part["relative"] != "." else "") + name
            for part in parts
            for name in part.get("link_placeholders", [])
        ],
        "repositories": [service._git_state(root, repo, metadata_dir) for repo in repositories]
        if capture_controls
        else [],
    }
    files.write_json(os.path.join(checkpoint, "worktree.json"), payload)
    logger.info(
        "Snapshot captured: files={} repositories={} scan_ms={:.1f} total_ms={:.1f}",
        len(protected),
        len(repositories),
        (scanned - started) * 1000,
        (time.perf_counter() - started) * 1000,
    )
    return payload


def entries(payload: dict, paths: Callable[[str], object] | None = None) -> dict:
    result = {}
    paths = paths or files.ReadPhasePaths(payload["task_root"])
    for part in payload["partitions"]:
        root = os.path.abspath(payload["object_store"])
        directory = os.path.abspath(part["git_dir"])
        if os.path.commonpath([root, directory]) != root:
            raise ValueError("Snapshot object path escapes store")
        values = tree_entries(part, payload["task_root"], paths)
        if result.keys() & values.keys():
            raise ValueError("Snapshot partitions overlap")
        result.update(values)
    return result


def retain_checkpoint(payload: dict, task_root: str, object_store: str, checkpoint: str, policy: dict) -> dict:
    """Pin a complete H for undo without recapturing its already fixed bytes."""
    if (
        payload.get("version") != VERSION
        or payload.get("policy") != policy
        or os.path.normcase(os.path.abspath(payload["task_root"])) != os.path.normcase(os.path.abspath(task_root))
        or os.path.normcase(os.path.abspath(payload["object_store"])) != os.path.normcase(os.path.abspath(object_store))
        or not payload.get("repositories")
    ):
        raise ValueError("Pinned checkpoint identity or rollback scope differs")
    result = json.loads(json.dumps(payload))
    token = hashlib.sha256(os.path.abspath(checkpoint).encode()).hexdigest()
    for part in result["partitions"]:
        directory = Path(part["git_dir"]).resolve(strict=True)
        if not directory.is_relative_to(Path(object_store).resolve()):
            raise ValueError("Pinned checkpoint Git directory escapes store")
        part["ref"] = "refs/workspace/" + token
        shadow_git(str(directory), ["update-ref", part["ref"], part["tree"]])
    metadata = Path(checkpoint, "git")
    metadata.mkdir(parents=True, exist_ok=True)
    for number, repo in enumerate(result["repositories"]):
        if repo.get("index_copy"):
            raw = Path(repo["index_copy"]).read_bytes()
            if hashlib.sha256(raw).hexdigest() != repo["index_sha256"]:
                raise ValueError("Pinned checkpoint Git index is corrupt")
            path = metadata / f"index-{number}.bin"
            path.write_bytes(raw)
            repo["index_copy"] = str(path)
    files.write_json(os.path.join(checkpoint, "worktree.json"), result)
    return result


def validate(payload: dict, *, rehash: bool = True, inventory: bool = True) -> dict:
    result = entries(payload) if inventory or rehash else {}
    objects = defaultdict(set)
    if rehash:
        for item in result.values():
            objects[item["git_dir"]].add((item["oid"], item["size"]))
    for part in payload["partitions"]:
        directory = part["git_dir"]
        if not Path(directory).resolve().is_relative_to(Path(payload["object_store"]).resolve()):
            raise ValueError("Snapshot object path escapes store")
        # Validate connectivity, then hash the blobs reachable from this cut.
        # Full fsck also decompresses objects from unrelated history and turns.
        shadow_git(directory, ["fsck", "--connectivity-only", "--no-reflogs", "--no-dangling", part["tree"]])
        if rehash:
            for _ in read_blobs(directory, sorted(objects[directory]), max_blob_size=None):
                pass
    return result


def _file_delta(current: dict, saved: dict):
    old = {part["relative"]: part for part in current["partitions"]}
    new = {part["relative"]: part for part in saved["partitions"]}
    if old.keys() != new.keys() or any(old[key]["git_dir"] != new[key]["git_dir"] for key in old):
        return None
    permission_changes = {
        name
        for name in current["modes"].keys() | saved["modes"].keys()
        if current["modes"].get(name) != saved["modes"].get(name)
    }
    roots = sorted(new, key=len, reverse=True)
    scopes = {name: set() for name in roots}
    for name in permission_changes:
        part = next(key for key in roots if key == "." or name.startswith(key + "/"))
        scopes[part].add(name if part == "." else name[len(part) + 1 :])
    for relative, part in new.items():
        if old[relative]["tree"] != part["tree"]:
            delta = shadow_git(
                part["git_dir"],
                [
                    "diff-tree",
                    "-r",
                    "-z",
                    "--name-only",
                    "--no-commit-id",
                    "--no-renames",
                    old[relative]["tree"],
                    part["tree"],
                ],
            )
            scopes[relative].update(os.fsdecode(name) for name in delta.split(b"\0") if name)
    if any(sum(len(name) + 1 for name in scope) > 12000 for scope in scopes.values()):
        return None
    paths = files.ReadPhasePaths(saved["task_root"])
    changes = [
        {
            path: item
            for relative, part in rows.items()
            for path, item in tree_entries(part, saved["task_root"], paths, selected=sorted(scopes[relative])).items()
        }
        for rows in (old, new)
    ]
    return (*changes, changes[0].keys() | changes[1].keys())


def _restore_and_validate_git_controls(checkpoint, root, saved, managed_git_dirs=None, previous_git_dirs=None):
    from app.domains.task.services import task_session_snapshot_service as service

    # A compensation checkpoint can own Git controls removed by an earlier restore.
    for original, parked in saved.get("quarantined_controls", {}).items():
        directory = root if original == "." else files.safe_path(root, original)
        target = os.path.join(directory, ".git")
        if not os.path.lexists(target):
            if os.path.commonpath([os.path.abspath(checkpoint), os.path.abspath(parked)]) != os.path.abspath(
                checkpoint
            ):
                raise ValueError("Invalid Git compensation path")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            os.replace(parked, target)
    for repo in saved["repositories"]:
        actual = git(repo["repo_path"], ["rev-parse", "--absolute-git-dir"]).decode().strip()
        if os.path.normcase(actual) != os.path.normcase(repo["git_dir"]):
            owned_dir = (managed_git_dirs or {}).get(repo["repo_path"])
            previous = (previous_git_dirs or {}).get(repo["repo_path"], set())
            if (
                not owned_dir
                or Path(actual).parent != Path(owned_dir)
                or Path(repo["git_dir"]).parent not in {Path(owned_dir), *(Path(value) for value in previous)}
            ):
                raise ValueError("Repository identity changed")
            # Hydration can allocate a new admin directory for the same worktree.
            repo["git_dir"] = actual
            repo["index_path"] = str(Path(actual) / "index")
        if repo.get("index_copy") and service._sha256_file(repo["index_copy"]) != repo["index_sha256"]:
            raise ValueError("Snapshot Git index is corrupt")


def _restore_worktree_files(root, current, saved, before, desired, changed, clone_file):
    for rel in sorted(changed & before.keys(), key=lambda p: p.count("/"), reverse=True):
        os.remove(files.safe_path(root, rel))
    for rel in sorted(
        set(current["directories"]) - set(saved["directories"]), key=lambda p: p.count("/"), reverse=True
    ):
        directory = files.safe_path(root, rel)
        if os.path.isdir(directory) and not os.listdir(directory):
            os.rmdir(directory)
    for rel in sorted(set(saved["directories"]) - set(current["directories"]), key=lambda p: p.count("/")):
        os.makedirs(files.safe_path(root, rel), exist_ok=True)
    return snapshot_restore_files.apply(root, saved, desired, changed, clone_file)


def _drop_capture_refs(payload: dict) -> None:
    for part in payload["partitions"]:
        shadow_git(part["git_dir"], ["update-ref", "-d", part["ref"]])


def restore(
    checkpoint: str,
    root: str,
    backup: str,
    *,
    managed_git_dirs: dict[str, str] | None = None,
    previous_git_dirs: dict[str, set[str]] | None = None,
    preserve_backup: bool = False,
    clone_file: snapshot_restore_files.CloneFile | None = None,
) -> None:
    from app.domains.task.services import task_session_snapshot_service as service

    started = time.perf_counter()
    saved = read_manifest(os.path.join(checkpoint, "worktree.json"))
    if os.path.normcase(saved["task_root"]) != os.path.normcase(os.path.abspath(root)):
        raise ValueError("Snapshot worktree identity differs")
    with files.store_lock(saved["object_store"]), ExitStack() as captures:
        backup_manifest = os.path.join(backup, "worktree.json")
        replay = preserve_backup and os.path.isfile(backup_manifest)
        if replay:
            read_manifest(backup_manifest)
        managed = managed_git_dirs is not None
        desired = validate(saved, rehash=not managed, inventory=not managed)
        validated_at = time.perf_counter()
        logger.info(
            "Snapshot restore validated: root={} files={} elapsed_ms={:.1f}",
            root,
            len(saved["modes"]),
            (validated_at - started) * 1000,
        )
        _restore_and_validate_git_controls(checkpoint, root, saved, managed_git_dirs, previous_git_dirs)

        if replay:
            backup = captures.enter_context(tempfile.TemporaryDirectory(prefix=".undo-replay-", dir=backup))
        cut = snapshot_restore_capture.begin(root, saved["object_store"], managed=managed_git_dirs is not None)
        current, backup_mode = snapshot_restore_capture.backup(cut, root, backup, saved)
        if backup_mode == "journal":
            for part in current["partitions"]:
                shadow_git(part["git_dir"], ["update-ref", part["ref"], part["tree"]])
        if replay:
            captures.callback(_drop_capture_refs, current)
        delta = _file_delta(current, saved) if managed else None
        if delta is not None:
            before, selected, changed = delta
        else:
            desired = entries(saved) if managed else desired
            before, selected = entries(current), desired
            changed = {
                p
                for p in before.keys() | desired.keys()
                if (before.get(p, {}).get("oid"), before.get(p, {}).get("mode"), current["modes"].get(p))
                != (desired.get(p, {}).get("oid"), desired.get(p, {}).get("mode"), saved["modes"].get(p))
            }
        backed_up_at = time.perf_counter()
        wanted_repos = {r["repo_rel_path"] for r in saved["repositories"]}
        current["quarantined_controls"] = {}
        for repo in current["repositories"]:
            rel = repo["repo_rel_path"]
            if rel not in wanted_repos:
                os.path.join(repo["repo_path"], ".git")
                parked = os.path.join(backup, "git-created", hashlib.sha256(rel.encode()).hexdigest())
                os.makedirs(os.path.dirname(parked), exist_ok=True)
                current["quarantined_controls"][rel] = parked
        files.write_json(os.path.join(backup, "worktree.json"), current)
        for rel, parked in current["quarantined_controls"].items():
            os.replace(os.path.join(root, rel, ".git"), parked)
        cloned, installed = _restore_worktree_files(root, current, saved, before, selected, changed, clone_file)

        service._restore_git_metadata(saved["repositories"])
        restored_at = time.perf_counter()
        verify_mode = "journal"
        if snapshot_restore_capture.verify(cut, root, saved, current, changed, installed):
            cut.set_seed(Path(checkpoint), saved)
        else:
            verify_mode = "inventory"
            _verify_restored(
                root, backup, saved, entries(saved) if delta is not None else desired, captures if replay else None
            )
        logger.info(
            "Snapshot restored: root={} changed_files={} reflink_files={} backup={} verify={} validate_ms={:.1f} backup_ms={:.1f} restore_ms={:.1f} verify_ms={:.1f} total_ms={:.1f}",
            root,
            len(changed),
            cloned,
            backup_mode,
            verify_mode,
            (validated_at - started) * 1000,
            (backed_up_at - validated_at) * 1000,
            (restored_at - backed_up_at) * 1000,
            (time.perf_counter() - restored_at) * 1000,
            (time.perf_counter() - started) * 1000,
        )


def _verify_restored(root, backup, saved, desired, captures):
    verified = capture(
        root,
        [repo["repo_rel_path"] for repo in saved["repositories"]],
        os.path.join(backup, "verification"),
        saved["object_store"],
        saved["policy"],
        set(saved["tracked"]),
        capture_controls=False,
    )
    if captures:
        captures.callback(_drop_capture_refs, verified)
    actual = entries(verified)
    if {path: (item["oid"], item["mode"]) for path, item in actual.items()} != {
        path: (item["oid"], item["mode"]) for path, item in desired.items()
    }:
        raise ValueError("Restored files differ from checkpoint")
    if verified["modes"] != saved["modes"] or not set(saved["directories"]).issubset(verified["directories"]):
        raise ValueError("Restored file modes or directories differ from checkpoint")


def collect(object_store: str) -> None:
    live: dict[str, set[str]] = {}
    paths = [
        *Path(object_store).glob("turn-*/**/worktree.json"),
        *Path(object_store).glob("collaboration-*/**/worktree.json"),
    ]
    for path in paths:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") == VERSION:
            for part in payload["partitions"]:
                live.setdefault(part["git_dir"], set()).add(part["ref"])
    for directory in Path(object_store, "shadow").glob("*"):
        refs = (
            shadow_git(str(directory), ["for-each-ref", "--format=%(refname)", "refs/workspace/"]).decode().splitlines()
        )
        for ref in set(refs) - live.get(str(directory), set()):
            shadow_git(str(directory), ["update-ref", "-d", ref])
        # Git's index also roots the live state. Keep the index for the next turn.
        # Reclaim unreachable objects without searching the whole workspace for
        # new deltas on every undo. Existing compressed representations can be
        # reused; snapshot cleanup is not an archival compression job.
        shadow_git(str(directory), ["-c", "pack.window=0", "gc", "--prune=now"])
