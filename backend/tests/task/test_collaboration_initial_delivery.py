from app.domains.task.services.task_snapshot_store import write_json
from app.domains.workspace_collaboration import content, initial_delivery


def entry(path, sha):
    return {"path": path, "sha256": sha * 64, "content_sha256": "f" * 64, "mode": "100644", "size": 5}


def repository(*entries):
    return {"task_repository_id": "repo", "base_commit_sha": "a" * 40, "files": list(entries)}


def test_checkout_delivery_carries_raw_change_and_deletion():
    before = repository(entry("file", "a"), entry("delete", "b"))
    current = repository(entry("file", "c"), entry("new", "d"))
    proofs, changes = initial_delivery.between([before], [current])
    assert proofs == [
        {
            "task_repository_id": "repo",
            "base_commit_sha": "a" * 40,
            "files_digest": initial_delivery.files_digest(list(reversed(before["files"]))),
        }
    ]
    assert changes[0]["deleted"] == ["delete"]
    assert changes[0]["files"] == current["files"]


def test_attached_snapshot_keeps_capture_when_preview_replaces_the_cache(tmp_path):
    key = "d" * 64
    source = tmp_path / "captures" / (key + ".json")
    write_json(str(source), {"checkpoint": "first"})
    content.attach_capture(tmp_path, key, "snapshot")
    write_json(str(source), {"checkpoint": "new"})
    attached = tmp_path / "snapshots" / "snapshot.json"
    assert '"first"' in attached.read_text(encoding="utf-8")
    assert '"new"' in source.read_text(encoding="utf-8")
