"""Short-lived control requests for long-running workspace preparation."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event, Lock

from fastapi import HTTPException

from app.config import settings
from app.core import git_progress, workspace_output
from app.domains.task.services.git_worktree_service import GitWorktreeError

from .layout import read_json, write_json

OPERATIONS = {"workspace.create", "workspace.prepare_batch"}


class PreparationInterrupted(RuntimeError):
    """The node is shutting down. A new node process may resume this operation."""


def output_key(operation_id: str) -> str:
    return f"node:{operation_id}"


def receipt_path(host, identifier: str):
    return host.layout.scoped("receipts", host.layout.root / "receipts" / f"{identifier}.json")


def cancellation_path(host, identifier: str):
    return host.layout.scoped("receipts", host.layout.root / "receipts" / f"{identifier}.cancel.json")


def receipt_status(receipt: dict) -> dict:
    if "result" in receipt:
        return {"status": "COMPLETED", "result": receipt["result"]}
    if "failure" in receipt:
        return {"status": "FAILED", "failure": receipt["failure"]}
    return {"status": "CANCELLED" if receipt.get("cancelled") else "PENDING"}


@dataclass
class _Preparation:
    digest: str
    repository: tuple[int, int, str, str] | None = None
    future: Future | None = None


class ProvisionOperations:
    def __init__(self, host, execute):
        self.host = host
        self.execute = execute
        workers = max(1, settings.PROVISION_QUEUE_MAX_CONCURRENT)
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="workspace-preparation")
        self.limit = workers * 4
        self.active: dict[str, _Preparation] = {}
        self.lock = Lock()
        self.closing = Event()

    def start(self, operation, digest: str) -> dict:
        identifier = str(operation.operation_id)
        if operation.name not in OPERATIONS or operation.node_id != self.host.node_id:
            raise HTTPException(422, "工作区准备操作或执行节点无效。")
        with self.lock:
            receipt = read_json(receipt_path(self.host, identifier), {})
            active = self.active.get(identifier)
            known = active.digest if active else receipt.get("digest")
            if known and known != digest:
                raise HTTPException(409, "操作 UUID 已用于其他工作区请求。")
            state = receipt_status(receipt)
            if state["status"] == "PENDING" and not active:
                if self.closing.is_set() or len(self.active) >= self.limit:
                    raise HTTPException(503, "工作区执行节点的准备队列已满。")
                active = _Preparation(digest)
                self.active[identifier] = active
                active.future = self.pool.submit(self._run, operation, active)
        return state

    def _run(self, operation, active: _Preparation) -> None:
        identifier = str(operation.operation_id)
        marker = cancellation_path(self.host, identifier)

        def cancel_check():
            if self.closing.is_set():
                raise PreparationInterrupted
            return marker.exists()

        def repository(index, total, name, ref):
            active.repository = (index, total, name, ref)

        activity = git_progress.GitProgress(output_key(identifier), cancel_check, on_repository=repository)
        try:
            with git_progress.observe(activity):
                self.execute(self.host, operation)
        except PreparationInterrupted:
            pass
        except HTTPException:
            # The receipt carries the typed terminal result for the API worker.
            pass
        finally:
            with self.lock:
                self.active.pop(identifier, None)

    def status(self, identifier: str) -> dict:
        with self.lock:
            running = self.active.get(identifier)
            receipt = read_json(receipt_path(self.host, identifier), {})
            state = receipt_status(receipt)
            if running:
                return {"status": "ACTIVE", "repository": running.repository}
        if state["status"] == "PENDING" and cancellation_path(self.host, identifier).exists():
            return self._stopped(identifier)
        return state

    def stop(self, identifier: str) -> dict:
        with self.lock:
            receipt = read_json(receipt_path(self.host, identifier), {})
            state = receipt_status(receipt)
            if state["status"] != "PENDING":
                return state
            marker = cancellation_path(self.host, identifier)
            if not marker.exists():
                write_json(marker, {"stop": True})
            if active := self.active.get(identifier):
                if not active.future or not active.future.cancel():
                    return {"status": "ACTIVE"}
                self.active.pop(identifier)
        return self._stopped(identifier)

    def _stopped(self, identifier: str) -> dict:
        # An unfinished receipt can survive a process restart. A continuation
        # will see the marker before doing any additional work.
        try:
            with self.host.layout.operation_lock(identifier, timeout=0):
                return {"status": "CANCELLED"}
        except GitWorktreeError as exc:
            if exc.code != "WORKSPACE_RESOURCE_BUSY":
                raise
            return {"status": "ACTIVE"}

    def output(self, identifier: str) -> dict | None:
        return workspace_output.load(output_key(identifier))

    def close(self) -> None:
        self.closing.set()
        self.pool.shutdown(wait=True, cancel_futures=True)
