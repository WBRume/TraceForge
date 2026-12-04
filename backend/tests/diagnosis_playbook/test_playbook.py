"""Keep platform verification retired while Agent diagnosis owns new work."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.dependencies import get_current_user, get_db
from app.domains.case_center.models.case import SddCase
from app.domains.diagnosis_playbook import analysis_guide, router
from app.domains.diagnosis_playbook.contracts import digest
from app.domains.diagnosis_playbook.models import CasePlaybookLink, PlaybookRun, PlaybookSpec
from tests.workspace_asset.test_workspace_asset_boundary import _seed_workspace


def test_retired_verification_records_are_not_served(db):
    user, workspace, task = _seed_workspace(db)
    task.task_type = "DIAGNOSIS"
    legacy = {
        "apiVersion": "troubleshooting/v1",
        "kind": "TroubleshootingPlaybook",
        "metadata": {"id": "legacy", "version": "1", "title": "Archived verification", "taskType": "DIAGNOSIS"},
        "execution": {"shell": False, "bundle": "registry://historical/example/1"},
        "stages": [{"id": "probe", "objective": "Read the latest error output", "verification": {"command": {}}}],
    }
    spec = PlaybookSpec(
        workspace_id=workspace.id,
        spec_key="legacy",
        version="1",
        spec_digest=digest(legacy),
        bundle_digest="historical",
        spec_json={"spec": legacy},
    )
    db.add(spec)
    db.flush()

    execution_id = "archived-execution"
    run = PlaybookRun(
        workspace_id=workspace.id,
        task_id=task.id,
        spec_id=spec.id,
        creator_id=user.id,
        idempotency_key="old-run",
        request_digest="historical",
        phase="PROBE",
        state="VERIFYING",
        active_step="probe",
        data_json={"evidence": [{"execution_id": execution_id, "artifacts": [{"name": "stdout"}]}]},
    )
    case = SddCase(workspace_id=workspace.id, creator_id=user.id, title="Existing case")
    db.add_all([run, case])
    db.flush()
    db.add(CasePlaybookLink(case_id=case.id, spec_id=spec.id, source_run_id=run.id, revision_json={}))
    db.commit()
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user

    guide = analysis_guide.task_binding(db, workspace.id, spec.id)
    assert guide["steps"] == [{"id": "probe", "objective": "Read the latest error output"}]
    assert guide["usage"] == "ANALYSIS_GUIDE"

    with TestClient(app) as client:
        spec_route = f"/workspaces/{workspace.id}/cases/playbooks"
        [listed_spec] = client.get(spec_route).json()["items"]
        assert listed_spec["id"] == spec.id and "statistics" not in listed_spec
        assert client.get(f"{spec_route}/{spec.id}").json()["can_edit"] is False
        rejected = client.post(spec_route, json={"document": legacy})
        assert rejected.status_code == 422
        assert rejected.json()["detail"]["code"] == "AGENT_DIAGNOSIS_REQUIRED"
        base = f"/workspaces/{workspace.id}/tasks/{task.id}/playbook-runs"
        run_url = f"{base}/{run.id}"
        evidence = f"{run_url}/evidence/{execution_id}"
        for url in (
            base,
            run_url,
            f"{run_url}/events",
            evidence,
            f"{evidence}/artifacts/stdout",
            f"/workspaces/{workspace.id}/cases/{case.id}/technical-revisions",
        ):
            assert client.get(url).status_code == 404, url
        assert client.post(base, json={"spec_id": spec.id}).status_code == 404
        assert client.post(f"{run_url}/commands", json={"action": "continue"}).status_code == 404
        assert client.post(evidence, json={"exit_code": 0}).status_code == 404
    assert db.query(PlaybookRun).count() == 1


def test_technical_case_search_authorization(db):
    from app.domains.search.service import hydrate
    from app.domains.search.worker import current_document

    user, workspace, task = _seed_workspace(db)
    case = SddCase(
        workspace_id=workspace.id,
        creator_id=user.id,
        title="physical deadlock",
        status="TECHNICALLY_VERIFIED",
        archive_origin="PLAYBOOK",
        root_cause="lock order",
    )
    db.add(case)
    db.commit()
    doc = current_document(db, f"case:{case.id}")
    assert doc["kind"] == "case"
    result = hydrate(db, user.id, [doc], 0, 10, "deadlock", [workspace.id])
    assert result[0][0]["target"]["params"]["caseId"] == case.id
    assert hydrate(db, user.id, [doc], 0, 10, "deadlock", ["other-workspace"])[0] == []
    case.status = "DRAFT"
    db.flush()
    assert current_document(db, f"case:{case.id}")["deleted"]


def test_playbook_route_precedence_over_case_detail(db, monkeypatch):
    from fastapi.testclient import TestClient

    from app.dependencies import get_current_user, get_db
    from app.main import app

    user = type("U", (), {"id": "test-user", "is_active": True})()
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    res = TestClient(app).get("/api/workspaces/nonexistent-ws-id/cases/playbooks")
    assert res.status_code == 403
    assert res.json()["detail"] == "No access to this workspace"
