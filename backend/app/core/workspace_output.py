"""Bounded, expiring Git output, independent of durable job events."""

import json
import time
from collections import OrderedDict
from threading import Lock

from redis.exceptions import RedisError

from app.core.redis_client import get_sync_redis_cache_client

OUTPUT_TTL = 24 * 60 * 60
OUTPUT_LINES = 160
_MAX_STREAMS = 128
_memory: OrderedDict[str, tuple[float, dict]] = OrderedDict()
_lock = Lock()
_redis_retry_at = 0.0


def _redis() -> bool:
    return time.monotonic() >= _redis_retry_at


def _defer_redis() -> None:
    global _redis_retry_at
    _redis_retry_at = time.monotonic() + 15


def store(key: str, snapshot: dict) -> None:
    key = f"workspace:git-output:{key}"
    with _lock:
        _memory[key] = (time.monotonic() + OUTPUT_TTL, snapshot)
        _memory.move_to_end(key)
        while len(_memory) > _MAX_STREAMS:
            _memory.popitem(last=False)
    if _redis():
        try:
            get_sync_redis_cache_client().set(key, json.dumps(snapshot, ensure_ascii=False), ex=OUTPUT_TTL)
        except (RedisError, ValueError):
            _defer_redis()


def load(key: str) -> dict | None:
    key = f"workspace:git-output:{key}"
    if _redis():
        try:
            value = get_sync_redis_cache_client().get(key)
            if value is not None:
                remote = json.loads(value)
                if (
                    isinstance(remote, dict)
                    and isinstance(remote.get("revision"), str)
                    and isinstance(remote.get("lines"), list)
                ):
                    with _lock:
                        local = _memory.get(key)
                    if not local or local[0] <= time.monotonic() or remote["revision"] >= local[1]["revision"]:
                        return remote
        except (KeyError, RedisError, ValueError):
            _defer_redis()
    with _lock:
        local = _memory.get(key)
        if local and local[0] > time.monotonic():
            return local[1]
        _memory.pop(key, None)
    return None
