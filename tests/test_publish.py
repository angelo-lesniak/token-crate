"""Per-session port publishing: the `--publish` parser, the refusals before a
start, the status and containment lines, and the script of the Compose files
(services/agents/port-forward.js)."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests.fake_engine import FakeEngine
from tests.support import SOURCE_ROOT, Scratch, free_port
from tokencrate import TokenCrateError, agents, engine, publish, services, stale, uis
from tokencrate.containers import ROLE_LABEL
from tokencrate.publish import Port

FORWARDER = SOURCE_ROOT / "services" / "agents" / "port-forward.js"


class ParseTests(unittest.TestCase):
    def test_an_entry_is_a_port_or_a_host_and_a_session_port(self) -> None:
        self.assertEqual(publish.parse(["5000"]), (Port(5000, 5000),))
        self.assertEqual(publish.parse(["5000,18888"]), (Port(5000, 5000), Port(18888, 18888)))
        self.assertEqual(publish.parse(["15000:5000,80:8080"]), (Port(15000, 5000), Port(80, 8080)))

    def test_an_invalid_entry_is_refused_by_name(self) -> None:
        for value, entry in (
            ("", ""),
            ("5000,", ""),
            ("0", "0"),
            ("65536", "65536"),
            ("05000", "05000"),
            ("5000:", "5000:"),
            (":5000", ":5000"),
            ("1:2:3", "1:2:3"),
            ("http", "http"),
            ("127.0.0.1:5000:5000", "127.0.0.1:5000:5000"),
            (" 5000", " 5000"),
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(TokenCrateError, f"^--publish entry {entry!r} is not a port"):
                    publish.parse([value])

    def test_repeated_flags_and_lists_add_up_and_a_port_given_twice_is_refused(self) -> None:
        self.assertEqual(publish.parse([]), ())
        self.assertEqual(publish.parse(["5000,5001", "8080:80"]), (Port(5000, 5000), Port(5001, 5001), Port(8080, 80)))
        with self.assertRaisesRegex(TokenCrateError, "^--publish names host port 5000 twice$"):
            publish.parse(["5000", "5000:6000"])
        with self.assertRaisesRegex(TokenCrateError, "^--publish names session port 80 twice$"):
            publish.parse(["8080:80,5000", "9090:80"])

    def test_a_port_where_the_session_reaches_a_service_is_refused(self) -> None:
        for port, service in ((4201, "the model"), (4202, "the judge"), (3128, "the proxy")):
            with (
                self.subTest(port=port),
                self.assertRaisesRegex(TokenCrateError, f"port {port}, .* reaches {service};"),
            ):
                publish.parse([f"9000:{port}"])
            # On the host the number is any other.
            self.assertEqual(publish.parse([f"{port}:9000"]), (Port(port, 9000),))


class CheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.fake = FakeEngine(self.scratch)
        self.engine = self.fake.engine()

    def test_a_host_port_the_user_may_not_bind_is_refused(self) -> None:
        with (
            patch.object(engine.socket, "socket") as socket_type,
            self.assertRaisesRegex(
                TokenCrateError,
                r"^cannot use host port 80: \[Errno 13\] Permission denied, as for a port below "
                "net.ipv4.ip_unprivileged_port_start; choose a higher one$",
            ),
        ):
            bind = socket_type.return_value.__enter__.return_value.bind
            bind.side_effect = PermissionError(13, "Permission denied")
            publish.check(self.engine, publish.parse(["80:8080"]))

    def test_an_occupied_port_is_refused_naming_the_container_that_holds_it(self) -> None:
        port = free_port()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", port))
            with self.assertRaisesRegex(TokenCrateError, f"cannot use host port {port}: .*; choose another port"):
                publish.check(self.engine, (Port(port, 5000),))
            self.fake.add_ui("web", str(port))
            with self.assertRaisesRegex(
                TokenCrateError, f"host port {port} belongs to the container tokencrate-ui-forward-web"
            ):
                publish.check(self.engine, (Port(port, 5000),))
            # A UI that is started again takes its ports from itself.
            publish.check(self.engine, (Port(port, 5000),), "tokencrate-ui-forward-web")

    def test_every_start_sweeps_before_it_checks(self) -> None:
        # What a killed wrapper left still publishes its ports; the same
        # command run again must find them free.
        project = str(self.scratch.project)
        settings = self.engine.settings
        starts = {
            "agent": lambda ports: agents.run_agent(
                settings,
                self.engine,
                None,
                "pi",
                profile="",
                project_dir=project,
                egress="",
                arguments=[],
                ports=ports,
            ),
            "smoke --agent": lambda ports: agents.agent_check(settings, self.engine, None, "", ports=ports),
            # The UI's own host port may be taken on a developer's host.
            "ui": lambda ports: uis.start(
                settings, self.engine, None, "pi-web", "", project, port=str(free_port()), ports=ports
            ),
        }
        for command, run in starts.items():
            order = Mock()
            order.check.side_effect = TokenCrateError("checked")
            with (
                self.subTest(command=command),
                patch.object(stale, "sweep", order.sweep),
                patch.object(publish, "check", order.check),
                self.assertRaisesRegex(TokenCrateError, "^checked$"),
            ):
                run((Port(5000, 5000),))
            self.assertEqual([name for name, _, _ in order.mock_calls], ["sweep", "check"], command)


def publisher(session: str, **ports: str) -> dict:
    """A publisher as `inspect` shows it: `ports` maps `p<session port>` to
    the host port."""
    table = {f"{port[1:]}/tcp": [{"HostIp": "127.0.0.1", "HostPort": host}] for port, host in ports.items()}
    return {
        "Name": f"/tokencrate-publish-{session}",
        "State": {"Status": "running"},
        "Config": {"Labels": {ROLE_LABEL: "publish", services.SESSION_LABEL: session}},
        "NetworkSettings": {"Ports": table},
    }


class ReportTests(unittest.TestCase):
    def test_status_names_each_session_and_its_ports(self) -> None:
        found = [publisher("ui-publish-x", p5000="47020"), publisher("agent-1", p5000="5000", p80="18080")]
        listing = Mock()
        listing.containers.return_value = found
        with contextlib.redirect_stdout(io.StringIO()) as out:
            publish.print_status(listing)
        self.assertEqual(
            out.getvalue().splitlines(),
            [
                "Published for tokencrate-agent-1: 127.0.0.1:18080 -> 80, 127.0.0.1:5000 -> 5000 (running)",
                "Published for tokencrate-ui-publish-x: 127.0.0.1:47020 -> 5000 (running)",
            ],
        )

    def test_the_host_findings_count_what_failed(self) -> None:
        ports = (Port(5000, 5000), Port(18080, 80))
        wide = publisher("agent-1", p5000="5000")
        wide["NetworkSettings"]["Ports"]["5000/tcp"].append({"HostIp": "0.0.0.0", "HostPort": "5000"})
        for item, wanted, reached, failures, line in (
            (publisher("agent-1", p5000="5000", p80="18080"), ports, {5000, 18080}, 0, "[ok] the engine publishes"),
            (
                publisher("agent-1", p5000="5000", p80="18080"),
                ports,
                {5000},
                1,
                "[fail] the host did not reach session port 80 at 127.0.0.1:18080",
            ),
            (wide, ports[:1], {5000}, 1, "[fail] the engine publishes host port 5000 as"),
            (publisher("agent-1"), ports[:1], {5000}, 1, "[fail] the engine publishes host port 5000 as nothing"),
        ):
            with self.subTest(line=line), contextlib.redirect_stdout(io.StringIO()) as out:
                listing = Mock()
                listing.containers.return_value = [item]
                self.assertEqual(publish.host_findings(listing, "agent-1", wanted, reached), failures)
                self.assertIn(line, out.getvalue())

    def test_the_host_probe_reaches_a_port_that_answers_as_the_check_does(self) -> None:
        port, silent = Port(free_port(), 5000), Port(free_port(), 5001)
        with socket.create_server(("127.0.0.1", port.host)) as server, publish.host_probe((port, silent)) as reached:
            client, _ = server.accept()
            with client:
                self.assertEqual(client.recv(256), f"{publish.CHECK_GREETING}\n".encode())
                client.sendall(f"{publish.CHECK_GREETING} 5000\n".encode())
            deadline = time.monotonic() + 5
            while not reached and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(reached, {port.host})


# The forwarder listens on all addresses; the stub moves that to 127.0.0.1
# so the test opens nothing beyond loopback, and fails a listen elsewhere.
# FAKE_CIDR gives the container that one address and subnet instead of
# the machine's, where loopback's 127.0.0.0/8 holds the test's target.
# FAKE_NETWORKS (`interface=address/bits,...`, `lo` internal) gives it
# several, and FAKE_ROUTE names the interface of its default route (`!`: the
# route table cannot be read; empty: it has no default route). FAKE_HOSTS (`name=address,...`) is the
# engine's resolver; any other name is not found.
CONTAINER = """
const dns = require("dns");
const fs = require("fs");
const net = require("net");
const os = require("os");
if (process.env.FAKE_HOSTS !== undefined) {
  const hosts = Object.fromEntries(process.env.FAKE_HOSTS.split(",").filter(Boolean).map((e) => e.split("=")));
  const lookup = dns.lookup;
  dns.lookup = (name, options, callback) =>
    net.isIP(name)
      ? lookup(name, options, callback)
      : hosts[name]
        ? callback(null, hosts[name], 4)
        : callback(Object.assign(new Error(name), { code: "ENOTFOUND" }));
}
if (process.env.FAKE_CIDR) {
  const [address] = process.env.FAKE_CIDR.split("/");
  os.networkInterfaces = () => ({
    eth0: [{ address, cidr: process.env.FAKE_CIDR, family: "IPv4", internal: false }],
  });
}
if (process.env.FAKE_NETWORKS) {
  const entries = process.env.FAKE_NETWORKS.split(",").map((entry) => entry.split("="));
  os.networkInterfaces = () =>
    Object.fromEntries(
      entries.map(([name, cidr]) => {
        const address = cidr.split("/")[0];
        return [name, [{ address, cidr, family: "IPv4", internal: name === "lo" }]];
      }),
    );
}
if (process.env.FAKE_ROUTE !== undefined) {
  const read = fs.readFileSync;
  fs.readFileSync = (path, ...rest) => {
    if (path !== "/proc/net/route") return read(path, ...rest);
    if (process.env.FAKE_ROUTE === "!") throw new Error("EACCES");
    if (process.env.FAKE_ROUTE === "") return `Iface\tDestination\tGateway\n`;
    return `Iface\tDestination\tGateway\n${process.env.FAKE_ROUTE}\t00000000\t0102007F\n`;
  };
}
const listen = net.Server.prototype.listen;
net.Server.prototype.listen = function (port, host, ...rest) {
  if (host !== "0.0.0.0") throw new Error(`listens on ${host}`);
  return listen.call(this, port, "127.0.0.1", ...rest);
};
"""


def run_forwarder(test: unittest.TestCase, target: str, pairs: str, **extra: str) -> subprocess.Popen:
    directory = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, directory)
    stub = Path(directory) / "container.js"
    stub.write_text(CONTAINER)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("TOKENCRATE_")}
    return subprocess.Popen(
        ["node", "--require", str(stub), str(FORWARDER)],
        env={**environment, "TOKENCRATE_PUBLISH_TARGET": target, "TOKENCRATE_PUBLISH": pairs, **extra},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@unittest.skipUnless(shutil.which("node"), "node is required to run the forwarder")
class ForwarderTests(unittest.TestCase):
    def start(self, target: str = "127.0.1.3", at: str = "127.0.1.3", **extra: str) -> None:
        self.port = free_port()
        # The target: an echo server on its own address, on the port the
        # forwarder listens on as well.
        self.session = socket.create_server((at, self.port))
        self.addCleanup(self.close_target)
        threading.Thread(target=self.echo, daemon=True).start()
        self.forwarder = run_forwarder(self, target, f"47000:{self.port}", **extra)
        self.addCleanup(self.stop)
        deadline = time.monotonic() + 10
        while not self.listening():
            self.assertIsNone(self.forwarder.poll(), "the forwarder exited")
            self.assertLess(time.monotonic(), deadline, "the forwarder does not listen")
            time.sleep(0.05)

    def close_target(self) -> None:
        # A thread that waits in accept() keeps a closed listener open.
        with contextlib.suppress(OSError):
            self.session.shutdown(socket.SHUT_RDWR)
        self.session.close()

    def stop(self) -> None:
        self.forwarder.kill()
        self.forwarder.communicate()

    def echo(self) -> None:
        while True:
            try:
                client, _ = self.session.accept()
            except OSError:
                return
            with client:
                data = b""
                try:
                    while chunk := client.recv(4096):
                        data += chunk
                    # The client half-closed; the answer still reaches it.
                    client.sendall(b"echo:" + data)
                except OSError:
                    pass

    def listening(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                return True
        except OSError:
            return False

    def exchange(self, request: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as client:
            try:
                client.sendall(request)
                client.shutdown(socket.SHUT_WR)
                received = b""
                while chunk := client.recv(65536):
                    received += chunk
            except ConnectionResetError:
                return b""
        return received

    def test_it_forwards_bytes_both_ways_with_half_close(self) -> None:
        self.start()
        request = b"GET / HTTP/1.1\r\n\r\n" * 1000
        self.assertEqual(self.exchange(request), b"echo:" + request)

    def test_a_target_that_does_not_answer_closes_the_client(self) -> None:
        self.start()
        self.close_target()
        self.assertEqual(self.exchange(b"x"), b"")

    def test_a_target_that_became_its_own_address_is_not_dialled(self) -> None:
        self.start(FAKE_CIDR="127.0.1.3/8")
        self.assertEqual(self.exchange(b"x"), b"")

    def test_nothing_is_dialled_before_the_forwarder_joins_its_targets_network(self) -> None:
        # On port-publish alone the target's address lies outside every
        # subnet of the container, and would leave by that network's route.
        self.start(FAKE_CIDR="10.89.8.2/24")
        self.assertEqual(self.exchange(b"x"), b"")

    # A model service's forwarder (compose.yaml): eth0 is the default
    # network with the default route, eth1 is `model`.
    MODEL = {"FAKE_NETWORKS": "lo=127.0.0.1/8,eth0=127.0.2.9/24,eth1=127.0.1.9/24", "FAKE_ROUTE": "eth0"}

    def test_a_named_target_is_looked_up_for_each_connection(self) -> None:
        # Its port has no host part.
        self.start("llama", FAKE_HOSTS="llama=127.0.1.3", **self.MODEL)
        self.assertEqual(self.exchange(b"x"), b"echo:x")
        self.assertEqual(self.exchange(b"y"), b"echo:y")

    def test_a_name_is_dialled_only_on_the_network_without_the_default_route(self) -> None:
        # Whoever answers the name, an upstream resolver while llama is gone
        # included: a peer on the default network, its gateway (the host on
        # Docker), loopback (which would loop into the forwarder itself),
        # and a public address are not dialled, though an echo server waits
        # at each of the first three.
        for answer in ("127.0.2.3", "127.0.2.1", "127.0.0.2", "93.184.216.34"):
            with self.subTest(answer=answer):
                self.start(
                    "llama",
                    at=answer if answer.startswith("127.") else "127.0.1.3",
                    FAKE_HOSTS=f"llama={answer}",
                    **self.MODEL,
                )
                self.assertEqual(self.exchange(b"x"), b"")
                self.stop()
                self.session.close()

    def test_a_name_not_found_or_a_route_table_unread_or_without_a_default_dials_nothing(self) -> None:
        # Without a default route no interface can be told from `model`,
        # so a name is dialled nowhere, its answer on `model` included.
        for extra in ({"FAKE_HOSTS": ""}, {"FAKE_ROUTE": "!"}, {"FAKE_ROUTE": ""}):
            with self.subTest(**extra):
                self.start("llama", **{"FAKE_HOSTS": "llama=127.0.1.3", **self.MODEL, **extra})
                self.assertEqual(self.exchange(b"x"), b"")
                self.stop()
                self.session.close()

    def test_a_target_that_is_neither_an_address_nor_a_name_is_refused(self) -> None:
        for target in ("", "tokencrate_agent", "llama.example.com", "10.89.0.300"):
            with self.subTest(target=target):
                forwarder = run_forwarder(self, target, "47000:5000")
                _, error = forwarder.communicate(timeout=10)
                self.assertEqual(forwarder.returncode, 2, error)


if __name__ == "__main__":
    unittest.main()
