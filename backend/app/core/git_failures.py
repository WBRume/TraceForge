"""Classify Git diagnostics without exposing credentials or command arguments."""

import errno
import re

_NETWORK = re.compile(
    r"could not resolve (host|hostname|proxy)|failed to connect|connection (timed out|refused|reset)|"
    r"operation timed out|timed out waiting|early eof|remote end hung up|unable to access|"
    r"network is unreachable|ssl certificate problem|tls connection|rpc failed",
    re.IGNORECASE,
)
_AUTH = re.compile(
    r"authentication failed|could not read (username|password)|permission denied \(publickey|"
    r"requested url returned error:\s*(401|403)\b|access denied|authorization failed",
    re.IGNORECASE,
)
_REF = re.compile(
    r"couldn.t find remote ref|remote branch .+ not found|not a valid object name|needed a single revision|"
    r"not a valid refname|ambiguous argument",
    re.IGNORECASE,
)


def failure_code(detail: str) -> str:
    if "no space left on device" in detail.lower() or "disk quota exceeded" in detail.lower():
        return "WORKSPACE_DISK_FULL"
    if _REF.search(detail):
        return "GIT_REF_NOT_FOUND"
    if _AUTH.search(detail):
        return "GIT_AUTH_FAILED"
    if re.search(r"repository .+ not found|repository not found|returned error:\s*404\b", detail, re.IGNORECASE):
        return "GIT_REPOSITORY_NOT_FOUND"
    if _NETWORK.search(detail):
        return "GIT_REMOTE_UNREACHABLE"
    if re.search(r"read-only file system|permission denied|access is denied", detail, re.IGNORECASE):
        return "WORKSPACE_STORAGE_ACCESS"
    return "GIT_OPERATION_FAILED"


def redact(detail: str) -> str:
    detail = re.sub(r"((?:https?|ssh|git)://)[^/\s'\"]+@", r"\1", detail, flags=re.IGNORECASE)
    detail = re.sub(r"((?:https?|ssh|git)://[^\s'\"?#]+)[?#][^\s'\"]*", r"\1", detail, flags=re.IGNORECASE)
    detail = re.sub(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 [redacted]", detail, flags=re.IGNORECASE)
    detail = re.sub(
        r"\b((?:access[_-]?)?token|password|passwd|private[_-]token|api[_-]key)\s*[:=]\s*[^\s;,]+",
        r"\1=[redacted]",
        detail,
        flags=re.IGNORECASE,
    )
    return re.sub(r"\b(?:gh[pousr]_\w{12,}|github_pat_\w{12,}|glpat-[\w-]{12,})\b", "[redacted]", detail)


def timeout_code(command: str, *, idle: bool = False) -> str:
    if command == "reset":
        command = "checkout"
    operation = command.upper() if command in {"clone", "fetch", "checkout"} else "OPERATION"
    return f"GIT_{operation}_{'IDLE_' if idle else ''}TIMEOUT"


def storage_failure_code(error: OSError) -> str:
    if error.errno in {errno.ENOSPC, errno.EDQUOT}:
        return "WORKSPACE_DISK_FULL"
    if isinstance(error, PermissionError) or error.errno == errno.EROFS:
        return "WORKSPACE_STORAGE_ACCESS"
    return "WORKSPACE_STORAGE_FAILED"
