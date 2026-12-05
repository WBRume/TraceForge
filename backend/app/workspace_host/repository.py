"""Git operations and committed-tree compatibility checks."""

import hashlib
import os
import posixpath
import re
import time
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from app.config import settings
from app.core.filesystem import remove_owned_directory
from app.core.git_failures import failure_code, redact, timeout_code
from app.core.subprocess_runner import ProcessTimeoutError, run_git
from app.domains.task.services.git_worktree_service import GitWorktreeError

from .layout import Layout, read_json, write_json

LFS_ERROR = "当前创建工作区暂不支持包含 Git LFS 的仓库，请移除 LFS 依赖或改用非 LFS 仓库"
SUBMODULE_ERROR = "当前创建工作区暂不支持包含 Git 子模块的仓库，请移除子模块或改用不含子模块的仓库"
_blob_flags: OrderedDict[bytes, tuple[bool, bool]] = OrderedDict()
_blob_flags_lock = Lock()


def git_result(root: Path | str, *args: str, data: bytes | None = None, env=None):
    try:
        return run_git(
            list(args),
            cwd=str(root),
            decode_text=False,
            input_data=data,
            env_extra=env,
            timeout_seconds=settings.GIT_CLONE_TIMEOUT_SECONDS if args[0] == "clone" else None,
        )
    except ProcessTimeoutError as exc:
        raise GitWorktreeError(
            f"Git {'无进展超时' if exc.idle else '操作超时'}（{args[0]}，{exc.timeout_seconds:g} 秒）。",
            status_code=504,
            code=timeout_code(args[0], idle=exc.idle),
            timeout_seconds=exc.timeout_seconds,
        ) from exc
    except OSError as exc:
        code = "GIT_UNAVAILABLE" if isinstance(exc, FileNotFoundError) else failure_code(str(exc))
        raise GitWorktreeError(f"Git 无法执行（{args[0]}）。", status_code=500, code=code) from exc


def git_bytes(root: Path | str, *args: str, data: bytes | None = None, env=None) -> bytes:
    result = git_result(root, *args, data=data, env=env)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()[-900:]
        raise GitWorktreeError(f"Git 操作失败 ({args[0]})：{redact(detail)}", code=failure_code(detail))
    return result.stdout


def git(root: Path | str, *args: str, env=None) -> str:
    return git_bytes(root, *args, env=env).decode("utf-8", "surrogateescape").strip()


def revision(root: Path | str, ref: str) -> str:
    return git(root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")


@lru_cache(maxsize=256)
def validate_commit(root: str, sha: str, *, guard_links: bool = False) -> None:
    """Check immutable objects before a Git checkout can run filters."""
    candidates = {}
    for row in git_bytes(root, "ls-tree", "-rlz", "--full-tree", sha).split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, _, oid, size = header.split()
        if mode == b"160000":
            raise GitWorktreeError(SUBMODULE_ERROR, status_code=422, code="GIT_SUBMODULE_UNSUPPORTED")
        basename = name.rsplit(b"/", 1)[-1]
        if basename == b".lfsconfig":
            raise GitWorktreeError(LFS_ERROR, status_code=422, code="GIT_LFS_UNSUPPORTED")
        if mode == b"120000":
            if guard_links:
                git_link_target = git_bytes(root, "cat-file", "blob", oid.decode())
                target = git_link_target.replace(b"\\", b"/")
                destination = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                if (
                    target.startswith(b"/")
                    or b":" in target
                    or destination == b".."
                    or destination.startswith(b"../")
                    or b".git" in destination.lower().split(b"/")
                ):
                    raise GitWorktreeError(
                        "仓库包含指向任务目录外或 Git 控制目录的符号链接。",
                        status_code=422,
                        code="GIT_UNSAFE_SYMLINK",
                    )
            continue
        if basename == b".gitattributes" or (size.isdigit() and int(size) <= 1024):
            candidates[oid] = candidates.get(oid, False) or basename == b".gitattributes"

    _validate_blobs(root, candidates)


def _validate_blobs(root: str, candidates: dict[bytes, bool]) -> None:
    pending = []
    with _blob_flags_lock:
        for oid, attributes in candidates.items():
            if oid not in _blob_flags:
                pending.append(oid)
            else:
                _reject_blob(_blob_flags[oid], attributes)
                _blob_flags.move_to_end(oid)
    objects = pending
    for offset in range(0, len(objects), 256):
        query = b"\n".join(objects[offset : offset + 256]) + b"\n"
        output = git_bytes(root, "cat-file", "--batch", data=query)
        start = 0
        while start < len(output):
            end = output.index(b"\n", start)
            oid, kind, size = output[start:end].split()
            if kind != b"blob":
                raise GitWorktreeError("仓库对象无效。")
            next_start = end + 1 + int(size)
            content = output[end + 1 : next_start]
            start = next_start + 1
            flags = (
                content.startswith(
                    (b"version https://git-lfs.github.com/spec/v1", b"version https://hawser.github.com/spec/v1")
                ),
                any(
                    not line.lstrip().startswith(b"#") and b"filter=lfs" in line.split()[1:]
                    for line in content.splitlines()
                ),
            )
            with _blob_flags_lock:
                _blob_flags[oid] = flags
                _blob_flags.move_to_end(oid)
                if len(_blob_flags) > 65536:
                    _blob_flags.popitem(last=False)
            _reject_blob(flags, candidates[oid])


def _reject_blob(flags: tuple[bool, bool], attributes: bool) -> None:
    pointer, filter_lfs = flags
    if pointer or (attributes and filter_lfs):
        raise GitWorktreeError(LFS_ERROR, status_code=422, code="GIT_LFS_UNSUPPORTED")


def allowed_url(layout: Layout, value: str) -> str:
    value = value.strip()
    if not value or value.startswith("-") or any(ord(char) < 32 for char in value):
        raise GitWorktreeError("仓库地址无效。", status_code=400)
    if Path(value).is_absolute():
        path = layout.scoped("imports", value)
        if not path.is_dir():
            raise GitWorktreeError("本地导入仓库不存在。", status_code=404)
        return str(path)
    parts = urlsplit(value)
    if parts.scheme.lower() in {"http", "https", "git", "ssh"} and parts.hostname and parts.path:
        return value
    if re.fullmatch(r"(?:[\w.-]+@)?[A-Za-z0-9][\w.-]*:[^:\\\s][^:\r\n]*", value):
        return value
    raise GitWorktreeError("托管节点仅接受 Git 网络地址或 imports 内的仓库。", status_code=400)


def repo_key(url: str) -> str:
    if "://" in url:
        parts = urlsplit(url)
        userinfo, separator, host = parts.netloc.rpartition("@")
        netloc = userinfo + separator + host.lower()
        url = urlunsplit((parts.scheme.lower(), netloc, parts.path.rstrip("/"), parts.query, ""))
    elif Path(url).is_absolute():
        url = os.path.normcase(os.path.normpath(url))
    return hashlib.sha256(url.encode()).hexdigest()


def ensure_repo(url: str, path: Path, *, bare: bool) -> bool:
    """Publish a clone atomically while the caller serializes creation."""
    created = not path.exists()
    if created:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".clone-{uuid4().hex}")
        try:
            options = ["--bare"] if bare else ["--no-checkout"]
            git(path.parent, "clone", "--no-local", *options, "--", url, str(temporary))
            if bare:
                git(temporary, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
                git(temporary, "config", "core.checkStat", "default")
                git(temporary, "config", "core.trustctime", "true")
                configure_bare_maintenance(temporary)
            _verify_remote(temporary, url)
            temporary.rename(path)
        finally:
            if temporary.exists():
                remove_owned_directory(temporary)
        return True
    _verify_remote(path, url)
    return False


def _verify_remote(path: Path, url: str) -> None:
    origin = git(path, "config", "--local", "--get", "remote.origin.url")
    if repo_key(origin) != repo_key(url):
        raise GitWorktreeError("工作区仓库的远端地址与绑定不一致。", code="GIT_REMOTE_MISMATCH")


def configure_bare_maintenance(base: Path) -> None:
    result = git_result(base, "config", "--local", "--get-regexp", r"^(maintenance\.auto|gc\.auto)$")
    configured = set(result.stdout.splitlines())
    for key, value in (("maintenance.auto", "false"), ("gc.auto", "0")):
        if f"{key} {value}".encode() not in configured:
            git(base, "config", "--local", "--replace-all", key, value)


def fetch_ref(base: Path, ref: str, ref_type: str, *, layout: Layout | None = None) -> tuple[str, str]:
    if not ref:
        refs = git(base, "ls-remote", "--symref", "--", "origin", "HEAD").splitlines()
        default = next((item.split("\t")[0] for item in refs if item.startswith("ref: refs/heads/")), "")
        if default:
            ref = default.removeprefix("ref: refs/heads/")
        else:
            local = git_result(base, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
            ref = (
                local.stdout.decode().strip().removeprefix("origin/")
                if local.returncode == 0
                else git(base, "symbolic-ref", "--short", "HEAD")
            )
    prefix = "refs/tags/" if ref_type == "TAG" else "refs/heads/"
    git(base, "check-ref-format", prefix + ref)
    target = prefix + ref if ref_type == "TAG" else "refs/remotes/origin/" + ref
    if layout is not None:
        return ref, _fetch_shared(layout, base, prefix + ref, target)
    git(base, "fetch", "--no-recurse-submodules", "--", "origin", f"+{prefix}{ref}:{target}")
    return ref, revision(base, target)


def _fetch_shared(layout: Layout, base: Path, upstream: str, target: str) -> str:
    requested = time.time_ns()
    key = hashlib.sha256(os.fsencode(base) + b"\0" + os.fsencode(target)).hexdigest()
    root = layout.root / "state" / "repo-fetch"
    root.mkdir(exist_ok=True)
    path = layout.scoped("state", root / (key + ".json"))
    temporary = "refs/workspace/fetch/" + key
    with layout.lock("repo-fetch", key):
        recent = read_json(path, {})
        if recent.get("at", 0) >= requested:
            return recent["sha"]
        git(
            base,
            "fetch",
            "--no-recurse-submodules",
            "--no-auto-maintenance",
            "--no-write-fetch-head",
            "--no-tags",
            "--refmap=",
            "--",
            "origin",
            f"+{upstream}:{temporary}",
        )
        oid = git(base, "rev-parse", "--verify", temporary)
        sha = revision(base, temporary)
        with layout.repository_lock(base):
            old = git_result(base, "rev-parse", "--verify", "--quiet", target)
            expected = old.stdout.decode().strip() if old.returncode == 0 else "0" * len(oid)
            commands = f"update {target} {oid} {expected}\ndelete {temporary} {oid}\n"
            git_bytes(base, "update-ref", "--stdin", data=commands.encode("utf-8", "surrogateescape"))
        write_json(path, {"at": time.time_ns(), "sha": sha})
        return sha
