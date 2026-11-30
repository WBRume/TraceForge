"""Conservative periodic object maintenance for retained bare repositories."""

import logging
import re
import time
from pathlib import Path

from app.config import settings
from app.domains.task.services.git_worktree_service import GitWorktreeError

from .layout import inside, read_json, write_json
from .repository import configure_bare_maintenance, git, git_bytes

logger = logging.getLogger(__name__)
_PIN_PREFIX = "refs/traceforge/maintenance/"
_OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")


def _sync_pins(host, base: Path, pins: list[str]) -> None:
    state = host.layout.root / "state"
    saved = (*state.glob("*.json"), *(state / "workspaces").glob("*.json"), *(state / "previews").glob("*.json"))
    commits = set(pins)
    for record in saved:
        for entry in read_json(record, {}).get("entries", []):
            if Path(entry["base"]) == base:
                commits.add(entry["sha"])
    pool = inside(host.layout.root / "templates", host.layout.root / "templates" / base.stem)
    if pool.is_dir():
        commits.update(template.name for template in host.pool._ready(pool))
    wanted = sorted(sha for sha in commits if _OID.fullmatch(sha))
    results = (
        git_bytes(
            base, "cat-file", "--batch-check=%(objectname) %(objecttype)", data=("\n".join(wanted) + "\n").encode()
        )
        if wanted
        else b""
    )
    present = {row.split()[0].decode() for row in results.splitlines() if row.endswith(b" commit")}
    refs = set(git(base, "for-each-ref", "--format=%(refname)", _PIN_PREFIX).splitlines())
    needed = {_PIN_PREFIX + sha for sha in present}
    commands = [f"update {_PIN_PREFIX}{sha} {sha}\n" for sha in sorted(present) if _PIN_PREFIX + sha not in refs]
    commands.extend(f"delete {ref}\n" for ref in sorted(refs - needed))
    if commands:
        git_bytes(base, "update-ref", "--stdin", data="".join(commands).encode())


def collect(host, repos: list[Path], pins: dict[str, list[str]]) -> None:
    interval = settings.WORKSPACE_REPO_GC_INTERVAL_HOURS * 3600
    if not interval or not repos:
        return
    state = inside(host.layout.root / "state", host.layout.root / "state" / "repo-gc")
    state.mkdir(exist_ok=True)
    try:
        with host.layout.lock("repo-gc", timeout=0):
            _collect_due(host, sorted(repos), pins, state, interval)
    except GitWorktreeError as exc:
        if exc.status_code != 503:
            raise


def _collect_due(host, repos, pins, state: Path, interval: float) -> None:
    now = time.time()
    for base in repos:
        record = inside(state, state / f"{base.stem}.json")
        schedule = read_json(record)
        if schedule is None:
            write_json(record, {"next_at": now + interval})
            continue
        if schedule["next_at"] > now:
            continue
        try:
            with (
                host.layout.repository_use(base, shared=False, timeout=0),
                host.layout.repository_lock(base, timeout=0),
            ):
                if not base.is_dir():
                    continue
                configure_bare_maintenance(base)
                _sync_pins(host, base, pins.get(base.stem, []))
                git(
                    base,
                    "-c",
                    "gc.worktreePruneExpire=never",
                    "-c",
                    "pack.threads=1",
                    "gc",
                    "--quiet",
                    "--no-detach",
                    "--cruft",
                    "--prune=2.weeks.ago",
                )
                write_json(record, {"next_at": time.time() + interval})
                return
        except GitWorktreeError as exc:
            if exc.status_code == 503:
                continue
            write_json(record, {"next_at": time.time() + min(interval, 3600)})
            logger.warning("Bare repository maintenance deferred for %s: %s", base.stem, exc)
            return
