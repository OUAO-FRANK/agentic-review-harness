"""Durable task delivery with ACK, leases, retry backoff and a dead-letter queue."""
import json
import logging
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Optional

log = logging.getLogger(__name__)


class PermanentTaskError(RuntimeError):
    """An error that must not be retried."""


class TaskQueue:
    STREAM = "evoagent:review:stream"
    DLQ = "evoagent:review:dlq"
    GROUP = "evoagent-workers"

    def __init__(
        self, handler: Callable[[Dict[str, Any]], None], workers: int = 2,
        redis_url: str = "", max_attempts: int = 3, lease_seconds: int = 60,
        on_dead_letter: Optional[Callable[[Dict[str, Any], str], None]] = None,
    ):
        self.handler = handler
        self.redis_url = redis_url
        self.max_attempts = max_attempts
        self.lease_seconds = lease_seconds
        self.on_dead_letter = on_dead_letter
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="evoagent-worker")
        self._redis = None
        self._memory_dlq = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.consumer = "%s-%s" % (socket.gethostname(), uuid.uuid4().hex[:8])
        if redis_url:
            try:
                import redis
            except ImportError as exc:
                raise RuntimeError("Redis mode requires: pip install redis") from exc
            self._redis = redis.Redis.from_url(redis_url, decode_responses=True)
            self._redis.ping()
            try:
                self._redis.xgroup_create(self.STREAM, self.GROUP, id="0", mkstream=True)
            except redis.ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
            for _ in range(workers):
                self._executor.submit(self._redis_worker)

    @property
    def backend(self) -> str:
        return "redis-streams" if self._redis else "memory-acked"

    def submit(self, payload: Dict[str, Any], message_id: str = "") -> str:
        envelope = {
            "message_id": message_id or str(payload.get("task_id") or uuid.uuid4()),
            "attempt": 0,
            "payload": payload,
            "submitted_at": time.time(),
        }
        if self._redis:
            self._redis.xadd(self.STREAM, {"envelope": json.dumps(envelope, ensure_ascii=False)})
        else:
            self._executor.submit(self._deliver, envelope)
        return envelope["message_id"]

    def _deliver(self, envelope: Dict[str, Any]) -> None:
        envelope["attempt"] += 1
        try:
            self.handler(envelope["payload"])
        except PermanentTaskError as exc:
            self._dead_letter(envelope, str(exc))
        except Exception as exc:
            if envelope["attempt"] >= self.max_attempts:
                self._dead_letter(envelope, str(exc))
            elif self._redis:
                self._redis.xadd(self.STREAM, {
                    "envelope": json.dumps(envelope, ensure_ascii=False)
                })
            else:
                delay = min(2 ** (envelope["attempt"] - 1), 10)
                timer = threading.Timer(delay, self._submit_memory, args=(envelope,))
                timer.daemon = True
                timer.start()

    def _submit_memory(self, envelope: Dict[str, Any]) -> None:
        if not self._stop.is_set():
            self._executor.submit(self._deliver, envelope)

    def _redis_worker(self) -> None:
        from redis.exceptions import RedisError, ResponseError

        can_reclaim = True
        while not self._stop.is_set():
            if can_reclaim:
                try:
                    self._reclaim_stale()
                except RedisError as exc:
                    if isinstance(exc, ResponseError) and "unknown command" in str(exc).lower():
                        can_reclaim = False
                        log.warning("Redis does not support XAUTOCLAIM; pending messages cannot be recovered")
                    else:
                        log.exception("Could not reclaim pending Redis messages")
            try:
                messages = self._redis.xreadgroup(
                    self.GROUP, self.consumer, {self.STREAM: ">"}, count=1, block=1000,
                )
            except RedisError:
                log.exception("Could not read from the Redis task stream")
                self._stop.wait(1)
                continue
            for _stream, entries in messages:
                self._consume_redis_entries(entries)

    def _reclaim_stale(self) -> None:
        result = self._redis.xautoclaim(
            self.STREAM, self.GROUP, self.consumer,
            min_idle_time=self.lease_seconds * 1000, start_id="0-0", count=10,
        )
        self._consume_redis_entries(result[1])

    def _consume_redis_entries(self, entries) -> None:
        for redis_id, fields in entries:
            try:
                self._deliver_redis_entry(redis_id, fields)
            except Exception:
                # A failed ACK, requeue, or dead-letter write leaves the entry pending.
                log.exception("Redis task entry %s remains pending", redis_id)

    def _deliver_redis_entry(self, redis_id: str, fields: dict) -> None:
        try:
            envelope = json.loads(fields["envelope"])
            if not isinstance(envelope, dict) or not isinstance(envelope.get("payload"), dict):
                raise TypeError("expected an envelope with an object payload")
            envelope["attempt"] = int(envelope.get("attempt", 0))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            invalid = {
                "message_id": redis_id, "attempt": self.max_attempts,
                "payload": {}, "submitted_at": time.time(),
            }
            self._dead_letter(invalid, "invalid queue envelope: %s" % exc)
        else:
            self._deliver(envelope)
        # ACK only after work completed or was safely requeued or dead-lettered.
        self._redis.xack(self.STREAM, self.GROUP, redis_id)

    def _dead_letter(self, envelope: Dict[str, Any], error: str) -> None:
        item = {**envelope, "error": error[:2000], "failed_at": time.time()}
        if self._redis:
            self._redis.xadd(self.DLQ, {"envelope": json.dumps(item, ensure_ascii=False)})
        else:
            with self._lock:
                self._memory_dlq.append(item)
        if self.on_dead_letter:
            self.on_dead_letter(envelope.get("payload") or {}, item["error"])

    def dead_letters(self, limit: int = 100) -> list:
        if self._redis:
            rows = self._redis.xrevrange(self.DLQ, count=max(1, min(limit, 500)))
            return [json.loads(fields["envelope"]) for _id, fields in rows]
        with self._lock:
            return list(reversed(self._memory_dlq[-limit:]))

    def replay_dead_letter(self, message_id: str) -> bool:
        for item in self.dead_letters(500):
            if item.get("message_id") == message_id:
                payload = item.get("payload") or {}
                self.submit(payload, message_id=message_id)
                return True
        return False

    def close(self) -> None:
        self._stop.set()
        self._executor.shutdown(wait=False)
