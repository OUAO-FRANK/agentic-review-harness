"""Deliver committed reviews and reconcile writes with an unknown outcome."""

import logging
import threading
import time
from urllib.error import HTTPError

from .publication import prepare_review, publication_markers


log = logging.getLogger(__name__)
_RECONCILE_DELAY = 30


class PublicationWorker:
    def __init__(self, store, client_for_installation, *, clock=time.time,
                 lease_seconds=60, max_attempts=3, may_publish=None):
        self.store = store
        self.outbox = store.publications
        self.client_for_installation = client_for_installation
        self.clock = clock
        self.may_publish = may_publish
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self._stop = threading.Event()
        self._threads = []
        self.updates = None
        self._updates_turn = False

    def start(self, workers=1):
        for number in range(workers):
            thread = threading.Thread(
                target=self._run, name="github-publication-%d" % (number + 1), daemon=True,
            )
            self._threads.append(thread)
            thread.start()

    def close(self, *, wait=False):
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=None if wait else 1)

    def _run(self):
        while not self._stop.is_set():
            try:
                if self.run_one():
                    continue
            except Exception:
                log.exception("GitHub publication worker could not access the outbox")
            self._stop.wait(1)

    def run_one(self):
        if self.updates and self._updates_turn:
            self._updates_turn = False
            if self.updates.run_one(self.clock, self.lease_seconds, self.max_attempts):
                return True
        job = self.outbox.claim(self.clock(), self.lease_seconds)
        if job is None:
            return self.updates.run_one(self.clock, self.lease_seconds, self.max_attempts) if self.updates else False
        self._updates_turn = True
        if job["status"] == "SENDING":
            self._reconcile(job)
        else:
            self._deliver(job)
        return True

    def _deliver(self, job):
        repository, number = job["repository"], job["pull_request"]
        task_id = job["task_id"]
        try:
            task = self.store.get(task_id)
            diff = self.store.get_task_payload(task_id)
            if not task or not task.get("report") or diff is None:
                self.outbox.finish(job, "FAILED", error="Review report or diff is missing")
                return
            if self.may_publish and not self.may_publish(task):
                self.outbox.finish(job, "SKIPPED", error="Repository policy no longer allows publication")
                return
            client = self.client_for_installation(job["installation_id"])
            confirmed = self.outbox.confirmed_markers(repository, number, task["tenant_id"])
            payload = prepare_review(client, repository, number, task["report"], diff, confirmed,
                                     webhook_revision=task["input"].get("github_revision"))
        except Exception as exc:
            self._retry(job, "Preparing GitHub review: " + type(exc).__name__)
            return
        if payload is None:
            self.outbox.finish(job, "SKIPPED")
            return
        markers = publication_markers(payload)
        payload.pop("summary_findings")
        if self.outbox.uncertain(repository, number, payload["commit_id"], task["tenant_id"]):
            self.outbox.finish(job, "SKIPPED", error="An earlier review for this commit has no receipt")
            return
        if set(markers) <= confirmed:
            self.outbox.finish(job, "SKIPPED")
            return
        receipt = "<!-- diffledger-publication:%s -->" % job["owner"]
        payload["body"] = receipt + "\n" + payload["body"]
        for comment in payload["comments"]:
            comment["body"] += f"\n\n<!-- diffledger-run:{task_id} -->"
        if not self.outbox.begin_send(job, self.clock(), self.lease_seconds, receipt, markers, payload["commit_id"]):
            return
        try:
            client.create_review(repository, number, payload)
        except Exception as exc:
            failure = exc if isinstance(exc, HTTPError) else exc.__cause__
            if isinstance(failure, HTTPError) and failure.code == 429:
                self._retry(job, "GitHub rate limited the review request", minimum_delay=30)
            elif isinstance(failure, HTTPError) and 400 <= failure.code < 500 and failure.code != 408:
                self.outbox.finish(job, "FAILED", error="GitHub rejected the review (HTTP %d)" % failure.code)
            else:
                self._await_receipt(job, "GitHub write outcome unknown")
            return
        self.outbox.finish(job, "PUBLISHED")

    def _reconcile(self, job):
        try:
            client = self.client_for_installation(job["installation_id"])
            reviews = client.list_reviews(job["repository"], job["pull_request"])
        except Exception as exc:
            self._await_receipt(job, "Checking GitHub receipt: " + type(exc).__name__)
            return
        if any((review.get("body") or "").partition("\n")[0] == job["receipt"] for review in reviews):
            self.outbox.finish(job, "PUBLISHED")
        else:
            self._await_receipt(job, "GitHub receipt has not been observed")

    def _await_receipt(self, job, error):
        # The write may have succeeded even if a lookup cannot see it yet.
        if job["receipt_checks"] >= self.max_attempts:
            self.outbox.finish(job, "UNCERTAIN", error=error)
        else:
            self.outbox.finish(job, "SENDING", self.clock() + _RECONCILE_DELAY, error)

    def _retry(self, job, error, minimum_delay=0):
        attempts = job["attempts"]
        if attempts >= self.max_attempts:
            self.outbox.finish(job, "FAILED", error=error)
        else:
            delay = max(minimum_delay, 2 ** min(attempts - 1, 6))
            self.outbox.finish(job, "PENDING", self.clock() + delay, error)
