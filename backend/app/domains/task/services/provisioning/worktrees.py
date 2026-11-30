"""Register under the workspace lock; materialize under the task bootstrap lock."""

import os

from sqlalchemy.orm import Session

from app.domains.auth.models.user import Workspace
from app.domains.task.models.task import SddTask, TaskStatus
from app.domains.task.models.task_repository import TaskRepositoryState
from app.domains.task.services import git_worktree_service as git
from app.domains.task.services.task_repository_details import (
    LEGACY_CHECKOUT_KEY,
    read_commit_info,
    save_commit_snapshot,
)
from app.domains.task.services.task_workspace import repositories
from app.workspace_host import client as workspace_host

REGISTRATION_KEY = "provision_worktrees"


def register_worktrees(db: Session, *, workspace_id: str, task_id: str) -> None:
    """Pin commits and persist ownership before releasing the workspace lock."""
    task = db.query(SddTask).filter_by(id=task_id, workspace_id=workspace_id).one()
    workspace = db.get(Workspace, workspace_id)
    if workspace is None:
        raise ValueError("Workspace not found")
    if task.status == TaskStatus.INITIALIZED:
        return  # Re-delivery after readiness was committed, before job success.
    if task.status != TaskStatus.PROVISIONING:
        raise ValueError("Task no longer provisioning")
    if (task.task_meta_json or {}).get(REGISTRATION_KEY):
        return  # Resume the original pinned commits, never fetch again.
    task_repos = repositories.get_task_repositories(db, task.id)
    entries = []
    if workspace_host.task_profile(task):
        existing = {row.repo_slug: row for row in workspace.repositories}
        specs = [
            {
                "relative": repo.rel_path,
                "url": repo.repo_url,
                "ref": repo.branch_name,
                "ref_type": repo.ref_type
                or (
                    "TAG"
                    if repo.repo_slug in existing
                    and existing[repo.repo_slug].ref_type == "TAG"
                    and existing[repo.repo_slug].branch_name == repo.branch_name
                    else "BRANCH"
                ),
            }
            for repo in task_repos
        ]
        if not specs and workspace.git_repo_url:
            specs.append({"url": workspace.git_repo_url})
        entries = workspace_host.task_call(
            task,
            "task.register",
            operation_key=task.id,
            workspace_path=workspace.project_path,
            repositories=specs,
        )
        by_path = {entry["relative"]: entry for entry in entries}
        for repo in task_repos:
            entry = by_path[repo.rel_path]
            repo.base_commit_sha = entry["sha"]
            repo.ref_type = entry["ref_type"]
            entry["repository_id"] = repo.id
            save_commit_snapshot(task, repo.id, entry["commit"])
        if not task_repos and entries:
            entry = entries[0]
            details = {
                "branch_name": entry["ref"],
                "task_branch": git.task_branch_name(task.id),
                "base_commit_sha": entry["sha"],
                "base_commit": entry["commit"],
            }
            task.task_meta_json = {**task.task_meta_json, LEGACY_CHECKOUT_KEY: details}
    elif task_repos:
        bindings = repositories.build_task_worktree_bindings(db, workspace, task)
        git.create_task_worktrees(base_bindings=bindings, task_root=task.project_path, task_id=task.id, checkout=False)
        bases = {binding.repo_slug: binding.base_dir for binding in bindings}
        for repo in task_repos:
            path = os.path.join(task.project_path, repo.rel_path)
            sha = git.read_repo_head_sha(path)
            repo.base_commit_sha = sha
            save_commit_snapshot(task, repo.id, read_commit_info(path, sha))
            entries.append({"repository_id": repo.id, "base": bases[repo.repo_slug], "path": path, "sha": sha})
    else:
        details = {}
        git.create_task_worktree(
            repo_path=workspace.project_path,
            task_id=task.id,
            task_project_path=task.project_path,
            expected_git_repo_url=workspace.git_repo_url,
            checkout_details=details,
            checkout=False,
        )
        task.task_meta_json = {**(task.task_meta_json or {}), LEGACY_CHECKOUT_KEY: details}
        entries.append({"base": workspace.project_path, "path": task.project_path, "sha": details["base_commit_sha"]})
    if any(not entry["sha"] for entry in entries):
        raise ValueError("Registered worktree has no pinned commit")
    task.task_meta_json = {**(task.task_meta_json or {}), REGISTRATION_KEY: {"version": 1, "entries": entries}}
    db.commit()


def materialize_worktrees(db: Session, task: SddTask, checkpoint) -> bool:
    """Return false for legacy/direct callers without a staged registration."""
    receipt = (task.task_meta_json or {}).get(REGISTRATION_KEY)
    if not receipt:
        return False
    if receipt.get("files_ready"):
        return True
    if workspace_host.task_profile(task):
        checkpoint()
        workspace_host.task_call(task, "task.materialize", operation_key=task.id)
    else:
        for entry in receipt["entries"]:
            checkpoint()
            git.checkout_registered_worktree(
                repo_path=entry["base"], task_path=entry["path"], task_id=task.id, sha=entry["sha"]
            )
    checkpoint()
    for repo in repositories.get_task_repositories(db, task.id):
        repo.state = TaskRepositoryState.READY
        repo.error_message = None
    task.task_meta_json = {**task.task_meta_json, REGISTRATION_KEY: {**receipt, "files_ready": True}}
    # Re-delivery must not reset files after skill materialization or snapshots.
    db.commit()
    return True
