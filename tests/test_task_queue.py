import json
import unittest
from threading import Event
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
        self.redis.eval.return_value = 1
        self.queue._redis = self.redis

    def test_graceful_close_waits_for_workers_before_releasing_the_stream(self):
        with patch.object(self.queue, "_executor") as executor:
            self.queue.close(wait=True)
            self.assertTrue(self.queue._stop.is_set())
            executor.shutdown.assert_called_once_with(wait=True)

    def finished_entries(self):
        return [call.args[-3] for call in self.redis.eval.call_args_list if call.args[-2] == "finish"]

    def reclaimed_entries(self):
        envelope = {"message_id": "work", "attempt": 0, "payload": {"task_id": "work"}}
        self.redis.xautoclaim.return_value = ["0-0", [
            ("1-0", {"envelope": "{"}),
            ("2-0", {"envelope": json.dumps(envelope)}),
        ], []]

    def test_lease_is_renewed_while_the_handler_is_still_running(self):
        self.queue.lease_seconds = 1
        renewed = Event()
        renewals = []

        def redis_operation(_script, _keys, *arguments):
            if "renew" in arguments:
                renewals.append(arguments)
                if len(renewals) == 2:
                    renewed.set()
            return 1

        self.redis.eval.side_effect = redis_operation
        self.handler.side_effect = lambda _: renewed.wait(2)
        entry = {"envelope": json.dumps({"message_id": "work", "payload": {"task_id": "work"}})}

        self.queue._consume_redis_entries([("1-0", entry)], "worker")

        self.assertTrue(renewed.is_set())
        self.assertGreaterEqual(len(renewals), 2)

    def test_lost_owner_cannot_enqueue_a_retry_or_ack_the_message(self):
        owner_checks = []

        def redis_operation(_script, _keys, *arguments):
            owner_checks.append(arguments)
            return int("renew" in arguments)

        self.redis.eval.side_effect = redis_operation
        self.handler.side_effect = RuntimeError("transient error")
        entry = {"envelope": json.dumps({"message_id": "work", "payload": {"task_id": "work"}})}

        with self.assertLogs("evoagent.task_queue", level="WARNING"):
            self.queue._consume_redis_entries([("1-0", entry)], "worker")

        self.assertIn("finish", owner_checks[-1])
        self.assertIn(TaskQueue.STREAM, owner_checks[-1])
        self.redis.xadd.assert_not_called()
        self.redis.xack.assert_not_called()

    def test_reclaimed_invalid_envelope_enters_dlq_and_does_not_stop_batch(self):
        self.reclaimed_entries()

        self.queue._reclaim_stale("worker")

        self.handler.assert_called_once_with({"task_id": "work"})
        dlq_call = next(call for call in self.redis.eval.call_args_list if TaskQueue.DLQ in call.args)
        _, keys, _, destination, *_arguments, item = dlq_call.args
        self.assertEqual(2, keys)
        self.assertEqual(TaskQueue.DLQ, destination)
        self.assertEqual("1-0", json.loads(item)["message_id"])
        self.assertEqual(["1-0", "2-0"], self.finished_entries())

    def test_failed_dlq_write_is_logged_and_leaves_entry_pending(self):
        self.reclaimed_entries()

        def fail_dlq(_script, _keys, *arguments):
            if TaskQueue.DLQ in arguments:
                raise RedisConnectionError("simulated Redis write failure")
            return 1

        self.redis.eval.side_effect = fail_dlq

        with self.assertLogs("evoagent.task_queue", level="ERROR") as logs:
            self.queue._reclaim_stale("worker")

        self.assertIn("1-0", logs.output[0])
        self.handler.assert_called_once_with({"task_id": "work"})
        self.assertEqual(["1-0", "2-0"], self.finished_entries())
        self.redis.xack.assert_not_called()

    def test_reclaim_advances_the_redis_scan_cursor_even_without_entries(self):
        self.redis.xautoclaim.return_value = ["3-0", [], []]

        next_cursor = self.queue._reclaim_stale("worker", "2-0")

        self.assertEqual("3-0", next_cursor)
        self.assertEqual("2-0", self.redis.xautoclaim.call_args.kwargs["start_id"])
        self.assertEqual(1, self.redis.xautoclaim.call_args.kwargs["count"])
        self.handler.assert_not_called()

    def test_failed_dead_letter_callback_leaves_entry_available_for_recovery(self):
        self.reclaimed_entries()
        self.queue.on_dead_letter = Mock(side_effect=OSError("task store temporarily unavailable"))

        with self.assertLogs("evoagent.task_queue", level="ERROR"):
            self.queue._reclaim_stale("worker")

        self.queue.on_dead_letter.assert_called_once()
        self.assertEqual(["2-0"], self.finished_entries())
        self.assertFalse(any(TaskQueue.DLQ in call.args for call in self.redis.eval.call_args_list))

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
            self.queue._redis_worker("worker")

        self.redis.xautoclaim.assert_called_once()
        wait.assert_called_once_with(1)
        self.assertIn("Could not read from the Redis task stream", logs.output[-1])
        self.handler.assert_called_once_with({"task_id": "work"})
        self.assertEqual(["1-0", "2-0"], self.finished_entries())
