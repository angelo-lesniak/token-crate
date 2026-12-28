"""The forwarder of the model port and of a browser UI's port
(services/agents/http-forward.js): it refuses what a page of another site
sends, and passes everything else unchanged and without delay."""

from __future__ import annotations

import contextlib
import http.client
import http.server
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests.support import SOURCE_ROOT, free_port

FORWARDER = SOURCE_ROOT / "services" / "agents" / "http-forward.js"
NAMES = ("127.0.0.1", "localhost", "[::1]")
POLICY = "img-src 'self' data: blob:; media-src 'self' data: blob:"


class Target(http.server.BaseHTTPRequestHandler):
    """A stand-in for the server behind the port. It keeps each request, reads
    its body as the headers frame it, and answers an upgrade with 101."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_args) -> None:
        pass

    def body(self) -> bytes:
        if self.headers.get("Transfer-Encoding") != "chunked":
            return self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = b""
        while size := int(self.rfile.readline(), 16):
            body += self.rfile.read(size)
            self.rfile.readline()
        self.rfile.readline()
        return body

    def begin(self, *headers: tuple[str, str]) -> None:
        self.send_response(200)
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.flush()

    def chunk(self, data: bytes) -> None:
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()

    def answer(self) -> None:
        body = b"" if self.path in ("/unread", "/cut") else self.body()
        self.server.requests.append((self.command, self.path, self.headers, body))
        chunked = ("Transfer-Encoding", "chunked")
        if self.headers.get("Upgrade") == "websocket":
            self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
            last_words = int(self.path[6:]) if self.path.startswith("/last/") else 0
            self.wfile.write(b"upgraded:" + self.rfile.readline() + b"." * last_words)
            self.close_connection = True
        elif self.path == "/cut":
            self.begin(chunked)
            # It stops reading first, and ends at the second step.
            self.chunk(b"hello")
            self.server.step.acquire(timeout=10)
            self.connection.shutdown(socket.SHUT_RD)
            self.server.step.acquire(timeout=10)
            self.close_connection = True
        elif self.path == "/steps":
            # Each part leaves only once the client has the one before.
            self.begin(chunked)
            for number in range(3):
                self.server.step.acquire(timeout=10)
                self.chunk(b"part %d" % number)
            self.chunk(b"")
        elif self.path in ("/silent", "/stream"):
            if self.path == "/stream":
                self.begin(chunked)
            # Ends when the forwarder closes its side.
            self.server.waiting.set()
            if not self.rfile.read(1):
                self.server.left.set()
            self.close_connection = True
        elif self.path == "/policy":
            self.begin(("Content-Security-Policy", "frame-ancestors 'none'"), ("Content-Length", "0"))
        else:
            text = f"{self.command} {self.path} {len(body)}".encode()
            self.begin(("Content-Length", str(len(text))), ("Keep-Alive", "timeout=77"))
            self.wfile.write(text)
            if self.path == "/unread":
                self.server.step.acquire(timeout=10)

    do_GET = do_POST = do_DELETE = do_OPTIONS = answer


class SocketServer(http.server.ThreadingHTTPServer):
    """An HTTP server on a Unix socket."""

    address_family = socket.AF_UNIX

    def __init__(self, path: str) -> None:
        super().__init__(path, Target)
        self.requests: list[tuple[str, str, http.client.HTTPMessage, bytes]] = []
        self.step = threading.Semaphore(0)
        self.waiting, self.left = threading.Event(), threading.Event()
        self.ended = threading.Semaphore(0)

    def server_bind(self) -> None:
        # HTTPServer's own reads a host and a port from the address.
        socketserver.TCPServer.server_bind(self)

    def shutdown_request(self, request) -> None:
        super().shutdown_request(request)
        self.ended.release()

    def handle_error(self, *request) -> None:
        # The forwarder drops the connection of a client that left.
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(*request)


def read_all(connection: socket.socket) -> bytes:
    received = b""
    while data := connection.recv(65536):
        received += data
    return received


def wait_for_port(port: int, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"nothing listens on {port}")


@unittest.skipUnless(shutil.which("node"), "node is required to run the forwarder")
class ForwarderCase(unittest.TestCase):
    ui_port: int | None = None

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = f"{directory.name}/server.sock"
        self.target = self.serve()
        self.port = free_port()
        self.authority = f"127.0.0.1:{self.ui_port or self.port}"
        self.start(self.path, str(self.port), *([str(self.ui_port)] if self.ui_port else []))
        wait_for_port(self.port)

    def serve(self) -> SocketServer:
        target = SocketServer(self.path)
        threading.Thread(target=target.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.end, target)
        return target

    def end(self, target: SocketServer) -> None:
        target.shutdown()
        target.server_close()
        Path(self.path).unlink(missing_ok=True)

    def start(self, *arguments: str) -> None:
        forwarder = subprocess.Popen(
            ["node", str(FORWARDER), *arguments], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        self.addCleanup(forwarder.wait)
        self.addCleanup(forwarder.kill)

    def connect(self, buffer: int | None = None) -> socket.socket:
        """A connection, with a receive buffer of this size."""
        connection = socket.socket()
        self.addCleanup(connection.close)
        connection.settimeout(10)
        if buffer:
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, buffer)
        connection.connect(("127.0.0.1", self.port))
        return connection

    def client(self) -> http.client.HTTPConnection:
        client = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(client.close)
        return client

    def ask(
        self,
        path: str = "/",
        *headers: tuple[str, str],
        method: str = "GET",
        body: bytes | None = None,
        client: http.client.HTTPConnection | None = None,
    ) -> tuple[int, str]:
        """Status and body of one request; `answer` keeps the response."""
        client = client or self.client()
        client.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        if "Host" not in dict(headers):
            headers = (("Host", self.authority), *headers)
        if body is not None:
            headers = (*headers, ("Content-Length", str(len(body))))
        for name, value in headers:
            client.putheader(name, value)
        client.endheaders(body)
        self.answer = client.getresponse()
        return self.answer.status, self.answer.read().decode()

    def raw(self, *lines: str, body: bytes = b"") -> bytes:
        """The first bytes that a request, written as it is, gets back."""
        with self.connect() as connection:
            connection.sendall("".join(f"{line}\r\n" for line in (*lines, "")).encode() + body)
            return connection.recv(65536)

    def upgrade(self, *headers: tuple[str, str]) -> bytes:
        if "Host" not in dict(headers):
            headers = (("Host", self.authority), *headers)
        lines = [f"{name}: {value}" for name, value in headers]
        with self.connect() as connection:
            connection.sendall(
                "\r\n".join(["GET /ws HTTP/1.1", *lines, "Upgrade: websocket", "Connection: Upgrade", "", ""]).encode()
                + b"frame\n"
            )
            return read_all(connection)

    def expect(self, passes: bool, *headers: tuple[str, str]) -> None:
        """A request and a WebSocket handshake with these headers both pass, or
        are both refused before the server sees them."""
        with self.subTest(headers=headers):
            self.target.requests.clear()
            status, text = self.ask("/", *headers)
            upgraded = self.upgrade(*headers)
            if passes:
                self.assertEqual((status, text), (200, "GET / 0"))
                self.assertRegex(upgraded, rb"(?s)^HTTP/1.1 101 .*\r\n\r\nupgraded:frame\n$")
            else:
                self.assertEqual(status, 403)
                self.assertRegex(text, "^TokenCrate: refused .*\n$")
                self.assertTrue(upgraded.startswith(b"HTTP/1.1 403 Forbidden\r\n"), upgraded)
                self.assertTrue(upgraded.endswith(b"\r\n\r\n" + text.encode()), upgraded)
                self.assertEqual(self.target.requests, [])


class ContentPolicyTests:
    """For the model port, whose chat UI renders answers too, and a UI's port."""

    def test_every_answer_limits_images_and_media_to_its_own_page(self) -> None:
        # Model output rendered as an image or media element must not make
        # the browser fetch another site; the server's own policy is kept.
        def policies(*request) -> tuple[int, list[str]]:
            status, _ = self.ask(*request)
            return status, self.answer.headers.get_all("Content-Security-Policy")

        self.assertEqual(policies("/"), (200, [POLICY]))
        self.assertEqual(policies("/policy"), (200, ["frame-ancestors 'none'", POLICY]))
        self.assertEqual(policies("/", ("Origin", "http://evil.example")), (403, [POLICY]))
        self.end(self.target)
        self.assertEqual(policies("/"), (502, [POLICY]))


class ModelPortTests(ContentPolicyTests, ForwarderCase):
    def test_a_request_must_name_this_machine(self) -> None:
        for name in (*NAMES, "LocalHost"):
            for port in ("", ":80", f":{self.port}", ":1"):
                self.expect(True, ("Host", name + port))
        for host in (
            "evil.example",
            f"evil.example:{self.port}",
            "localhost.evil.example",
            "evil-localhost",
            "evil.localhost",
            "127.0.0.1.evil.example",
            "127x0x0x1",
            "127.0.0.2",
            "0.0.0.0",
            "[::1",
            "[::2]",
            "localhost:",
            "localhost:1x",
            "user@localhost",
            "localhost, evil.example",
            "",
        ):
            self.expect(False, ("Host", host))
            # Also when the page's name is the whole story, as after rebinding.
            self.expect(False, ("Host", host), ("Origin", f"http://{host}"), ("Sec-Fetch-Site", "same-origin"))

    def test_an_origin_must_name_this_machine(self) -> None:
        for site in ("same-origin", "same-site", "cross-site"):
            for origin in ("http://127.0.0.1:1", "https://localhost", "http://[::1]:3000", f"http://{self.authority}"):
                self.expect(True, ("Origin", origin), ("Sec-Fetch-Site", site))
            for origin in (
                "null",
                "",
                "http://evil.example",
                f"http://evil.example:{self.port}",
                "https://localhost.evil.example",
                "http://evil.example/http://localhost",
                "http://localhost/",
                "http://user@localhost",
                "ws://localhost",
                "file://localhost",
                "chrome-extension://localhost",
                "localhost",
                "//localhost",
            ):
                self.expect(False, ("Origin", origin), ("Sec-Fetch-Site", site))
        # Two of them are one value to the check.
        self.expect(False, ("Origin", "http://localhost"), ("Origin", "http://evil.example"))

    def test_without_an_origin_no_other_site_may_have_sent_it(self) -> None:
        for site in ("none", "same-origin", "same-site"):
            self.expect(True, ("Sec-Fetch-Site", site))
        for site in ("cross-site", "", "new-value"):
            self.expect(False, ("Sec-Fetch-Site", site))
        self.expect(False, ("Sec-Fetch-Site", "none"), ("Sec-Fetch-Site", "cross-site"))

    def test_the_host_that_is_checked_is_the_one_the_server_sees(self) -> None:
        good, evil = f"Host: {self.authority}", "Host: evil.example"
        self.assertIn(b" 403 ", self.raw("GET / HTTP/1.1", evil, good))
        # A target with a name of its own takes the place of Host.
        for target in ("http://evil.example/", f"http://{self.authority}/", "*", "evil.example"):
            self.assertRegex(self.raw(f"GET {target} HTTP/1.1", good), rb"^HTTP/1.1 40[03] ")
        self.assertIn(b"a request target that is not a path", self.raw("GET http://localhost/ HTTP/1.1", good))
        self.raw("CONNECT localhost:80 HTTP/1.1", good)
        for version in ("1.0", "1.1"):
            self.assertIn(b"TokenCrate: refused Host (none)", self.raw(f"GET / HTTP/{version}"))
        self.assertEqual(self.target.requests, [])
        for extra, body in (((), b""), (("Connection: Upgrade", "Upgrade: websocket"), b"frame\n")):
            self.raw("GET / HTTP/1.1", good, evil, *extra, body=body)
            self.assertEqual(self.target.requests.pop()[2].get_all("Host"), [self.authority])

    def test_a_refusal_says_what_and_why(self) -> None:
        for header, reason in (
            (("Host", "evil.example"), "Host evil.example, which is no address of this port"),
            (("Origin", "http://evil.example"), "Origin http://evil.example, a page of another site"),
            (("Sec-Fetch-Site", "cross-site"), "Sec-Fetch-Site cross-site, a request from another site's page"),
        ):
            expected = f"TokenCrate: refused {reason}; use http://127.0.0.1:<port>/\n"
            self.assertEqual(self.ask("/", header), (403, expected))
            self.assertEqual(self.answer.headers["Content-Type"], "text/plain")

    def test_no_request_hides_in_another(self) -> None:
        hidden = b"GET /hidden HTTP/1.1\r\nHost: evil.example\r\n\r\n"
        # The body reaches the server as one, whatever the client wants, and
        # the server leaves the connection open: closing it before the
        # forwarder's last write would lose the answer.
        host = f"Host: {self.authority}\r\nConnection: close"
        chunks = b"%x\r\n%s\r\n0\r\n\r\n" % (len(hidden), hidden)
        framings = (
            ((f"Content-Length: {len(hidden)}",), hidden),
            (("Transfer-Encoding: chunked",), chunks),
            (("Transfer-Encoding: gzip, chunked",), chunks),
        )
        for method in ("GET", "POST", "DELETE", "OPTIONS"):
            for headers, body in framings:
                with self.subTest(method=method, headers=headers):
                    self.target.requests.clear()
                    self.assertIn(b" 200 ", self.raw(f"{method} / HTTP/1.1", host, *headers, body=body))
                    ((*_, received, read),) = self.target.requests
                    self.assertEqual(read, hidden)
                    self.assertEqual(received["Connection"], "keep-alive")
        self.target.requests.clear()
        for headers in (
            ("Content-Length: 4", "Transfer-Encoding: chunked"),
            ("Content-Length: 4", "Content-Length: 5"),
            ("Transfer-Encoding : chunked",),
            ("Transfer-Encoding: xchunked",),
        ):
            self.assertIn(b" 400 ", self.raw("POST / HTTP/1.1", host, *headers, body=chunks))
        self.assertEqual(self.target.requests, [])
        # The next request of a kept connection is checked like the first.
        client = self.client()
        self.assertEqual(self.ask(client=client)[0], 200)
        self.assertEqual(self.ask("/", ("Host", "evil.example"), client=client)[0], 403)

    def test_each_part_of_an_answer_arrives_as_it_is_sent(self) -> None:
        client = self.client()
        client.request("POST", "/steps", b"{}")
        # The headers alone: a client may stop waiting for them.
        response = client.getresponse()
        for number in range(3):
            self.target.step.release()
            self.assertEqual(response.read1(), b"part %d" % number)
        self.assertEqual(response.read(), b"")

    def test_a_client_that_leaves_ends_the_request(self) -> None:
        for path in ("/silent", "/stream"):
            with self.subTest(path=path):
                self.target.waiting.clear()
                self.target.left.clear()
                with self.connect() as connection:
                    connection.sendall(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
                    self.assertTrue(self.target.waiting.wait(10))
                    self.assertFalse(self.target.left.wait(0.1))
                self.assertTrue(self.target.left.wait(2), "the server still works on the request")

    def test_a_slow_client_gets_the_last_words_of_a_websocket(self) -> None:
        # The sockets hold an unknown amount for a client that reads nothing
        # yet; with one of these lengths, the end waits in the forwarder.
        lengths = range(0, 4_000_000, 32_000)
        clients = [self.connect(4096) for _ in lengths]
        for client, length in zip(clients, lengths, strict=True):
            head = f"GET /last/{length} HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade"
            client.sendall(head.encode() + b"\r\n\r\nframe\n")
        time.sleep(0.5)
        received = [len(read_all(client).partition(b"upgraded:frame\n")[2]) for client in clients]
        self.assertEqual(received, list(lengths))

    def test_an_answered_request_leaves_no_connection_to_the_server(self) -> None:
        client = self.client()
        for _ in range(2):
            self.assertEqual(self.ask(client=client)[0], 200)
            self.assertTrue(self.target.ended.acquire(timeout=2), "the connection stays open")

    def test_a_large_upload_arrives_whole(self) -> None:
        body = bytes(range(256)) * 40_000
        self.assertEqual(self.ask("/", method="POST", body=body), (200, f"POST / {len(body)}"))
        self.assertEqual(self.target.requests[0][3], body)

    def test_a_kept_connection_survives_every_outcome(self) -> None:
        body = b"x" * 5_000_000
        client = self.client()
        self.assertEqual(self.ask("/", client=client)[0], 200)
        kept = client.sock
        self.assertNotIn("77", self.answer.headers["Keep-Alive"])
        # An upload that is refused, one that the server answers without
        # reading it, and one for a server that is gone.
        self.assertEqual(self.ask("/", ("Origin", "null"), method="POST", body=body, client=client)[0], 403)
        self.assertEqual(self.ask("/unread", method="POST", body=body, client=client)[0], 200)
        self.target.step.release()
        self.end(self.target)
        status, text = self.ask("/", method="POST", body=body, client=client)
        self.assertEqual((status, text), (502, "TokenCrate: the server behind this port does not answer yet\n"))
        self.serve()
        self.assertEqual(self.ask("/", client=client)[0], 200)
        self.assertIs(client.sock, kept)

    def test_a_cut_answer_is_no_clean_end(self) -> None:
        # Without an upload, the server ends; with one, it refuses the rest.
        for body in (b"", b"x" * 1_000_000):
            with self.subTest(length=len(body)), self.connect() as connection:
                head = f"POST /cut HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n\r\n"
                connection.sendall(head.encode() + body[:1])
                received = b""
                while not received.endswith(b"hello\r\n"):
                    received += connection.recv(4096)
                self.target.step.release(1 if body else 2)
                with contextlib.suppress(ConnectionError):
                    connection.sendall(body[1:])
                    received += read_all(connection)
                self.assertTrue(received.endswith(b"hello\r\n"), received)
            if body:
                self.target.step.release()
            self.assertEqual(self.ask()[0], 200)

    def test_an_offer_of_another_protocol_is_an_ordinary_request(self) -> None:
        # What Java's HTTP client sends with a POST.
        offer = (("Connection", "Upgrade, HTTP2-Settings"), ("Upgrade", "h2c"), ("HTTP2-Settings", "AAMA"))
        client = self.client()
        for _ in range(2):
            self.assertEqual(self.ask("/", *offer, method="POST", body=b"hello", client=client), (200, "POST / 5"))
        self.assertEqual(self.ask("/", ("Host", "evil.example"), *offer, method="POST", body=b"hello")[0], 403)

    def test_a_client_that_asks_before_its_upload_gets_the_go_ahead(self) -> None:
        with self.connect() as connection:
            head = (
                "POST / HTTP/1.1",
                "Host: localhost",
                "Content-Length: 5",
                "Expect: 100-continue",
                "Connection: close",
            )
            connection.sendall("\r\n".join((*head, "", "")).encode())
            self.assertEqual(connection.recv(4096), b"HTTP/1.1 100 Continue\r\n\r\n")
            connection.sendall(b"hello")
            self.assertTrue(read_all(connection).endswith(b"POST / 5"))
        self.assertIsNone(self.target.requests[0][2]["Expect"])

    def test_an_announced_trailer_does_not_end_the_forwarder(self) -> None:
        client = self.client()
        for _ in range(2):
            self.assertEqual(self.ask("/", ("Trailer", "Expires"), client=client), (200, "GET / 0"))

    def test_an_old_client_gets_an_answer_it_can_read(self) -> None:
        self.target.step.release(3)
        with self.connect() as connection:
            connection.sendall(b"GET /steps HTTP/1.0\r\nHost: localhost\r\n\r\n")
            received = read_all(connection)
        self.assertEqual(received.split(b"\r\n\r\n", 1)[1], b"part 0part 1part 2")

    def test_a_full_accept_queue_is_waited_for(self) -> None:
        self.end(self.target)
        with socket.socket(socket.AF_UNIX) as server, contextlib.ExitStack() as held:
            server.bind(self.path)
            server.listen(0)
            held.enter_context(socket.socket(socket.AF_UNIX)).connect(self.path)
            waiting = self.connect()
            waiting.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
            waiting.settimeout(0.3)
            with self.assertRaises(TimeoutError):
                waiting.recv(1)
            waiting.settimeout(10)
            server.settimeout(10)
            server.accept()[0].close()
            with server.accept()[0] as accepted:
                accepted.recv(4096)
                accepted.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                self.assertRegex(waiting.recv(4096), rb"^HTTP/1.1 200 OK")

    def test_a_forwarder_that_cannot_start_ends(self) -> None:
        for arguments, status, message in (
            ((self.path, str(self.port)), 1, "TokenCrate forwarder: .*EADDRINUSE"),
            ((self.path,), 2, "usage: http-forward.js "),
        ):
            result = subprocess.run(
                ["node", str(FORWARDER), *arguments], capture_output=True, text=True, timeout=30, check=False
            )
            self.assertEqual(result.returncode, status)
            self.assertRegex(result.stderr, f"^{message}")


class UiPortTests(ContentPolicyTests, ForwarderCase):
    # The published port and the listener's are independent.
    ui_port = 4224

    def test_a_request_must_name_the_uis_own_address(self) -> None:
        authorities = [f"{name}:{self.ui_port}" for name in NAMES]
        foreign = [
            f"evil.example:{self.ui_port}",
            f"localhost.evil.example:{self.ui_port}",
            f"127.0.0.2:{self.ui_port}",
            "127.0.0.1:81",
            f"127.0.0.1:{self.port}",
        ]
        (authorities if self.ui_port == 80 else foreign).extend(NAMES)
        for host in authorities:
            self.expect(True, ("Host", host))
            for site in ("none", "same-origin", "same-site", "cross-site"):
                self.expect(site in ("none", "same-origin"), ("Host", host), ("Sec-Fetch-Site", site))
            # To the browser, the names of this machine are different sites.
            for origin in authorities:
                self.expect(True, ("Host", host), ("Origin", f"http://{origin}"), ("Sec-Fetch-Site", "cross-site"))
        for host in foreign:
            self.expect(False, ("Host", host), ("Origin", f"http://{authorities[0]}"))
        for origin in (
            *(f"http://{host}" for host in foreign),
            f"https://{authorities[0]}",
            f"ws://{authorities[0]}",
            authorities[0],
            f"http://{authorities[0]}/",
            f"http://user@{authorities[0]}",
            "null",
            "",
        ):
            for site in ("same-origin", "cross-site"):
                self.expect(False, ("Origin", origin), ("Sec-Fetch-Site", site))

    def test_a_refusal_names_the_address_to_open(self) -> None:
        _, text = self.ask("/", ("Host", "evil.example"))
        self.assertRegex(text, f"; open http://127.0.0.1:{self.ui_port}/\n$")


class UiPort80Tests(UiPortTests):
    ui_port = 80


if __name__ == "__main__":
    unittest.main()
