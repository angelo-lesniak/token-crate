"""The dashboard services's llama exporter (services/dashboard/llama-exporter.js),
driven under node against a fake router and a fake store: it scrapes the
loaded profile with `autoload=false`, so a profile that unloads between
its two requests stays unloaded, keeps numeric llamacpp lines alone,
serves them at /metrics, and its query gate forwards the Prometheus read
paths to the store and nothing else."""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import unittest
import urllib.parse
import urllib.request

from tests.support import SOURCE_ROOT, free_port

EXPORTER = SOURCE_ROOT / "services" / "dashboard" / "llama-exporter.js"


class Router(http.server.BaseHTTPRequestHandler):
    """llama-server in router mode, as far as the exporter sees it: a
    `/metrics?model=` request for a profile that is not loaded loads it,
    unless it carries `autoload=false`, which makes it a 400 instead."""

    loaded: str | None = "ci-small"
    metrics_fail = False
    # One-shot: unload the profile right after the next /models answer,
    # as a profile switch landing between the exporter's two requests.
    unload_after_models = False
    asked: list[str] = []
    loads: list[str] = []

    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/models":
            listed = [{"id": Router.loaded, "status": {"value": "loaded"}}] if Router.loaded else []
            body = json.dumps(
                {
                    "data": [
                        *listed,
                        {"id": "ci-tiny", "status": {"value": "unloaded"}},
                        {"id": "<script>alert(1)</script>", "status": {"value": "loaded"}},
                    ]
                }
            ).encode()
            if Router.unload_after_models:
                Router.unload_after_models = False
                Router.loaded = None
        elif self.path.startswith("/metrics"):
            Router.asked.append(self.path)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            model = query.get("model", [""])[0]
            if model != Router.loaded:
                if query.get("autoload") == ["false"]:
                    self.send_response(400)
                    self.end_headers()
                    return
                Router.loads.append(model)
                Router.loaded = model
            if Router.metrics_fail:
                self.send_response(503)
                self.end_headers()
                return
            body = (
                b"# HELP llamacpp:prompt_tokens_total Number of prompt tokens processed\n"
                b"llamacpp:prompt_tokens_total 1200\n"
                b"llamacpp:tokens_predicted_total 34.5\n"
                b"llamacpp:requests_processing 1\n"
                b"llamacpp:n_busy_slots_per_decode nan\n"
                b'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{position="0"} 5\n'
                b'llamacpp:prompt{text="TOPSECRET-PROMPT"} 1\n'
                b"other_metric 7\n"
                b"llamacpp:evil 1; rm -rf /\n"
            )
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Store(http.server.BaseHTTPRequestHandler):
    """A stand-in for VictoriaMetrics: echoes method, path, and body."""

    seen: list[str] = []

    def log_message(self, *_args) -> None:
        pass

    def answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        Store.seen.append(f"{self.command} {self.path} {body}")
        payload = b'{"status":"success"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = answer
    do_POST = answer
    do_DELETE = answer


def fetch(port: int, path: str = "/metrics", method: str = "GET", body: bytes | None = None) -> tuple[int, str]:
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, method=method)
    if body is not None:
        request.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        with error:
            return error.code, error.read().decode()


@unittest.skipUnless(shutil.which("node"), "node is required to run the exporter")
class ExporterTests(unittest.TestCase):
    def setUp(self) -> None:
        Router.asked = []
        Router.loads = []
        Router.loaded = "ci-small"
        Router.unload_after_models = False
        Store.seen = []
        self.router = http.server.HTTPServer(("127.0.0.1", 0), Router)
        threading.Thread(target=self.router.serve_forever, daemon=True).start()
        self.addCleanup(self.router.server_close)
        self.addCleanup(self.router.shutdown)
        self.store = http.server.HTTPServer(("127.0.0.1", 0), Store)
        threading.Thread(target=self.store.serve_forever, daemon=True).start()
        self.addCleanup(self.store.server_close)
        self.addCleanup(self.store.shutdown)
        self.port = free_port()
        self.query_port = free_port()
        self.process = subprocess.Popen(
            ["node", str(EXPORTER)],
            env={
                "PATH": os.environ["PATH"],
                "LLAMA_URL": f"http://127.0.0.1:{self.router.server_address[1]}",
                "STORE_URL": f"http://127.0.0.1:{self.store.server_address[1]}",
                "POLL_MS": "1000",
                "PORT": str(self.port),
                "QUERY_PORT": str(self.query_port),
            },
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.addCleanup(self.stop)
        # The exporter opens its two ports one after the other; the query
        # tests need the second.
        for port in (self.port, self.query_port):
            deadline = time.monotonic() + 10
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    if time.monotonic() > deadline:
                        raise AssertionError(f"the exporter did not listen on {port}") from None
                    time.sleep(0.05)

    def stop(self) -> None:
        self.process.terminate()
        self.process.wait(timeout=10)

    def test_the_loaded_profile_is_scraped_and_only_numbers_pass(self) -> None:
        time.sleep(1.2)
        _, body = fetch(self.port)
        self.assertIn("tokencrate_router_up 1\n", body)
        self.assertIn('tokencrate_profile_loaded{profile="ci-small"} 1\n', body)
        self.assertIn('llamacpp:prompt_tokens_total{profile="ci-small"} 1200\n', body)
        self.assertIn('llamacpp:tokens_predicted_total{profile="ci-small"} 34.5\n', body)
        self.assertIn(
            'llamacpp:spec_decode_num_accepted_tokens_per_pos_total{profile="ci-small",position="0"} 5\n', body
        )
        self.assertRegex(body, r"tokencrate_scrape_age_seconds \d+\.\d\n")
        for dropped in ("nan", "TOPSECRET", "other_metric", "rm -rf", "# HELP", "script"):
            self.assertNotIn(dropped, body)
        # A swap: the new profile is scraped on the next poll.
        Router.loaded = "ci-tiny"
        time.sleep(1.2)
        self.assertIn('tokencrate_profile_loaded{profile="ci-tiny"} 1\n', fetch(self.port)[1])
        # Only loaded profiles were asked for, by their validated names, and
        # never in a way that loads one.
        self.assertEqual(
            set(Router.asked), {"/metrics?model=ci-small&autoload=false", "/metrics?model=ci-tiny&autoload=false"}
        )
        self.assertEqual(Router.loads, [])
        # Anything but GET /metrics is refused.
        self.assertEqual(fetch(self.port, "/")[0], 404)

    def test_a_profile_unloaded_between_the_two_requests_stays_unloaded(self) -> None:
        time.sleep(1.2)
        self.assertIn('llamacpp:prompt_tokens_total{profile="ci-small"} 1200\n', fetch(self.port)[1])
        # The switch away lands after /models named ci-small loaded and
        # before its counters are read: the read is refused, nothing loads,
        # and the next poll reports no profile.
        asked = len(Router.asked)
        Router.unload_after_models = True
        time.sleep(2.2)
        self.assertGreater(len(Router.asked), asked, "the counters were not read after /models")
        self.assertEqual(Router.loads, [])
        self.assertIsNone(Router.loaded)
        _, body = fetch(self.port)
        self.assertIn("tokencrate_profile_loaded 0\n", body)
        self.assertNotIn("llamacpp:", body)

    def test_the_query_gate_forwards_read_paths_only(self) -> None:
        status, body = fetch(self.query_port, "/api/v1/query?query=up")
        self.assertEqual((status, body), (200, '{"status":"success"}'))
        status, _ = fetch(self.query_port, "/api/v1/query_range", "POST", b"query=up&start=1&end=2&step=15")
        self.assertEqual(status, 200)
        self.assertEqual(fetch(self.query_port, "/api/v1/label/__name__/values")[0], 200)
        for refused in (
            ("/api/v1/import", "POST", b"x 1"),
            ("/api/v1/admin/tsdb/delete_series?match[]=up", "POST", None),
            ("/api/v1/admin/tsdb/delete_series?match[]=up", "GET", None),
            ("/snapshot/create", "GET", None),
            ("/api/v1/query", "DELETE", None),
            ("/api/v1/../v1/import", "POST", b"x 1"),
            ("/", "GET", None),
        ):
            status, body = fetch(self.query_port, *refused)
            self.assertEqual(status, 403, refused)
            self.assertIn("read paths only", body)
        self.assertEqual(
            Store.seen,
            [
                "GET /api/v1/query?query=up ",
                "POST /api/v1/query_range query=up&start=1&end=2&step=15",
                "GET /api/v1/label/__name__/values ",
            ],
        )

    def test_a_router_that_is_down_reports_so(self) -> None:
        self.router.shutdown()
        self.router.server_close()
        time.sleep(1.5)
        _, body = fetch(self.port)
        self.assertIn("tokencrate_router_up 0\n", body)
        self.assertIn("tokencrate_profile_loaded 0\n", body)
        self.assertNotIn("tokencrate_scrape_age_seconds", body)

    def test_a_failed_counter_read_keeps_the_profile_and_the_last_lines(self) -> None:
        time.sleep(1.2)
        self.assertIn('llamacpp:prompt_tokens_total{profile="ci-small"} 1200\n', fetch(self.port)[1])
        # The router still names the profile loaded, but its counters do not
        # answer: the profile stays reported and the last lines age.
        Router.metrics_fail = True
        self.addCleanup(setattr, Router, "metrics_fail", False)
        time.sleep(1.2)
        _, body = fetch(self.port)
        self.assertIn('tokencrate_profile_loaded{profile="ci-small"} 1\n', body)
        self.assertIn('llamacpp:prompt_tokens_total{profile="ci-small"} 1200\n', body)
        self.assertRegex(body, r"tokencrate_scrape_age_seconds [1-9]")


if __name__ == "__main__":
    unittest.main()
