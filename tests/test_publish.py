"""Per-session port publishing: the `--publish` parser, the refusals before a
start, the forwarder's lifecycle around a session, the status
and containment lines, and the forwarder script itself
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
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from tests.support import SOURCE_ROOT, Scratch, free_port
from tokencrate import TokenCrateError, agents, engine, env, publish, stale, uis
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


def forwarder(name: str = "tokencrate-publish-agent-1", **ports: str) -> dict:
    """A forwarder as `inspect` shows it: `ports` maps `p<session port>` to
    the host port."""
    return {
        "Name": f"/{name}",
        "State": {"Status": "running"},
        "Config": {"Labels": {engine.SERVICE_LABEL: publish.SERVICE}},
        "NetworkSettings": {
            "Ports": {
                f"{session[1:]}/tcp": [{"HostIp": "127.0.0.1", "HostPort": host}] for session, host in ports.items()
            },
            "Networks": {
                "tokencrate_port-publish": {"IPAddress": "10.89.8.2"},
                "tokencrate_agents": {"IPAddress": "10.89.3.4"},
            },
        },
    }


class EngineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.settings = env.load(self.scratch.root, self.scratch.environment())
        self.docker = engine.Engine("docker", self.settings)


class CheckTests(EngineTestCase):
    def test_rootless_podman_refuses_a_session_port_no_container_process_may_listen_on(self) -> None:
        podman = engine.Engine("podman", self.settings)
        with patch.object(podman, "require_port") as require:
            with self.assertRaisesRegex(TokenCrateError, "^session port 80 is below 1024"):
                publish.check(podman, publish.parse(["8080:80"]))
            require.assert_not_called()
            publish.check(podman, publish.parse(["8080"]))
        require.assert_called_once_with("", "8080")

    def test_docker_serves_low_session_ports(self) -> None:
        with patch.object(self.docker, "require_port") as require:
            publish.check(self.docker, publish.parse(["18080:80"]))
        require.assert_called_once_with("", "18080")

    def test_a_host_port_the_user_may_not_bind_is_refused_on_either_engine(self) -> None:
        for name in ("docker", "podman"):
            with (
                self.subTest(engine=name),
                patch.object(engine.socket, "socket") as socket_type,
                patch.object(engine.Engine, "containers", return_value=[]),
                self.assertRaisesRegex(
                    TokenCrateError,
                    r"^cannot use host port 80: \[Errno 13\] Permission denied, as for a port below "
                    "net.ipv4.ip_unprivileged_port_start; choose a higher one$",
                ),
            ):
                bind = socket_type.return_value.__enter__.return_value.bind
                bind.side_effect = PermissionError(13, "Permission denied")
                publish.check(engine.Engine(name, self.settings), publish.parse(["80:8080"]))

    def test_an_occupied_port_is_refused_naming_the_container_that_holds_it(self) -> None:
        port = str(free_port())
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", int(port)))
            with patch.object(self.docker, "containers", return_value=[forwarder(p5000=port)]):
                with self.assertRaisesRegex(
                    TokenCrateError, f"host port {port} belongs to the container tokencrate-publish-agent-1"
                ):
                    publish.check(self.docker, (Port(int(port), 5000),))
            with patch.object(self.docker, "containers", return_value=[]):
                with self.assertRaisesRegex(TokenCrateError, f"cannot use host port {port}: .*; choose another port"):
                    publish.check(self.docker, (Port(int(port), 5000),))


class StatusTests(EngineTestCase):
    def test_status_names_each_target_and_its_ports(self) -> None:
        other = {"Name": "/tokencrate-llama-1", "Config": {"Labels": {engine.SERVICE_LABEL: "llama"}}}
        ui = forwarder("tokencrate-publish-ui-publish-x", p5000="47020")
        with (
            patch.object(self.docker, "containers", return_value=[other, forwarder(p5000="5000", p80="18080"), ui]),
            patch("builtins.print") as printed,
        ):
            publish.print_status(self.docker)
        self.assertEqual(
            [call.args[0] for call in printed.call_args_list],
            [
                "Published for tokencrate-agent-1: 127.0.0.1:18080 -> 80, 127.0.0.1:5000 -> 5000 (running)",
                # A UI named publish-x keeps its own name.
                "Published for tokencrate-ui-publish-x: 127.0.0.1:47020 -> 5000 (running)",
            ],
        )

    def test_a_session_probes_the_port_publish_side_of_every_running_forwarder(self) -> None:
        with patch.object(self.docker, "containers", return_value=[forwarder(p5000="5000", p80="18080")]):
            self.assertEqual(publish.peer_targets(self.docker), "10.89.8.2:5000 10.89.8.2:80")

    def test_the_host_findings_count_what_failed(self) -> None:
        ports = (Port(5000, 5000), Port(18080, 80))
        with patch.object(self.docker, "containers", return_value=[forwarder(p5000="5000", p80="18080")]):
            with contextlib.redirect_stdout(io.StringIO()) as lines:
                self.assertEqual(publish.host_findings(self.docker, "tokencrate-agent-1", ports, {5000, 18080}), 0)
            self.assertIn("[ok] the engine publishes host port 18080 on 127.0.0.1 alone", lines.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as lines:
                self.assertEqual(publish.host_findings(self.docker, "tokencrate-agent-1", ports, {5000}), 1)
            self.assertIn("[fail] the host did not reach session port 80 at 127.0.0.1:18080", lines.getvalue())
        wide = forwarder(p5000="5000")
        wide["NetworkSettings"]["Ports"]["5000/tcp"].append({"HostIp": "0.0.0.0", "HostPort": "5000"})
        with patch.object(self.docker, "containers", return_value=[wide]):
            with contextlib.redirect_stdout(io.StringIO()) as lines:
                self.assertEqual(publish.host_findings(self.docker, "tokencrate-agent-1", ports[:1], {5000}), 1)
            self.assertIn("[fail] the engine publishes host port 5000 as", lines.getvalue())


class SweepTests(EngineTestCase):
    def test_every_start_sweeps_before_it_checks(self) -> None:
        # A killed wrapper's forwarder still publishes its ports; the same
        # command run again must find them free.
        project = str(self.scratch.project)
        starts = {
            "agent": lambda ports: agents.run_agent(
                self.settings,
                Mock(),
                None,
                "pi",
                profile="",
                project_dir=project,
                egress="",
                arguments=[],
                ports=ports,
            ),
            "smoke --agent": lambda ports: agents.agent_check(
                self.settings, Mock(), None, "pi", "", ui_targets="", ports=ports
            ),
            "ui": lambda ports: uis.start(self.settings, Mock(), None, "pi-web", "", project, ports=ports),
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


class StartTests(unittest.TestCase):
    def test_the_forwarder_starts_on_port_publish_published_on_loopback_then_joins_its_targets_network(self) -> None:
        manager = Mock()
        manager.settings.project_name = "tokencrate"
        ports = publish.parse(["18080:80,5000"])
        publish.start(manager, "tokencrate-agent-1", "agents", "10.89.3.4", ports, {"X": "1"})
        self.assertEqual(
            manager.mock_calls,
            [
                call.compose(
                    "run",
                    "--detach",
                    "--no-deps",
                    "-T",
                    "--publish",
                    "127.0.0.1:18080:80",
                    "--publish",
                    "127.0.0.1:5000:5000",
                    "--name",
                    "tokencrate-publish-agent-1",
                    "port-forward",
                    compose_profiles=("publish",),
                    capture=True,
                    stdin=subprocess.DEVNULL,
                    X="1",
                    TOKENCRATE_PUBLISH_TARGET="10.89.3.4",
                    TOKENCRATE_PUBLISH="18080:80,5000:5000",
                ),
                call.command("network", "connect", "tokencrate_agents", "tokencrate-publish-agent-1", capture=True),
            ],
        )


class LifecycleTests(unittest.TestCase):
    """`publish.forwarder` around a session that the block runs."""

    def setUp(self) -> None:
        self.engine = Mock()
        self.engine.network_address.side_effect = ["", "", "10.89.3.4"]
        self.engine.container_state.return_value = "running"
        self.launch = SimpleNamespace(network=lambda name: "agents", variables={"X": "1"})
        self.ports = (Port(18080, 80),)
        for name in ("start", "remove", "warn"):
            patcher = patch.object(publish, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def run_session(self, body=lambda: None) -> tuple[str, ...]:
        with contextlib.redirect_stdout(io.StringIO()):
            with publish.forwarder(self.engine, self.launch, "tokencrate-agent-1", self.ports) as options:
                deadline = time.monotonic() + 5
                while not (self.start.called or self.engine.command.called) and time.monotonic() < deadline:
                    time.sleep(0.01)
                body()
        return options

    def test_the_forwarder_starts_once_the_session_has_its_address_and_goes_with_it(self) -> None:
        self.assertEqual(self.run_session(), ("-e", "TOKENCRATE_PUBLISH=18080:80"))
        self.start.assert_called_once_with(
            self.engine, "tokencrate-agent-1", "agents", "10.89.3.4", self.ports, {"X": "1"}
        )
        self.remove.assert_called_once_with(self.engine, "tokencrate-publish-agent-1")
        self.warn.assert_not_called()

    def test_an_unwind_removes_it(self) -> None:
        def fail() -> None:
            raise SystemExit(143)

        with self.assertRaises(SystemExit):
            self.run_session(fail)
        self.remove.assert_called_once_with(self.engine, "tokencrate-publish-agent-1")

    def test_a_failed_start_stops_the_session_and_is_the_error(self) -> None:
        self.start.side_effect = TokenCrateError("compose run failed")
        with self.assertRaisesRegex(TokenCrateError, "^compose run failed$"):
            self.run_session()
        self.engine.command.assert_called_once_with(
            "stop", "--time", "5", "tokencrate-agent-1", capture=True, check=False
        )
        self.remove.assert_called_once()

    def test_a_forwarder_that_exited_is_reported(self) -> None:
        self.engine.container_state.return_value = "exited"
        self.engine.command.return_value = Mock(stderr="Error: listen EACCES: permission denied 0.0.0.0:80", stdout="")
        self.run_session()
        self.warn.assert_called_once()
        self.assertIn("exited while the session ran: Error: listen EACCES", self.warn.call_args.args[0])
        self.remove.assert_called_once()

    def test_a_forwarder_that_down_removed_is_not_reported(self) -> None:
        self.engine.container_state.return_value = "removed"
        self.run_session()
        self.warn.assert_not_called()
        self.remove.assert_called_once()

    def test_no_ports_start_nothing(self) -> None:
        with publish.forwarder(self.engine, self.launch, "tokencrate-agent-1", ()) as options:
            self.assertEqual(options, ())
        self.engine.network_address.assert_not_called()
        self.remove.assert_not_called()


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
        self.addCleanup(self.session.close)
        threading.Thread(target=self.echo, daemon=True).start()
        self.forwarder = run_forwarder(self, target, f"47000:{self.port}", **extra)
        self.addCleanup(self.stop)
        deadline = time.monotonic() + 10
        while not self.listening():
            self.assertIsNone(self.forwarder.poll(), "the forwarder exited")
            self.assertLess(time.monotonic(), deadline, "the forwarder does not listen")
            time.sleep(0.05)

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
        self.session.close()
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
