"""Preserve the phase and cause of a workspace creation failure."""

import re

from pydantic import ValidationError

from app.core.git_failures import failure_code, redact, storage_failure_code, timeout_code
from app.domains.workflow.schemas.provision_failure import WorkspaceProvisionFailure

UNCONFIRMED = {"WORKSPACE_AGENT_REPLY_TIMEOUT", "WORKSPACE_OPERATION_UNCONFIRMED"}
_LEGACY_RECEIPT = re.compile(r"工作区操作结果待确认.+[（(]([a-f0-9-]{36})[）)]", re.IGNORECASE)
_GIT_TIMEOUT = re.compile(r"Git command timed out after ([\d.]+)s(?:\s*:\s*git (\w+))?", re.IGNORECASE)
_MESSAGES = {
    "WORKSPACE_QUEUE_TIMEOUT": "等待工作区创建队列超时，请稍后重试。",
    "WORKSPACE_REPO_LOCK_TIMEOUT": "等待仓库锁超时，仓库可能正在被其他任务使用。",
    "WORKSPACE_RESOURCE_BUSY": "工作区执行节点上的资源正忙。",
    "WORKSPACE_AGENT_REPLY_TIMEOUT": "等待执行节点回执超时，仓库准备可能仍在执行。",
    "WORKSPACE_OPERATION_UNCONFIRMED": "仓库准备结果待确认，执行节点可能仍在处理。",
    "WORKSPACE_AGENT_CONNECT_TIMEOUT": "连接工作区执行节点超时，请检查节点与网络。",
    "WORKSPACE_AGENT_READ_TIMEOUT": "等待工作区执行节点回复超时。",
    "WORKSPACE_AGENT_UNREACHABLE": "无法连接工作区执行节点，请检查节点是否在线。",
    "WORKSPACE_AGENT_INVALID_RESPONSE": "工作区执行节点返回了无效的回复。",
    "WORKSPACE_AGENT_AUTH_FAILED": "工作区执行节点的认证失败，请联系管理员检查节点凭证。",
    "WORKSPACE_AGENT_MISMATCH": "工作区执行节点或存储配置不匹配，请联系管理员检查配置。",
    "WORKSPACE_RESULT_INCOMPLETE": "执行节点返回的仓库准备结果不完整。",
    "WORKSPACE_PATH_CONFLICT": "工作区目录已被占用，请选择其他目录。",
    "WORKSPACE_DISK_FULL": "执行节点的磁盘空间或配额不足。",
    "WORKSPACE_STORAGE_ACCESS": "执行节点没有工作区目录的写入权限。",
    "WORKSPACE_STORAGE_FAILED": "执行节点无法读写工作区存储。",
    "WORKSPACE_INVALID_REQUEST": "请检查工作区创建参数。",
    "GIT_CLONE_TIMEOUT": "Git 克隆超时，仓库下载未完成。",
    "GIT_FETCH_TIMEOUT": "Git 拉取超时，仓库更新未完成。",
    "GIT_CHECKOUT_TIMEOUT": "Git 检出达到最长运行时限。",
    "GIT_OPERATION_TIMEOUT": "执行节点运行 Git 命令超时。",
    "GIT_CLONE_IDLE_TIMEOUT": "Git 克隆长时间没有下载进展，已停止。",
    "GIT_FETCH_IDLE_TIMEOUT": "Git 拉取长时间没有下载进展，已停止。",
    "GIT_CHECKOUT_IDLE_TIMEOUT": "Git 检出长时间没有进展，已停止。",
    "GIT_OPERATION_IDLE_TIMEOUT": "Git 长时间没有进展，执行已停止。",
    "GIT_AUTH_FAILED": "Git 仓库认证失败或访问被拒绝，请检查凭证与仓库权限。",
    "GIT_REPOSITORY_NOT_FOUND": "远端仓库不存在或当前凭证无法访问，请检查仓库地址和权限。",
    "GIT_REF_NOT_FOUND": "远端找不到选定的分支或标签，请检查所选版本。",
    "GIT_REMOTE_UNREACHABLE": "执行节点无法稳定连接 Git 远端，请检查网络和仓库地址。",
    "GIT_REMOTE_MISMATCH": "目录中的仓库地址与工作区绑定不一致。",
    "GIT_LFS_UNSUPPORTED": "仓库包含 Git LFS 文件，工作区创建暂不支持。",
    "GIT_SUBMODULE_UNSUPPORTED": "仓库包含 Git 子模块，工作区创建暂不支持。",
    "GIT_UNSAFE_SYMLINK": "仓库包含指向工作区之外或 Git 控制目录的符号链接。",
    "GIT_UNAVAILABLE": "执行节点无法启动 Git，请联系管理员检查节点环境。",
    "GIT_OPERATION_FAILED": "执行节点运行 Git 命令失败。",
    "WORKSPACE_PROVISION_FAILED": "工作区准备失败，请查看失败阶段或提供任务标识给管理员。",
}


def describe(error, *, stage=None, repository=None, branch=None) -> WorkspaceProvisionFailure:
    text = redact(str(error)).strip()
    code = getattr(error, "code", None)
    timeout = getattr(error, "timeout_seconds", None)
    operation_id = getattr(error, "operation_id", None)
    legacy = _LEGACY_RECEIPT.search(text)
    git_timeout = _GIT_TIMEOUT.search(text)
    if not code:
        if legacy:
            code, operation_id = "WORKSPACE_OPERATION_UNCONFIRMED", legacy[1]
        elif git_timeout:
            code, timeout = timeout_code(git_timeout[2] or ""), float(git_timeout[1])
        elif text.startswith(("Git command failed:", "Git 操作失败 (")):
            code = failure_code(text)
        elif isinstance(error, OSError):
            code = storage_failure_code(error)
        elif text == "Provision queue is busy. Please retry later.":
            code = "WORKSPACE_QUEUE_TIMEOUT"
        elif text == "Workspace repository is busy. Please retry later.":
            code = "WORKSPACE_REPO_LOCK_TIMEOUT"
        elif "project_path already exists" in text or "工作区目录已存在" in text:
            code = "WORKSPACE_PATH_CONFLICT"
        elif isinstance(error, ValueError) and (
            stage == "VALIDATING_INPUT" or getattr(error, "status_code", None) in {400, 422}
        ):
            code = "WORKSPACE_INVALID_REQUEST"
        else:
            code = "WORKSPACE_PROVISION_FAILED"
    message = _MESSAGES.get(code, _MESSAGES["WORKSPACE_PROVISION_FAILED"])
    if code == "WORKSPACE_INVALID_REQUEST" and text:
        message = text[:500]
    return WorkspaceProvisionFailure(
        code=code,
        stage=stage,
        repository=repository,
        branch=branch,
        operation_id=operation_id,
        timeout_seconds=timeout,
        message=message,
    )


def from_job(result, error_message: str | None, *, stage: str | None = None) -> WorkspaceProvisionFailure | None:
    result = result if isinstance(result, dict) else {}
    if isinstance(result.get("failure"), dict):
        try:
            return WorkspaceProvisionFailure.model_validate(result["failure"])
        except ValidationError:
            pass
    if not error_message:
        return None
    materialization = result.get("repository_materialization")
    materialization = materialization if isinstance(materialization, dict) else {}
    outcomes = materialization.get("repositories")
    repositories = [
        item
        for item in (outcomes if isinstance(outcomes, list) else [])
        if isinstance(item, dict) and item.get("state") != "READY"
    ]
    failed = repositories[0] if len(repositories) == 1 else {}
    subject = failed.get("repo_name")
    configured = result.get("repositories")
    branch = next(
        (
            row.get("branch_name")
            for row in (configured if isinstance(configured, list) else [])
            if subject and isinstance(row, dict) and row.get("repo_name") == subject
        ),
        None,
    )
    phase = "MATERIALIZE_REPOS" if materialization else stage if stage != "FAILED" else None
    issue = describe(error_message, stage=phase, repository=subject, branch=branch)
    if issue.code == "WORKSPACE_PROVISION_FAILED":
        return issue.model_copy(update={"message": redact(error_message)[:700]})
    return issue


def message_for_job(issue: WorkspaceProvisionFailure) -> str:
    subject = issue.repository or ""
    if subject and issue.branch:
        subject += f"（{issue.branch}）"
    duration = f"等待上限 {issue.timeout_seconds:g} 秒。" if issue.timeout_seconds is not None else ""
    action = "请继续此操作以查询或恢复本次仓库准备。" if issue.code in UNCONFIRMED else ""
    return (f"{subject}： " if subject else "") + issue.message + duration + action
