"""Durable task delivery with ACK, leases, retry backoff and a dead-letter queue."""
import json
import logging
import socket
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

log = logging.getLogger(__name__)

# Check the current owner and mutate the entry in one Redis operation.
_OWNED_ENTRY = """
local stream, group, consumer, id = KEYS[1], ARGV[1], ARGV[2], ARGV[3]
local pending = redis.call('XPENDING', stream, group, id, id, 1)
if #pending == 0 or pending[1][2] ~= consumer then return 0 end
if ARGV[4] == 'renew' then
    return #redis.call('XCLAIM', stream, group, consumer, 0, id, 'JUSTID')
end
if #KEYS == 2 then
    redis.call('XADD', KEYS[2], '*', 'envelope', ARGV[5])
end
return redis.call('XACK', stream, group, id)
"""


class PermanentTaskError(RuntimeError):
    """An error that must not be retried."""


class TaskQueue:
    STREAM = "evoagent:review:stream"
    DLQ = "evoagent:review:dlq"
    GROUP = "evoagent-workers"

    def __init__(
        self, handler: Callable[[dict[str, Any]], None], workers: int = 2,
        redis_url: str = "", max_attempts: int = 3, lease_seconds: int = 60,
        on_dead_letter: Callable[[dict[str, Any], str], None] | None = None, *, start_workers=True,
    ):
        if lease_seconds <= 0:
            raise ValueError("queue lease must be positive")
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
        self.consumer = f"{socket.gethostname()}-{uuid.uuid4().hex}"
        if redis_url:
            try:
                import redis
            except ImportError as exc:
                raise RuntimeError("Redis mode requires: pip install redis") from exc
            self._redis = redis.Redis.from_url(
                redis_url, decode_responses=True, socket_timeout=5, socket_connect_timeout=5,
            )
            self._redis.ping()
            try:
                self._redis.xgroup_create(self.STREAM, self.GROUP, id="0", mkstream=True)
            except redis.ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
        self._worker_count = workers
        self._started = False
        if start_workers:
            self.start()

    def start(self):
        if self._redis and not self._started:
            self._started = True
            for index in range(self._worker_count):
                self._executor.submit(self._redis_worker, f"{self.consumer}-{index}")

    @property
    def backend(self) -> str:
        return "redis-streams" if self._redis else "memory-acked"

    def probe(self):
        if self._stop.is_set():
            raise RuntimeError("Queue shutting down")
        if self._redis is not None:
            self._redis.ping()

    def submit(self, payload: dict[str, Any], message_id: str = "") -> str:
        envelope = {
            "message_id": message_id or str(payload.get("task_id") or uuid.uuid4()),
            # A new notification after lease expiry continues the same execution.
            "attempt": payload.get("execution_attempts", 0),
            "payload": payload,
            "submitted_at": time.time(),
        }
        if self._redis:
            self._redis.xadd(self.STREAM, {"envelope": json.dumps(envelope, ensure_ascii=False)})
        else:
            self._executor.submit(self._deliver, envelope)
        return envelope["message_id"]

    def _run_handler(self, envelope: dict[str, Any]) -> tuple[str | None, bool]:
        envelope["attempt"] += 1
        try:
            self.handler(envelope["payload"])
        except PermanentTaskError as exc:
            return str(exc), False
        except Exception as exc:  # noqa: BLE001 - handlers can fail with application exceptions
            return str(exc), envelope["attempt"] < self.max_attempts
        return None, False

    def _deliver(self, envelope: dict[str, Any]) -> None:
        error, retry = self._run_handler(envelope)
        if retry:
            delay = min(2 ** (envelope["attempt"] - 1), 10)
            timer = threading.Timer(delay, self._submit_memory, args=(envelope,))
            timer.daemon = True
            timer.start()
        elif error is not None:
            item = self._dead_letter_record(envelope, error)
            with self._lock:
                self._memory_dlq.append(item)
            self._notify_dead_letter(item)

    def _submit_memory(self, envelope: dict[str, Any]) -> None:
        if not self._stop.is_set():
            self._executor.submit(self._deliver, envelope)

    def _redis_worker(self, consumer: str) -> None:
        from redis.exceptions import RedisError, ResponseError

        can_reclaim = True
        cursor = "0-0"
        while not self._stop.is_set():
            if can_reclaim:
                try:
                    cursor = self._reclaim_stale(consumer, cursor)
                except RedisError as exc:
                    if isinstance(exc, ResponseError) and "unknown command" in str(exc).lower():
                        can_reclaim = False
                        log.warning("Redis does not support XAUTOCLAIM; pending messages cannot be recovered")
                    else:
                        log.exception("Could not reclaim pending Redis messages")
            try:
                messages = self._redis.xreadgroup(
                    self.GROUP, consumer, {self.STREAM: ">"}, count=1, block=1000,
                )
            except RedisError:
                log.exception("Could not read from the Redis task stream")
                self._stop.wait(1)
                continue
            for _stream, entries in messages:
                self._consume_redis_entries(entries, consumer)

    def _reclaim_stale(self, consumer: str, cursor: str = "0-0") -> str:
        result = self._redis.xautoclaim(
            self.STREAM, self.GROUP, consumer,
            min_idle_time=self.lease_seconds * 1000, start_id=cursor, count=1,
        )
        self._consume_redis_entries(result[1], consumer)
        return result[0]

    def _consume_redis_entries(self, entries, consumer: str) -> None:
        for redis_id, fields in entries:
            try:
                self._deliver_redis_entry(redis_id, fields, consumer)
            except Exception:
                log.exception("Could not process Redis task entry %s", redis_id)

    def _deliver_redis_entry(self, redis_id: str, fields: dict, consumer: str) -> None:
        if not self._renew_lease(redis_id, consumer):
            return
        finished = threading.Event()
        renewer = threading.Thread(
            target=self._renew_while_running, args=(redis_id, consumer, finished), daemon=True,
        )
        renewer.start()
        try:
            self._process_owned_redis_entry(redis_id, fields, consumer)
        finally:
            finished.set()

    def _process_owned_redis_entry(self, redis_id: str, fields: dict, consumer: str) -> None:
        try:
            envelope = json.loads(fields["envelope"])
            if not isinstance(envelope, dict) or not isinstance(envelope.get("payload"), dict):
                raise TypeError("expected an envelope with an object payload")
            envelope["attempt"] = int(envelope.get("attempt", 0))
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            envelope = {
                "message_id": redis_id, "attempt": self.max_attempts,
                "payload": {}, "submitted_at": time.time(),
            }
            error, retry = f"invalid queue envelope: {exc}", False
        else:
            error, retry = self._run_handler(envelope)
        self._finish_redis_entry(redis_id, consumer, envelope, error, retry)

    def _renew_lease(self, redis_id: str, consumer: str) -> bool:
        return bool(self._redis.eval(_OWNED_ENTRY, 1, self.STREAM, self.GROUP, consumer, redis_id, "renew"))

    def _renew_while_running(self, redis_id: str, consumer: str, finished: threading.Event) -> None:
        from redis.exceptions import RedisError

        while not finished.wait(self.lease_seconds / 3):
            try:
                if not self._renew_lease(redis_id, consumer):
                    return
            except RedisError:
                log.exception("Could not renew lease for Redis task entry %s", redis_id)

    def _finish_redis_entry(
        self, redis_id: str, consumer: str, envelope: dict, error: str | None, retry: bool,
    ) -> None:
        dead_letter = error is not None and not retry
        item = self._dead_letter_record(envelope, error) if dead_letter else envelope
        if dead_letter and self.on_dead_letter:
            # A failed task-state update must leave the message available for recovery.
            if not self._renew_lease(redis_id, consumer):
                return
            self._notify_dead_letter(item)
        keys = [self.STREAM]
        if retry or dead_letter:
            keys.append(self.DLQ if dead_letter else self.STREAM)
        acknowledged = self._redis.eval(
            _OWNED_ENTRY, len(keys), *keys, self.GROUP, consumer, redis_id, "finish",
            json.dumps(item, ensure_ascii=False) if len(keys) == 2 else "",
        )
        if not acknowledged:
            log.warning("Redis task entry %s is no longer owned by %s", redis_id, consumer)

    @staticmethod
    def _dead_letter_record(envelope: dict, error: str) -> dict:
        return {**envelope, "error": error[:2000], "failed_at": time.time()}

    def _notify_dead_letter(self, item: dict) -> None:
        if self.on_dead_letter:
            self.on_dead_letter(item.get("payload") or {}, item["error"])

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

    def close(self, *, wait: bool = False) -> None:
        self._stop.set()
        self._executor.shutdown(wait=wait)
        if self._redis is not None and wait:
            self._redis.close()
