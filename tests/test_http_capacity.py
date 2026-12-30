"""Bounded HTTP admission and graceful server shutdown under real loopback I/O."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
import threading
import unittest

from evoagent.api import ReviewHTTPServer


class RequestLimits(unittest.TestCase):
    def setUp(self):
        self.entered, self.release, self.second = (threading.Event() for _ in range(3))
        entered, release, second = self.entered, self.release, self.second
        self.paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(inner):
                self.paths.append(inner.path)
                if inner.path == "/hold":
                    entered.set()
                    release.wait(10)
                if inner.path == "/fail":
                    raise ValueError("simulated failure")
                inner.send_response(200)
                inner.send_header("Content-Length", "2")
                inner.end_headers()
                inner.wfile.write(b"ok")

            def log_message(inner, *args):
                pass

        class TestServer(ReviewHTTPServer):
            submitted = 0

            def process_request(inner, request, address):
                super().process_request(request, address)
                inner.submitted += 1
                if inner.submitted == 2:
                    second.set()

            def handle_error(inner, *args):
                pass

        self.server = TestServer(("127.0.0.1", 0), Handler, workers=1)
        self.clients = ThreadPoolExecutor(4)
        self.addCleanup(self.clients.shutdown)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.release.set)
        self.clients.submit(self.server.serve_forever, poll_interval=0.01)

    def request(self, path):
        connection = HTTPConnection(*self.server.server_address, timeout=6)
        try:
            connection.request("GET", path)
            r = connection.getresponse()
            return r.status, r.read(), r.getheader("Retry-After")
        finally:
            connection.close()

    def test_bounded_backlog_rejects_overload_without_admitting_work(self):
        self.assertGreaterEqual(self.server.request_queue_size, 64)
        first = self.clients.submit(self.request, "/hold")
        self.assertTrue(self.entered.wait(3))
        second = self.clients.submit(self.request, "/queued")
        self.assertTrue(self.second.wait(3))
        status, _, retry = self.request("/overflow")
        self.assertEqual((status, retry), (503, "1"))
        self.assertEqual(self.paths, ["/hold"])
        self.release.set()
        self.assertEqual(first.result(timeout=3)[:2], (200, b"ok"))
        self.assertEqual(second.result(timeout=3)[:2], (200, b"ok"))
        self.assertEqual(self.request("/free")[0], 200)
        self.assertEqual(self.paths, ["/hold", "/queued", "/free"])

    def test_shutdown_drains_active_and_waiting_requests_before_releasing_storage(self):
        first = self.clients.submit(self.request, "/hold")
        self.assertTrue(self.entered.wait(3))
        queued = self.clients.submit(self.request, "/queued")
        self.assertTrue(self.second.wait(3))
        self.server.shutdown()
        closed = self.clients.submit(self.server.server_close)
        self.assertFalse(closed.done())
        self.release.set()
        closed.result(timeout=4)
        self.assertEqual(first.result(timeout=2)[0], 200)
        self.assertEqual(queued.result(timeout=2)[0], 200)
        self.assertEqual(self.paths, ["/hold", "/queued"])

    def test_handler_exception_releases_the_worker_slot(self):
        for _ in range(3):
            with self.assertRaises(ConnectionError):
                self.request("/fail")
        self.assertEqual(self.request("/ready")[0], 200)
