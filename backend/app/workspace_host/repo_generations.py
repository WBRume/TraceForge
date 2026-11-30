"""Route new XFS bindings while preserving existing Git common directories."""

import re
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import uuid4

from app.domains.task.services.git_worktree_service import GitWorktreeError

from .layout import Layout, inside, read_json, write_json

_REPOSITORY = re.compile(r"(?P<key>[a-f0-9]{64})(?:-[a-f0-9]{32})?\.git")


class RouteChanged(GitWorktreeError):
    pass


def key_for(name: str) -> str | None:
    match = _REPOSITORY.fullmatch(name)
    return match["key"] if match else None


def generation(layout: Layout, key: str, name: str) -> Path:
    if key_for(name) != key:
        raise ValueError("Invalid repository generation")
    return layout.scoped("repos", layout.root / "repos" / name)


def route_path(layout: Layout, key: str) -> Path:
    root = layout.root / "state" / "repo-generations"
    root.mkdir(exist_ok=True)
    return inside(root, root / f"{key}.json")


def route(layout: Layout, key: str) -> dict:
    return read_json(route_path(layout, key), {"current": f"{key}.git", "retired": None})


def current(layout: Layout, key: str) -> Path:
    return generation(layout, key, route(layout, key)["current"])


def previous_admin_dirs(layout: Layout, base: Path, entry: dict) -> set[str]:
    key = key_for(base.name)
    directories = set()
    for value in entry.get("previous_bases", ()):
        previous = generation(layout, key, Path(value).name)
        if Path(value) != previous:
            raise GitWorktreeError("工作区历史仓库路径无效。")
        directories.add(str(previous / "worktrees"))
    return directories


@contextmanager
def reserve(layout: Layout, key: str):
    # Retirement uses the same gate. Resolve the pointer and take the physical
    # use lease as one step without holding the gate during any Git command.
    with ExitStack() as use:
        with layout.lock("repo-route", key):
            base = current(layout, key)
            use.enter_context(layout.repository_use(base, timeout=0))
        yield base


@contextmanager
def try_retired(layout: Layout, key: str):
    with ExitStack() as use:
        name = route(layout, key)["retired"]
        if name is None:
            yield None
            return
        base = generation(layout, key, name)
        try:
            use.enter_context(layout.repository_use(base, timeout=0))
        except GitWorktreeError as error:
            if error.status_code != 503:
                raise
            yield None
            return
        # An exclusive retirement already in flight may have finished between
        # reading the pointer and acquiring the physical lease.
        yield base if route(layout, key)["retired"] == name and base.is_dir() else None


def _epoch_path(layout: Layout) -> Path:
    return layout.root / "state" / ".workspace-bindings"


def workspaces_epoch(layout: Layout) -> str | None:
    return read_json(_epoch_path(layout))


def save_workspace(layout: Layout, path: Path, value: dict | None) -> None:
    with layout.lock("workspace-bindings"):
        for entry in value["entries"] if value else ():
            name = Path(entry["base"]).name
            if (key := key_for(name)) is None or route(layout, key)["current"] != name:
                raise RouteChanged("工作区仓库已更新，请重试。")
        # Invalidate readers before publishing a new fixed binding. A crash
        # anywhere in the transaction still invalidates their snapshot.
        write_json(_epoch_path(layout), uuid4().hex)
        if value is None:
            path.unlink(missing_ok=True)
        else:
            write_json(path, value)


def workspace_pins(layout: Layout, key: str) -> set[str]:
    paths = (layout.root / "state" / "workspaces").glob("*.json")
    return {
        entry["sha"]
        for path in paths
        for entry in read_json(path, {}).get("entries", [])
        if key_for(Path(entry["base"]).name) == key
    }


def _activity_path(layout: Layout, base: Path) -> Path:
    root = layout.root / "state" / "repo-bindings"
    root.mkdir(exist_ok=True)
    return inside(root, root / f"{base.stem}.json")


def activity(layout: Layout, base: Path) -> str | None:
    return read_json(_activity_path(layout, base))


def note_binding(layout: Layout, base: Path) -> None:
    # Call with the use lease held and before creating an owner record.
    write_json(_activity_path(layout, base), uuid4().hex)


def boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def repo_epoch(request: dict) -> int | None:
    return request.get("repo_version", request.get("version"))


def publish(
    layout: Layout, key: str, source: Path, staged: Path, *, workspace_epoch, request_path, request_epoch
) -> bool:
    with (
        layout.lock("repo-route", key, timeout=0),
        layout.lock("workspace-bindings", timeout=0),
        layout.lock("repo-collect-request", timeout=0),
    ):
        value = route(layout, key)
        request = read_json(request_path, {})
        if (
            value["current"] != source.name
            or value["retired"] is not None
            or workspaces_epoch(layout) != workspace_epoch
            or repo_epoch(request) != request_epoch
        ):
            return False
        write_json(route_path(layout, key), {"current": staged.name, "retired": source.name, "published": time.time()})
        return True


def forget_retired(layout: Layout, key: str, base: Path) -> None:
    value = route(layout, key)
    if value["retired"] != base.name:
        raise GitWorktreeError("仓库退役状态已变化。", status_code=409)
    write_json(route_path(layout, key), {"current": value["current"], "retired": None})
