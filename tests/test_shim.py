"""The shim (services/agents/shim.js), which joins loopback ports and Unix
sockets, the proxy's start script that runs it beside Squid
(services/egress/proxy-start.sh), and the name files of a container without
a network. The tests run the real scripts; Squid is a stand-in."""

from __future__ import annotations

import contextlib
import hashlib
import os
import queue
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path

from tests.support import SOURCE_ROOT, free_port, tool_path

SHIM = SOURCE_ROOT / "services" / "agents" / "shim.js"
PROXY_START = SOURCE_ROOT / "services" / "egress" / "proxy-start.sh"
Handler = Callable[[socket.socket], None]

# Runs a command that gets SIGTERM when this process dies (prctl option 1,
# PR_SET_PDEATHSIG), so a killed test run leaves neither a shim nor a proxy.
TIED = (
    sys.executable,
    "-ISc",
    "import ctypes, os, sys; ctypes.CDLL(None).prctl(1, 15); os.execvp(sys.argv[1], sys.argv[1:])",
)

# Binds the source port of every connection to its target's port, which
# the kernel does by chance when the target port is a free ephemeral one.
SELF_CONNECT = """\
const net = require("node:net");
const connect = net.connect;
net.connect = (options) => connect({ ...options, localPort: options.port });
"""

# Listens where session.conf would make Squid listen, answers every
# connection with a line, and records its shutdown.
SQUID = """\
#!{python}
import os, signal, socket, sys
def stop(*_):
    open({directory!r} + "/squid.stopped", "w").close()
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
open({directory!r} + "/squid.args", "w").write(" ".join(sys.argv[1:]))
if os.path.exists({directory!r} + "/squid.broken"):
    sys.exit(3)
server = socket.create_server(("127.0.0.1", {port}))
while True:
    client, _ = server.accept()
    print("asked", file=open({directory!r} + "/squid.clients", "a"))
    with client:
        client.sendall(b"squid")
"""


def wait_until(condition: Callable[[], object], what: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out: {what}")
        time.sleep(0.01)


def read_all(connection: socket.socket) -> bytes:
    received = bytearray()
    while chunk := connection.recv(1 << 16):
        received += chunk
    return bytes(received)


def read_slowly(connection: socket.socket, pause: float = 0.001) -> bytes:
    """Read slower than the shim forwards, so that it holds the rest."""
    received = bytearray()
    while chunk := connection.recv(1 << 16):
        received += chunk
        time.sleep(pause)
    return bytes(received)


def reset(connection: socket.socket) -> None:
    """Close with a TCP reset, the way a killed peer with unread data does."""
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    connection.close()


def echo(connection: socket.socket) -> None:
    """Answers once the client half-closed."""
    connection.sendall(b"echo:" + read_all(connection))


class ShimCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.socket = str(self.directory / "a.sock")
        self.port = free_port()

    def shim(self, *specs: str, node: tuple[str, ...] = ()) -> subprocess.Popen:
        """A running shim whose listeners are all up."""
        process = subprocess.Popen(
            [*TIED, "node", *node, str(SHIM), *specs], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        lines = {process.stdout.readline() for _ in specs}
        self.assertEqual(lines, {f"TokenCrate shim: {spec}\n" for spec in specs})
        return process

    def serve(self, address: str | tuple[str, int], handler: Handler, backlog: int = 128) -> socket.socket:
        """A server on a Unix socket path or a TCP address, a thread per connection."""
        if isinstance(address, str):
            server = socket.socket(socket.AF_UNIX)
            server.bind(address)
            server.listen(backlog)
        else:
            family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
            server = socket.create_server(address, family=family, backlog=backlog)
        self.addCleanup(server.close)

        def handle(connection: socket.socket) -> None:
            # A test may close or reset the connection itself.
            with connection, contextlib.suppress(OSError):
                connection.settimeout(10)
                handler(connection)

        def accept() -> None:
            with contextlib.suppress(OSError):
                while True:
                    threading.Thread(target=handle, args=(server.accept()[0],), daemon=True).start()

        threading.Thread(target=accept, daemon=True).start()
        return server

    def connect(self, address: str | tuple[str, int] | None = None) -> socket.socket:
        address = address or ("127.0.0.1", self.port)
        connection = socket.socket(socket.AF_UNIX if isinstance(address, str) else socket.AF_INET)
        self.addCleanup(connection.close)
        connection.settimeout(10)
        connection.connect(address)
        return connection

    def exchange(self, request: bytes, address: str | tuple[str, int] | None = None) -> bytes:
        connection = self.connect(address)
        connection.sendall(request)
        connection.shutdown(socket.SHUT_WR)
        return read_all(connection)


@unittest.skipUnless(shutil.which("node"), "node is required to run the shim")
class ShimTests(ShimCase):
    def test_in_joins_a_loopback_port_to_a_socket(self) -> None:
        self.serve(self.socket, echo)
        self.shim(f"in:{self.port}={self.socket}")
        self.assertEqual(self.exchange(b"x"), b"echo:x")
        with self.assertRaises(ConnectionRefusedError):
            self.connect(("127.0.0.2", self.port))

    def test_pub_listens_on_every_address(self) -> None:
        self.serve(self.socket, echo)
        self.shim(f"pub:{self.port}={self.socket}")
        self.assertEqual(self.exchange(b"x", ("127.0.0.2", self.port)), b"echo:x")

    def test_out_joins_a_socket_to_either_loopback_address(self) -> None:
        self.shim(f"out:{self.socket}={self.port}")
        for host in ("127.0.0.1", "::1"):
            with self.subTest(host=host):
                server = self.serve((host, self.port), echo)
                self.assertEqual(self.exchange(b"x", self.socket), b"echo:x")
                server.shutdown(socket.SHUT_RDWR)
                server.close()
                # Nothing listens now; the next server is reached again.
                self.assertEqual(read_all(self.connect(self.socket)), b"")

    def test_a_published_port_crosses_two_shims_unchanged_with_half_close(self) -> None:
        app = free_port()
        self.serve(("127.0.0.1", app), echo)
        self.shim(f"out:{self.socket}={app}")
        self.shim(f"pub:{self.port}={self.socket}")
        request = os.urandom(5 << 20)
        connection = self.connect()
        answer: list[bytes] = []
        reader = threading.Thread(target=lambda: answer.append(read_all(connection)))
        reader.start()
        connection.sendall(request)
        connection.shutdown(socket.SHUT_WR)
        reader.join(10)
        self.assertEqual(hashlib.sha256(answer[0]).digest(), hashlib.sha256(b"echo:" + request).digest())

    def test_the_client_may_answer_after_the_server_ended(self) -> None:
        received: list[bytes] = []

        def handler(connection: socket.socket) -> None:
            connection.sendall(b"bye")
            connection.shutdown(socket.SHUT_WR)
            received.append(read_slowly(connection))

        self.serve(self.socket, handler)
        self.shim(f"in:{self.port}={self.socket}")
        connection = self.connect()
        self.assertEqual(read_all(connection), b"bye")
        late = os.urandom(4 << 20)
        connection.sendall(late)
        connection.shutdown(socket.SHUT_WR)
        wait_until(lambda: received, "the server's end of input")
        self.assertTrue(received == [late], "the server missed a part")

    def test_a_slow_server_gets_the_whole_upload_of_a_closed_client(self) -> None:
        # The answer ended first, so the client's close ends both its
        # directions while the shim still holds the tail of the upload. How
        # long that tail is depends on the length, so several are tried.
        lengths = [(1 << 20) + 15_000 * number for number in range(16)]
        received: queue.Queue[int] = queue.Queue()

        def handler(connection: socket.socket) -> None:
            connection.shutdown(socket.SHUT_WR)
            time.sleep(0.2)
            received.put(len(read_slowly(connection, 0.005)))

        self.serve(self.socket, handler)
        self.shim(f"in:{self.port}={self.socket}")
        for length in lengths:
            connection = self.connect()
            self.assertEqual(read_all(connection), b"")
            connection.sendall(bytes(length))
            connection.close()
        self.assertEqual(sorted(received.get(timeout=10) for _ in lengths), lengths)

    def test_a_stale_socket_file_is_replaced(self) -> None:
        self.serve(("127.0.0.1", self.port), echo)
        killed = self.shim(f"out:{self.socket}={self.port}")
        killed.kill()
        killed.wait()
        self.assertTrue(os.path.exists(self.socket))
        self.shim(f"out:{self.socket}={self.port}")
        self.assertEqual(self.exchange(b"x", self.socket), b"echo:x")

    def test_a_listener_that_cannot_bind_ends_the_shim(self) -> None:
        taken = self.serve(("127.0.0.1", 0), echo).getsockname()[1]
        (self.directory / "directory").mkdir()
        for spec in (
            f"in:{taken}={self.socket}",
            f"pub:{taken}={self.socket}",
            f"out:{self.directory}/directory={taken}",
            f"out:{self.directory}/missing/a.sock={taken}",
            f"out:{self.directory}/{'x' * 120}={taken}",
        ):
            with self.subTest(spec=spec):
                done = self.run_shim(f"in:{self.port}={self.socket}", spec)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn(f"TokenCrate shim: {spec}: ", done.stderr)
                self.assertEqual(done.stderr.count("\n"), 1, done.stderr)

    def test_a_wrong_spec_is_refused(self) -> None:
        for specs in (
            (),
            ("",),
            ("in:0=/a.sock",),
            ("in:65536=/a.sock",),
            ("in:80=a.sock",),
            ("out:a.sock=80",),
            ("out:/a.sock=",),
            ("pub:80=/a.sock", "tcp:80=/a.sock"),
        ):
            with self.subTest(specs=specs):
                done = self.run_shim(*specs)
                self.assertEqual((done.returncode, done.stdout), (2, ""))
                self.assertIn("usage: shim.js", done.stderr)

    def run_shim(self, *specs: str) -> subprocess.CompletedProcess:
        return subprocess.run(["node", str(SHIM), *specs], capture_output=True, text=True, timeout=10)

    def test_a_missing_server_resets_the_client_and_is_found_when_it_starts(self) -> None:
        self.shim(f"in:{self.port}={self.socket}")
        with self.assertRaises(ConnectionResetError):
            self.connect().recv(1)
        server = self.serve(self.socket, echo)
        self.assertEqual(self.exchange(b"x"), b"echo:x")
        # A server that was killed leaves its file; its successor replaces it.
        server.shutdown(socket.SHUT_RDWR)
        server.close()
        with self.assertRaises(ConnectionResetError):
            self.connect().recv(1)
        os.unlink(self.socket)
        self.serve(self.socket, echo)
        self.assertEqual(self.exchange(b"x"), b"echo:x")

    def test_a_server_that_vanishes_mid_stream_is_no_clean_end(self) -> None:
        def vanish(connection: socket.socket) -> None:
            # Closed with the client's bytes unread, as a killed server does.
            connection.recv(1)
            connection.sendall(b"partial")

        self.serve(self.socket, vanish)
        self.shim(f"in:{self.port}={self.socket}")
        idle = self.connect()
        connection = self.connect()
        connection.sendall(b"request")
        with self.assertRaises(ConnectionResetError):
            read_all(connection)
        # The other connection is untouched.
        idle.sendall(b"request")
        self.assertEqual(idle.recv(7), b"partial")

    def test_a_reset_server_ends_the_client_of_a_socket(self) -> None:
        def vanish(connection: socket.socket) -> None:
            connection.sendall(b"partial")
            connection.recv(1)
            reset(connection)

        self.serve(("127.0.0.1", self.port), vanish)
        self.shim(f"out:{self.socket}={self.port}")
        connection = self.connect(self.socket)
        self.assertEqual(connection.recv(7), b"partial")
        connection.sendall(b"x")
        self.assertEqual(read_all(connection), b"")

    def test_a_client_that_vanishes_mid_stream_stops_the_server(self) -> None:
        stopped = threading.Semaphore(0)

        def stream(connection: socket.socket) -> None:
            try:
                while True:
                    connection.sendall(b"token " * 1000)
            except (BrokenPipeError, ConnectionResetError):
                stopped.release()

        app = free_port()
        self.serve(self.socket, stream)
        self.serve(("127.0.0.1", app), stream)
        published = str(self.directory / "b.sock")
        self.shim(f"in:{self.port}={self.socket}", f"out:{published}={app}")
        for address in (("127.0.0.1", self.port), published):
            for close in (reset, socket.socket.close):
                with self.subTest(address=address, close=close.__name__):
                    connection = self.connect(address)
                    connection.recv(1000)
                    close(connection)
                    self.assertTrue(stopped.acquire(timeout=5), "the server still streams")

    def test_a_client_that_leaves_ends_a_silent_servers_input(self) -> None:
        # A model that still reads the prompt sends nothing; it notices a
        # gone client by the end of its input.
        ended = threading.Event()

        def silent(connection: socket.socket) -> None:
            read_all(connection)
            ended.set()

        self.serve(self.socket, silent)
        self.shim(f"in:{self.port}={self.socket}")
        connection = self.connect()
        connection.sendall(b"prompt")
        connection.close()
        self.assertTrue(ended.wait(5), "the server never saw the client leave")

    def test_a_slow_reader_holds_the_server_back(self) -> None:
        size, block = 64 << 20, os.urandom(1 << 20)
        sent = 0

        def stream(connection: socket.socket) -> None:
            nonlocal sent
            while sent < size:
                connection.sendall(block)
                sent += len(block)

        self.serve(self.socket, stream)
        self.shim(f"in:{self.port}={self.socket}")
        connection = self.connect()
        seen = -1
        while sent != seen or sent == 0:
            seen = sent
            time.sleep(0.2)
        self.assertLess(sent, size // 2, "the shim holds the answer instead of the server")
        expected = hashlib.sha256(block * (size // len(block))).digest()
        self.assertEqual(hashlib.sha256(read_all(connection)).digest(), expected)

    def test_a_slow_reader_gets_the_whole_answer_of_a_closed_server(self) -> None:
        # Both directions of the server have ended while the shim still holds
        # the last bytes for a client that does not read yet. That takes an
        # answer slightly longer than the kernel buffers before the client:
        # the first connection measures all buffers on the way, the others
        # try the lengths below that.
        block = bytes(1 << 20)
        closed: queue.Queue[int] = queue.Queue()
        lengths: queue.Queue[int] = queue.Queue()

        def handler(connection: socket.socket) -> None:
            read_all(connection)
            left = lengths.get()
            connection.settimeout(0.2)
            sent = 0
            with contextlib.suppress(TimeoutError):
                while sent < left:
                    sent += connection.send(block[: left - sent])
            connection.close()
            closed.put(sent)

        def ask(length: int) -> tuple[socket.socket, int]:
            lengths.put(length)
            connection = self.connect()
            connection.shutdown(socket.SHUT_WR)
            return connection, closed.get(timeout=10)

        self.serve(self.socket, handler)
        self.shim(f"in:{self.port}={self.socket}")
        full, capacity = ask(1 << 30)
        answers = [(full, capacity), *(ask(capacity - less) for less in range(1000, 800_000, 25_000))]
        time.sleep(0.1)
        for connection, sent in answers:
            self.assertEqual(len(read_all(connection)), sent)

    def test_input_after_the_whole_answer_is_dropped_without_a_reset(self) -> None:
        def handler(connection: socket.socket) -> None:
            connection.recv(1)
            connection.sendall(b"answer")

        self.serve(self.socket, handler)
        self.shim(f"in:{self.port}={self.socket}")
        connection = self.connect()
        connection.sendall(b"x")
        self.assertEqual(read_all(connection), b"answer")
        # A reset would fail the send after the one that caused it.
        for _ in range(5):
            connection.sendall(b"more")
            time.sleep(0.02)

    def test_a_hundred_parallel_connections(self) -> None:
        together = threading.Barrier(100)

        def handler(connection: socket.socket) -> None:
            # Every connection is open at once before the first answer.
            together.wait(10)
            echo(connection)

        self.serve(self.socket, handler)
        self.shim(f"in:{self.port}={self.socket}")
        connections = [self.connect() for _ in range(100)]
        for number, connection in enumerate(connections):
            connection.sendall(b"%d" % number * 5000)
            connection.shutdown(socket.SHUT_WR)
        for number, connection in enumerate(connections):
            self.assertEqual(read_all(connection), b"echo:" + b"%d" % number * 5000)

    def test_a_full_accept_queue_is_waited_for(self) -> None:
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(self.socket)
        server.listen(0)
        self.shim(f"in:{self.port}={self.socket}")
        connections = [self.connect() for _ in range(5)]
        for connection in connections:
            connection.sendall(b"x")
            connection.shutdown(socket.SHUT_WR)
        # Nothing accepts yet: the queue is full and nobody was turned away.
        connections[-1].settimeout(0.2)
        with self.assertRaises(TimeoutError):
            connections[-1].recv(1)
        connections[-1].settimeout(10)
        server.settimeout(10)
        for _ in connections:
            accepted, _ = server.accept()
            with accepted:
                echo(accepted)
        self.assertEqual([read_all(connection) for connection in connections], [b"echo:x"] * 5)

    def test_a_connection_to_itself_is_no_server(self) -> None:
        stub = self.directory / "self-connect.js"
        stub.write_text(SELF_CONNECT)
        self.shim(f"out:{self.socket}={self.port}", node=("--require", str(stub)))
        connection = self.connect(self.socket)
        # The shim may have closed already.
        with contextlib.suppress(BrokenPipeError):
            connection.sendall(b"x")
        try:
            self.assertEqual(read_all(connection), b"")
        except ConnectionResetError:
            pass


@unittest.skipUnless(shutil.which("node"), "node is required to run the shim")
class ProxyStartTests(ShimCase):
    def setUp(self) -> None:
        super().setUp()
        self.spec = f"out:{self.socket}={self.port}"
        self.path = tool_path(self.directory / "bin", "bash", "node", "rm", "sleep")
        squid = self.directory / "bin" / "squid"
        squid.write_text(SQUID.format(python=sys.executable, directory=str(self.directory), port=self.port))
        squid.chmod(0o755)
        (self.directory / "etc/tokencrate").mkdir(parents=True)
        (self.directory / "etc/tokencrate/shim.js").symlink_to(SHIM)

    def start(self, *arguments: str) -> subprocess.Popen:
        process = subprocess.Popen(
            [*TIED, "bash", str(PROXY_START), *arguments],
            env={"PATH": self.path, "TOKENCRATE_PREFIX": str(self.directory)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.addCleanup(process.communicate)
        self.addCleanup(self.kill_group, process.pid)
        return process

    @staticmethod
    def kill_group(group: int) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(group, signal.SIGKILL)

    def ready(self) -> subprocess.Popen:
        process = self.start(self.spec)
        # The script sees the shim's socket before or after the shim's own line.
        lines = {process.stdout.readline() for _ in range(2)}
        self.assertEqual(lines, {f"TokenCrate shim: {self.spec}\n", "TokenCrate proxy: ready\n"})
        return process

    def ended(self, process: subprocess.Popen, status: int, message: str) -> None:
        """The script ended with `status` and left no process behind."""
        _, errors = process.communicate(timeout=10)
        self.assertEqual(process.returncode, status, errors)
        self.assertIn(message, errors)
        with self.assertRaises(ProcessLookupError):
            os.killpg(process.pid, 0)

    def child(self, process: subprocess.Popen, name: str) -> int:
        for pid in Path(f"/proc/{process.pid}/task/{process.pid}/children").read_text().split():
            if name in Path(f"/proc/{pid}/cmdline").read_text():
                return int(pid)
        raise AssertionError(f"the script runs no {name}")

    def test_ready_means_that_the_socket_reaches_squid(self) -> None:
        # An earlier shim's socket file must not pass for the new one.
        with contextlib.closing(socket.socket(socket.AF_UNIX)) as stale:
            stale.bind(self.socket)
        process = self.start(self.spec)
        while process.stdout.readline() != "TokenCrate proxy: ready\n":
            self.assertIsNone(process.poll())
        self.assertEqual(self.exchange(b"", self.socket), b"squid")
        # The one client: a probe of the script's own would be a line in the session's log.
        self.assertEqual((self.directory / "squid.clients").read_text(), "asked\n")
        self.assertEqual(
            (self.directory / "squid.args").read_text(), f"-N -f {self.directory}/etc/tokencrate/egress/squid.conf"
        )

    def test_it_ends_when_squid_dies(self) -> None:
        process = self.ready()
        os.kill(self.child(process, "bin/squid"), signal.SIGKILL)
        self.ended(process, 1, "TokenCrate proxy: Squid ended")

    def test_it_ends_when_the_shim_dies(self) -> None:
        process = self.ready()
        os.kill(self.child(process, "shim.js"), signal.SIGKILL)
        self.ended(process, 1, "TokenCrate proxy: the shim ended")
        self.assertTrue((self.directory / "squid.stopped").exists(), "Squid was not asked to stop")

    def test_a_stop_reaches_squid(self) -> None:
        process = self.ready()
        process.terminate()
        self.ended(process, 0, "")
        self.assertTrue((self.directory / "squid.stopped").exists(), "Squid was not asked to stop")

    def test_it_ends_when_either_cannot_start(self) -> None:
        (self.directory / "squid.broken").touch()
        self.ended(self.start(self.spec), 1, "Squid ended before it was ready")
        (self.directory / "squid.broken").unlink()
        self.ended(
            self.start(f"out:{self.directory}/missing/a.sock={self.port}"), 1, "the shim ended before it was ready"
        )

    def test_it_takes_one_out_spec(self) -> None:
        for arguments in ((), ("in:3128=/a.sock",), ("out:a.sock=3128",), (self.spec, self.spec)):
            with self.subTest(arguments=arguments):
                self.ended(self.start(*arguments), 1, "usage: proxy-start.sh")


class NameFileTests(unittest.TestCase):
    """What a container without a network mounts over /etc/hosts and
    /etc/resolv.conf."""

    def test_the_services_and_localhost_are_ipv4_loopback_alone(self) -> None:
        # With a `::1 localhost` entry a client could try ::1 first, where
        # the shim does not listen.
        text = (SOURCE_ROOT / "services/agents/hosts").read_text()
        self.assertEqual(text.split(), ["127.0.0.1", "localhost", "llama", "judge"])

    def test_no_nameserver_is_named(self) -> None:
        self.assertEqual((SOURCE_ROOT / "services/agents/resolv.conf").read_text(), "")


if __name__ == "__main__":
    unittest.main()
