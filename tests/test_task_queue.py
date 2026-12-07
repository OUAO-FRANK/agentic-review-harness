import json
import unittest
from unittest.mock import Mock, patch

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

from evoagent.task_queue import TaskQueue


class RedisTaskQueueTests(unittest.TestCase):
    def setUp(self):
        self.handler = Mock()
        self.queue = TaskQueue(self.handler)
        self.addCleanup(self.queue.close)
        self.redis = Mock()
        self.queue._redis = self.redis

    def reclaimed_entries(self):
        envelope = {"message_id": "work", "attempt": 0, "payload": {"task_id": "work"}}
        self.redis.xautoclaim.return_value = ["0-0", [
            ("1-0", {"envelope": "{"}),
            ("2-0", {"envelope": json.dumps(envelope)}),
        ], []]

    def test_reclaimed_invalid_envelope_enters_dlq_and_does_not_stop_batch(self):
        self.reclaimed_entries()

        self.queue._reclaim_stale()

        self.handler.assert_called_once_with({"task_id": "work"})
        stream, fields = self.redis.xadd.call_args.args
        self.assertEqual(TaskQueue.DLQ, stream)
        self.assertEqual("1-0", json.loads(fields["envelope"])["message_id"])
        self.assertEqual(["1-0", "2-0"], [call.args[2] for call in self.redis.xack.call_args_list])

    def test_failed_dlq_write_is_logged_and_leaves_entry_pending(self):
        self.reclaimed_entries()
        self.redis.xadd.side_effect = OSError("simulated Redis write failure")

        with self.assertLogs("evoagent.task_queue", level="ERROR") as logs:
            self.queue._reclaim_stale()

        self.assertIn("1-0", logs.output[0])
        self.handler.assert_called_once_with({"task_id": "work"})
        self.redis.xack.assert_called_once_with(TaskQueue.STREAM, TaskQueue.GROUP, "2-0")

    def test_read_failure_retries_and_older_redis_still_delivers_new_entries(self):
        self.reclaimed_entries()
        entries = self.redis.xautoclaim.return_value[1]
        self.redis.xautoclaim.side_effect = ResponseError("unknown command 'XAUTOCLAIM'")
        self.redis.xreadgroup.side_effect = [
            RedisConnectionError("temporarily disconnected"), [(TaskQueue.STREAM, entries)],
        ]
        self.handler.side_effect = lambda _payload: self.queue._stop.set()

        with (
            patch.object(self.queue._stop, "wait") as wait,
            self.assertLogs("evoagent.task_queue", level="WARNING") as logs,
        ):
            self.queue._redis_worker()

        self.redis.xautoclaim.assert_called_once()
        wait.assert_called_once_with(1)
        self.assertIn("Could not read from the Redis task stream", logs.output[-1])
        self.handler.assert_called_once_with({"task_id": "work"})
        self.assertEqual(["1-0", "2-0"], [call.args[2] for call in self.redis.xack.call_args_list])
