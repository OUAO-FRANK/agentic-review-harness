"""Exercise real Redis and PostgreSQL with a loopback-only review receiver."""
import argparse
import json
import math
import multiprocessing
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from uuid import uuid4

from evoagent.harness import ReviewHarness
from evoagent.postgres_store import PostgresTaskStore
from evoagent.publication_outbox import PublicationWorker
from evoagent.reviewer import LocalRuleReviewer
from evoagent.task_queue import TaskQueue

DIFF = "--- a/demo.py\n+++ b/demo.py\n@@ -1 +1,3 @@\n-old\n+try:\n+    refresh()\n+except Exception: pass\n"
REPOSITORY = "benchmark/demo"
CRASH_CODE = 73


def delivery_metrics(starts, receipts):
    if not starts or starts.keys() != receipts.keys():
        raise ValueError("missing or unexpected publication")
    times = []
    for number, start in starts.items():
        arrivals = receipts[number]
        if len(arrivals) != 1 or arrivals[0] < start:
            raise ValueError(f"invalid delivery for PR {number}")
        times.append((arrivals[0] - start) / 1e6)
    times.sort()
    return {"published": len(times), **{
        f"p{p}_ms": round(times[math.ceil(len(times) * p / 100) - 1], 2) for p in (50, 95, 99)
    }, "max_ms": round(times[-1], 2)}


class Receiver(BaseHTTPRequestHandler):
    """Keep every POST including duplicates, even if the sender exits before recording success."""

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.receipts.setdefault(int(self.path[1:]), []).append((time.perf_counter_ns(), payload))
        self.send_response(201)
        self.end_headers()

    def do_GET(self):
        rows = self.server.receipts.get(int(self.path[1:]), [])
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps([row[1] for row in rows]).encode())

    def log_message(self, *args):
        pass


class LoopbackReviews:
    def __init__(self, port, crash=False):
        self.base = f"http://127.0.0.1:{port}/"
        self.crash = crash

    def get_pull_request(self, repository, number):
        return {
            "number": number, "state": "open", "draft": False, "user": {"type": "User"},
            "author_association": "OWNER",
            "base": {"sha": "a" * 40, "ref": "main", "repo": {"full_name": repository}},
            "head": {"sha": "b" * 40, "repo": {"full_name": repository}},
        }

    def fetch_diff(self, url):
        return DIFF

    def list_review_comments(self, repository, number):
        return [comment for row in self.list_reviews(repository, number) for comment in row["comments"]]

    def list_reviews(self, repository, number):
        with urlopen(self.base + str(number), timeout=5) as response:
            return json.load(response)

    def create_review(self, repository, number, payload):
        request = Request(self.base + str(number), data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=5) as response:
            response.read()
        if self.crash:
            # Only the dedicated child exits, after the receiver commits but before either ACK.
            os._exit(CRASH_CODE)


def isolated_queue(namespace, handler, workers, lease):
    class PilotQueue(TaskQueue):
        STREAM = namespace + ":reviews"
        DLQ = namespace + ":dead"

    return PilotQueue(handler, workers, os.environ["DIFFLEDGER_TEST_REDIS_URL"], lease_seconds=lease)


def execute(store, number, model=None, agentic=False):
    reviewer = LocalRuleReviewer()
    if model:
        from diffledger.evaluation.benchmark import SingleModelReviewer
        from evoagent.agentic_core import AgenticReviewer
        from scripts.benchmark_public_reviews import LocalChat

        client = LocalChat(model)
        if agentic:
            reviewer = AgenticReviewer(store, client, default_token_budget=8000, default_time_budget=120)
        else:
            reviewer = SingleModelReviewer("single-llm", client, 1200, 180)
    report = ReviewHarness(store, reviewer, node_retries=0, timeout_seconds=480).run(
        str(number), REPOSITORY, number, store.get_task_payload(str(number)),
        publication={"installation_id": None},
    )
    if agentic and not report.execution.get("llm_calls"):
        raise RuntimeError("missing agent execution evidence")


def crash_after_receipt(dsn, namespace, port):
    store = PostgresTaskStore(dsn)
    client = LoopbackReviews(port, crash=True)
    sender = PublicationWorker(store, lambda _: client, lease_seconds=2)

    def handle(payload):
        execute(store, payload["number"])
        sender.run_one()

    queue = isolated_queue(namespace, handle, 1, 2)
    queue.submit({"number": 1, "task_id": "1"})
    time.sleep(30)
    raise TimeoutError("the child did not reach the receipt boundary")


def wait_until(predicate, deadline):
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.05)
    raise TimeoutError("delivery did not converge before the deadline")


def measure_batch(store, stream, dsn, namespace, config, receiver):
    count, workers = config.count, config.workers
    model, timeout, agentic = config.model, config.timeout, config.agentic
    for number in range(1, count + 2):
        store.create(str(number), REPOSITORY, number, {}, diff=DIFF)
    port = receiver.server_port
    child = multiprocessing.get_context("spawn").Process(
        target=crash_after_receipt, args=(dsn, namespace, port), daemon=True,
    )
    child.start()
    child.join(45)
    if child.is_alive():
        child.terminate()
        child.join()
    if child.exitcode != CRASH_CODE or store.publications.get("1")["status"] != "SENDING":
        raise RuntimeError("failed to establish the post-write crash window")
    if stream.xpending(namespace + ":reviews", TaskQueue.GROUP)["pending"] != 1:
        raise RuntimeError("expected one unacknowledged delivery before restart")

    started = time.monotonic()
    redelivered = threading.Event()

    def handle(payload):
        number = payload["number"]
        execute(store, number, model if number != 1 else None, agentic and number != 1)
        if number == 1:
            redelivered.set()

    queue = isolated_queue(namespace, handle, workers, 3)
    remote = LoopbackReviews(port)
    publisher = PublicationWorker(store, lambda _: remote, lease_seconds=5)
    publisher.start(workers)
    try:
        def settled():
            group = stream.xinfo_groups(queue.STREAM)[0]
            if queue.dead_letters():
                raise RuntimeError("dead letter in benchmark")
            return group["pending"] == 0 and group["lag"] == 0

        wait_until(lambda: redelivered.is_set() and settled()
                   and store.publications.get("1")["status"] == "PUBLISHED", started + timeout)
        recovered_ms = round((time.monotonic() - started) * 1000, 2)
        if len(receiver.receipts.get(1, [])) != 1:
            raise RuntimeError("the interrupted review was lost or duplicated")

        def submit(number):
            before = time.perf_counter_ns()
            queue.submit({"number": number, "task_id": str(number)})
            return number, before

        batch_start = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers) as producers:
            starts = dict(producers.map(submit, range(2, count + 2)))

        def published():
            if not settled():
                return False
            with store._connect() as conn:
                row = conn.execute(
                    "SELECT count(*) AS total FROM publication_outbox WHERE status='PUBLISHED'"
                ).fetchone()
                return row["total"] == count + 1

        wait_until(published, batch_start + timeout)
        if len(receiver.receipts[1]) != 1:
            raise RuntimeError("unexpected repeat after recovery")
        receipts = {n: [stamp for stamp, _ in rows] for n, rows in receiver.receipts.items() if n != 1}
        metrics = delivery_metrics(starts, receipts)
        return {
            "backend": "postgresql+redis-streams", "endpoint": "loopback-review-post",
            "arm": "agentic" if agentic else "single" if model else "rules",
            "reviewer": model or "local-rules", "workers_per_stage": workers,
            "restart": {"redelivered": True, "published": 1, "recovery_ms": recovered_ms},
            "steady_batch": metrics, "pending": 0, "dead_letters": 0,
        }
    finally:
        queue.close(wait=True)
        publisher.close(wait=True)


def main():
    import psycopg
    import redis
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--agentic", action="store_true")
    parser.add_argument("--model", help="Use an installed local Ollama model for the timed batch")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.agentic and not args.model:
        parser.error("--agentic requires an installed local model")
    if min(args.workers, args.count, args.timeout) < 1:
        parser.error("count, workers and timeout must be positive")
    dsn = os.environ["DIFFLEDGER_TEST_POSTGRES_DSN"]
    namespace = "diffledger_bench_" + uuid4().hex
    with ExitStack() as stack:
        admin = stack.enter_context(psycopg.connect(dsn, autocommit=True))
        schema = sql.Identifier(namespace)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        stack.callback(admin.execute, sql.SQL("DROP SCHEMA {} CASCADE").format(schema))
        isolated = make_conninfo(dsn, options=f"-csearch_path={namespace}")
        stream = stack.enter_context(redis.Redis.from_url(os.environ["DIFFLEDGER_TEST_REDIS_URL"]))
        stack.callback(stream.delete, namespace + ":reviews", namespace + ":dead")
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Receiver))
        server.receipts = {}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        store = PostgresTaskStore(isolated)
        stack.callback(store.close)
        report = measure_batch(store, stream, isolated, namespace, args, server)
        report["postgres"] = admin.info.server_version
        report["redis"] = stream.info("server")["redis_version"]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
