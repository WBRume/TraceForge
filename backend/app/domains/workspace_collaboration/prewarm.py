"""Warm the optional review baseline after provisioning commits readiness."""

from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

from loguru import logger
from sqlalchemy import select

from app.domains.task.models.task import SddTask, TaskStatus

_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review-prewarm")
_pending = BoundedSemaphore(8)


def _warm(task_id: str) -> None:
    from app.database import SessionLocal

    from . import content, review, service

    try:
        with SessionLocal() as db:
            task = db.get(SddTask, task_id)
            if task is None or task.status != TaskStatus.INITIALIZED or not service.has_repository_bindings(db, task):
                return
            repositories = service.repository_metadata(db, task)
            key = review.baseline_key(repositories)
            if review.saved_baseline(db, task_id, key) is not None:
                return
            store = content.ObjectStore(task)
            db.expunge(task)
        # Pack and hash without taking the task row lock. A foreground writer
        # can enter while the immutable commit is warming.
        inventory = review.build_baseline(task, store, repositories)
        with SessionLocal.begin() as db:
            task = db.scalar(select(SddTask).where(SddTask.id == task_id).with_for_update(skip_locked=True))
            if (
                task
                and review.baseline_key(service.repository_metadata(db, task)) == key
                and not review.saved_baseline(db, task_id, key)
            ):
                review.publish_baseline(db, task, key, inventory)
    except Exception as exc:
        logger.warning("Review prewarm failed: task={} error={}", task_id, type(exc).__name__)
    finally:
        _pending.release()


def schedule(task_id: str) -> None:
    if _pending.acquire(blocking=False):
        try:
            _worker.submit(_warm, task_id)
        except RuntimeError:
            _pending.release()
