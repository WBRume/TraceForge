"""Describe the pinned repository view required by a requirement preview."""

from app.domains.auth.models.user import Workspace
from app.domains.workspace_asset.services.common.errors import WorkspaceAssetError


def specification(db, workspace_id: str) -> dict | None:
    workspace = db.get(Workspace, workspace_id)
    if not workspace or not workspace.workspace_host:
        return None
    rows = list(workspace.repositories)
    if any(not row.base_commit_sha for row in rows):
        raise WorkspaceAssetError("工作区仓库尚未准备完成。", status_code=409)
    repositories = [
        {"relative": row.repo_slug, "url": row.repo_url, "ref": row.branch_name, "ref_type": row.ref_type or "BRANCH"}
        for row in rows
    ]
    if not repositories and workspace.git_repo_url:
        repositories = [{"relative": ".", "url": workspace.git_repo_url}]
    return {
        "profile": workspace.workspace_host,
        "workspace_path": workspace.project_path,
        "repositories": repositories,
        "pins": {row.repo_slug: row.base_commit_sha for row in rows},
    }
