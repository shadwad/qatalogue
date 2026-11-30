import json
import logging
import socket
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import _env

_env.init()
from pipeline.clients.http_retry import RetriesExhausted, close_http_connections, parse_retry_after, request
from pipeline.enrichment.article_types import fetch_with_retry


def no_wait(_attempt):
    return 0


logging.getLogger("http").setLevel(logging.ERROR)  # the retry warnings are expected in these tests


class Server:
    """A local server that answers each request with the next (status, body) of a script, then repeats the last."""

    def __init__(self, *script):
        self.script, self.calls, self.bodies = list(script), 0, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self):
                status, body = outer.script[min(outer.calls, len(outer.script) - 1)]
                outer.calls += 1
                length = int(self.headers.get("Content-Length") or 0)
                outer.bodies.append(self.rfile.read(length) if length else b"")
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = answer

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/x"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Request(unittest.TestCase):
    def serve(self, *script):
        server = Server(*script)
        self.addCleanup(server.close)
        return server

    def test_rate_limits_and_server_errors_are_retried(self):
        s = self.serve((429, b""), (503, b""), (200, b"ok"))
        self.assertEqual(request(s.url, backoff=no_wait), b"ok")
        self.assertEqual(s.calls, 3)

    def test_an_answer_like_404_is_raised_at_once_for_the_caller(self):
        s = self.serve((404, b""))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            request(s.url, backoff=no_wait)
        self.assertEqual((caught.exception.code, s.calls), (404, 1))

    def test_running_out_of_attempts_raises_with_the_last_status(self):
        s = self.serve((500, b""))
        with self.assertRaises(RetriesExhausted) as caught:
            request(s.url, attempts=3, backoff=no_wait)
        self.assertEqual((caught.exception.status, s.calls), (500, 3))
        self.assertIsInstance(caught.exception, RuntimeError)  # callers that catch RuntimeError still do

    def test_a_response_cut_short_is_retried(self):
        s = self.serve((200, b'{"results": ['), (200, b'{"results": []}'))
        self.assertEqual(request(s.url, backoff=no_wait, parse=lambda b: json.loads(b)), {"results": []})
        self.assertEqual(s.calls, 2)

    def test_a_network_error_counts_as_retryable(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        with self.assertRaises(RetriesExhausted) as caught:
            request(f"http://127.0.0.1:{port}/nothing-listens-here", attempts=2, backoff=no_wait, timeout=2)
        self.assertIsNone(caught.exception.status)

    def test_posts_send_their_body(self):
        s = self.serve((200, b"[]"))
        request(s.url, data=b'{"ids": ["DOI:x"]}', headers={"Content-Type": "application/json"}, backoff=no_wait)
        self.assertEqual(s.bodies, [b'{"ids": ["DOI:x"]}'])

    def test_408_timeout_is_retried_and_retry_after_header_is_parsed_and_honored(self):
        from unittest import mock

        self.assertEqual(parse_retry_after("3"), 3.0)
        self.assertEqual(parse_retry_after("9999"), 300.0)
        self.assertIsNone(parse_retry_after("not-a-date"))

        calls = 0

        class RetryAfterHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                nonlocal calls
                calls += 1
                if calls == 1:
                    self.send_response(408)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif calls == 2:
                    self.send_response(429)
                    self.send_header("Retry-After", "2")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), RetryAfterHandler)
        self.addCleanup(lambda: (close_http_connections(), httpd.shutdown(), httpd.server_close()))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        sleeps = []
        with mock.patch("pipeline.clients.http_retry.time.sleep", side_effect=sleeps.append):
            body = request(f"http://127.0.0.1:{httpd.server_port}/x", backoff=no_wait)
        self.assertEqual(body, b"ok")
        self.assertEqual(calls, 3)
        self.assertIn(2.0, sleeps)

    def test_shown_redacts_secret_from_retries_exhausted_message(self):
        s = self.serve((503, b""))
        with self.assertRaises(RetriesExhausted) as caught:
            request(f"{s.url}?api_key=SUPER_SECRET", attempts=2, backoff=no_wait, shown=f"{s.url}?redacted=1")
        self.assertNotIn("SUPER_SECRET", str(caught.exception))
        self.assertIn("redacted=1", str(caught.exception))

    def test_redirects_strip_credentials_cross_origin_preserve_same_origin_and_redact_loop(self):
        captured: list[tuple[str, dict[str, str]]] = []

        def start_header_server(handler_factory):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_factory)
            self.addCleanup(lambda: (close_http_connections(), httpd.shutdown(), httpd.server_close()))
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            return f"http://127.0.0.1:{httpd.server_port}"

        class DestHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                captured.append(("dest", {k.lower(): v for k, v in self.headers.items()}))
                self.send_response(200)
                self.send_header("Content-Length", "4")
                self.end_headers()
                self.wfile.write(b"dest")

        dest_base = start_header_server(DestHandler)

        class OriginHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/same":
                    self.send_response(302)
                    self.send_header("Location", "/final")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                elif self.path == "/final":
                    captured.append(("same", {k.lower(): v for k, v in self.headers.items()}))
                    self.send_response(200)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"same")
                elif self.path == "/cross":
                    self.send_response(302)
                    self.send_header("Location", f"{dest_base}/target")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send_response(302)
                    self.send_header("Location", f"{origin_base}/loop?api_key=SUPER_SECRET")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

        origin_base = start_header_server(OriginHandler)

        hdrs = {"Authorization": "Bearer secret", "Cookie": "sid=1", "X-Trace": "keep"}
        self.assertEqual(request(f"{origin_base}/same", headers=hdrs, backoff=no_wait), b"same")
        self.assertEqual(request(f"{origin_base}/cross", headers=hdrs, backoff=no_wait), b"dest")

        same_hdrs = dict(captured)["same"]
        dest_hdrs = dict(captured)["dest"]
        self.assertEqual(same_hdrs.get("authorization"), "Bearer secret")
        self.assertEqual(same_hdrs.get("cookie"), "sid=1")
        self.assertNotIn("authorization", dest_hdrs)
        self.assertNotIn("cookie", dest_hdrs)
        self.assertEqual(dest_hdrs.get("x-trace"), "keep")

        with self.assertRaises(RetriesExhausted) as caught:
            request(
                f"{origin_base}/loop?api_key=SUPER_SECRET",
                attempts=1,
                backoff=no_wait,
                shown=f"{origin_base}/loop?redacted=1",
            )
        msg = f"{caught.exception} {caught.exception.__cause__ or ''}"
        self.assertNotIn("SUPER_SECRET", msg)
        self.assertIn("redacted=1", msg)


class PublisherResponses(unittest.TestCase):
    def test_status_and_text_as_the_article_type_fetch_expects(self):
        ok, missing, down = Server((200, b'{"records": []}')), Server((404, b"")), Server((503, b""))
        for s in (ok, missing, down):
            self.addCleanup(s.close)
        import pipeline.enrichment.article_types as fat
        original = fat.request
        fat.request = lambda *a, **k: original(*a, **{**k, "backoff": no_wait})  # no real waits in a test
        try:
            self.assertEqual(fetch_with_retry(ok.url, {}), (200, '{"records": []}'))
            self.assertEqual(fetch_with_retry(missing.url, {}), (404, ""))
            self.assertEqual(fetch_with_retry(down.url, {}), (503, ""))
        finally:
            fat.request = original


if __name__ == "__main__":
    unittest.main()
