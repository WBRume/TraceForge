"""Read the Linux CPU budget visible to this process and its ancestors."""

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


@dataclass(frozen=True)
class Counter:
    group: Path
    usage: Path
    unified: bool
    affinity: int | None = None

    def read(self) -> tuple[float, float] | None:
        if self.unified:
            maximum = self.group / "cpu.max"
            quota, period = maximum.read_text().split() if maximum.is_file() else ("max", "100000")
            limit = None if quota == "max" else int(quota) / int(period)
        else:
            quota = int((self.group / "cpu.cfs_quota_us").read_text())
            limit = None if quota < 0 else quota / int((self.group / "cpu.cfs_period_us").read_text())
        if self.affinity is not None:
            limit = min(limit, self.affinity) if limit is not None else self.affinity
        if not limit or limit < 0:
            return None
        if self.unified:
            fields = dict(line.split() for line in self.usage.read_text().splitlines())
            return int(fields["usage_usec"]) / 1_000_000, limit
        return int(self.usage.read_text()) / 1_000_000_000, limit


def _path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value)


def _memberships(proc: Path):
    groups = {}
    for line in (proc / "cgroup").read_text().splitlines():
        _, controllers, directory = line.split(":", 2)
        for controller in controllers.split(","):
            groups[controller] = PurePosixPath(directory)
    return groups


def _mounts(proc: Path, memberships):
    locations = {}
    for line in (proc / "mountinfo").read_text().splitlines():
        mount, description = line.split(" - ", 1)
        fs, _, options = description.split()
        if fs not in ("cgroup", "cgroup2"):
            continue
        fields = mount.split()
        root, target = PurePosixPath(_path(fields[3])), Path(_path(fields[4]))
        controllers = ("",) if fs == "cgroup2" else options.split(",")
        for controller in controllers:
            if (group := memberships.get(controller)) is None:
                continue
            if group.is_relative_to(root):
                leaf = target.joinpath(*group.relative_to(root).parts)
            elif group.is_absolute() and ".." not in group.parts:
                # A private cgroup namespace can report its own paths while
                # mountinfo still exposes the host-relative subtree root.
                leaf = target.joinpath(*group.relative_to("/").parts)
            else:
                continue
            if leaf.is_dir():
                locations[controller] = (leaf, target)
    return locations


def _ancestors(leaf: Path, mount: Path):
    while leaf.is_relative_to(mount):
        yield leaf
        if leaf == mount:
            break
        leaf = leaf.parent


def _limited_affinity() -> int | None:
    try:
        available = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        return None
    return available if 0 < available < (os.cpu_count() or available) else None


def counters(proc: Path = Path("/proc/self")) -> tuple[Counter, ...]:
    try:
        mounts = _mounts(proc, _memberships(proc))
    except (OSError, ValueError):
        return ()
    affinity = _limited_affinity()
    if "" in mounts:
        leaf, mount = mounts[""]
        unified = tuple(
            Counter(group, group / "cpu.stat", True, affinity if group == leaf else None)
            for group in _ancestors(leaf, mount)
            if (group / "cpu.stat").is_file() and ((group / "cpu.max").is_file() or (group == leaf and affinity))
        )
        if unified:
            return unified
    if "cpu" not in mounts or "cpuacct" not in mounts:
        return ()
    leaf, mount = mounts["cpu"]
    acct, _ = mounts["cpuacct"]
    return tuple(
        Counter(
            group,
            (group if (group / "cpuacct.usage").is_file() else acct) / "cpuacct.usage",
            False,
            affinity if group == leaf else None,
        )
        for group in _ancestors(leaf, mount)
        if (group / "cpu.cfs_quota_us").is_file()
    )
