from app.workspace_host import cgroup_cpu, repo_process


def test_cgroup_v2_checks_ancestor_quota_with_its_own_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(cgroup_cpu, "_limited_affinity", lambda: None)
    mount = tmp_path / "cgroup"
    parent = mount / "container"
    leaf = parent / "agent"
    leaf.mkdir(parents=True)
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "mountinfo").write_text(f"30 12 0:28 /tenant {mount} rw - cgroup2 cgroup rw\n")
    (proc / "cgroup").write_text("0::/tenant/container/agent\n")
    (leaf / "cpu.max").write_text("max 100000\n")
    (leaf / "cpu.stat").write_text("usage_usec 200000\n")
    (parent / "cpu.max").write_text("150000 100000\n")
    (parent / "cpu.stat").write_text("usage_usec 1400000\n")

    leaf_counter, parent_counter = cgroup_cpu.counters(proc)
    assert leaf_counter.read() is None
    assert parent_counter.read() == (1.4, 1.5)

    snapshots = iter(
        [(1, 100, 90, 0, {parent_counter: (0, 1.5)}), (2, 200, 180, 0, {parent_counter: parent_counter.read()})]
    )
    monkeypatch.setattr(repo_process.Load, "_read", lambda _: next(snapshots))
    monkeypatch.setattr(repo_process.os, "major", lambda _device: 0, raising=False)
    monkeypatch.setattr(repo_process.os, "minor", lambda _device: 0, raising=False)

    class Layout:
        root = tmp_path

        def repository_under_pressure(self):
            return False

    assert repo_process.Load(Layout()).busy()


def test_cgroup_v1_normalizes_cpuacct_and_bandwidth_units(tmp_path, monkeypatch):
    monkeypatch.setattr(cgroup_cpu, "_limited_affinity", lambda: None)
    mount = tmp_path / "cpu"
    mount.mkdir()
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "cgroup").write_text("3:cpu,cpuacct:/\n")
    (proc / "mountinfo").write_text(f"30 12 0:28 /container {mount} rw - cgroup cgroup rw,cpu,cpuacct\n")
    (mount / "cpu.cfs_quota_us").write_text("50000\n")
    (mount / "cpu.cfs_period_us").write_text("100000\n")
    (mount / "cpuacct.usage").write_text("450000000\n")

    (counter,) = cgroup_cpu.counters(proc)
    assert counter.read() == (0.45, 0.5)
