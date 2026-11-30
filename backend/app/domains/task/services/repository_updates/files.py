"""File operations shared by the API's legacy worktrees and WorkspaceHost."""

import shutil
from contextlib import nullcontext
from pathlib import Path

from . import git
from .git import UpdateError


def file_detail(root: Path, repo: dict, path: str) -> dict:
    file = next((item for item in git.file_list(root, repo) if item["path"] == path), None)
    if not file:
        raise UpdateError("文件不在本次变更中。")
    versions = git.read_versions(root, file["versions"])
    if file["conflict"]:
        candidate = git.safe_file(root, path)
        if candidate.is_file() and not candidate.is_symlink() and candidate.stat().st_size <= 2 * 1024 * 1024:
            try:
                text = candidate.read_bytes().decode("utf-8")
                if "\0" not in text:
                    versions["result"] = {"exists": True, "text": text, "binary": False, "mode": "100644"}
            except UnicodeDecodeError:
                pass
    return {**file, "versions": versions}


def finish(original: Path, root: Path, repo: dict, *, lock_repo=nullcontext) -> str:
    candidate = git.finish_candidate(root, repo, lock_repo=lock_repo)
    before = git.entries(root, repo["task_commit"])
    after = git.entries(root, candidate)
    for path in after.keys() - before.keys():
        destination = git.safe_file(original, path)
        obstructed = any(
            p.is_file() or p.is_symlink() for p in destination.parents if p != original and p.is_relative_to(original)
        )
        if destination.exists() or destination.is_symlink() or obstructed:
            raise UpdateError(f"远端新增文件与任务目录中的未纳管文件重名：{repo['name']}/{path}")
    return candidate


def create_adaptation(source: Path, destination: Path, target: str) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    git.git(source, "clone", "--no-hardlinks", "--no-checkout", "--", str(source), str(destination))
    git.git(destination, "config", "core.longpaths", "true")
    git.git(
        destination,
        "fetch",
        "--no-tags",
        str(source),
        "+refs/traceforge/task:refs/traceforge/task",
        "+refs/traceforge/base:refs/traceforge/base",
    )
    git.git(destination, "checkout", "--detach", target)


def validate_adaptation(candidate: Path, repo: dict) -> None:
    if git.git(candidate, "rev-parse", git.candidate_ref(repo, "task")) != repo["task_commit"]:
        raise UpdateError("适配过程修改了原成果引用，请重新检查。")
    if git.conflicts(candidate):
        raise UpdateError("Agent 适配仍有未解决的 Git 冲突。")
    git.git(candidate, "add", "-A", "--", ".")
    checked = git.command(
        candidate,
        "-c",
        "core.whitespace=-blank-at-eol,-blank-at-eof,-space-before-tab",
        "diff",
        "--cached",
        "--check",
        repo["target"],
        allowed=(0, 2),
    )
    if checked.returncode:
        raise UpdateError("Agent 适配结果仍有冲突标记，未应用到任务代码。", "CONFLICTS_REMAIN")


def execute(action: str, original: Path, root: Path, repo: dict, options: dict, *, lock_repo=nullcontext):
    if action == "prepare":
        if root.exists() and options.get("retry"):
            shutil.rmtree(root)
        return git.prepare(
            original,
            root,
            url=repo["url"],
            branch=repo["branch"],
            baseline=repo["baseline"],
            ref_type=repo.get("ref_type") or "BRANCH",
        )
    if action == "compare":
        return (
            git.git(original, "rev-parse", "HEAD") == repo["source_head"] and git.tree(original) == repo["source_tree"]
        )
    if action == "list":
        return git.file_list(root, repo)
    if action == "detail":
        return file_detail(root, repo, options["path"])
    if action == "resolve":
        git.resolve(root, repo, options["path"], options["choice"], options.get("text"))
        return repo
    if action == "conflicts":
        return bool(git.conflicts(root))
    if action == "finish":
        return finish(original, root, repo, lock_repo=lock_repo)
    if action == "install":
        git.install(original, root, repo, repo["candidate"], lock_repo=lock_repo)
        return None
    raise UpdateError("无效的代码更新操作。")
