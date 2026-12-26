"""Per-session port publishing: the `--publish` parser, the refusals before a
start, and the status and containment lines."""

from __future__ import annotations

import contextlib
import io
import socket
import time
import unittest
from unittest.mock import Mock, patch

from tests.fake_engine import FakeEngine
from tests.support import Scratch, free_port
from tokencrate import TokenCrateError, agents, engine, publish, stale, uis
from tokencrate.containers import ROLE_LABEL, SESSION_LABEL
from tokencrate.publish import Port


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
        "Config": {"Labels": {ROLE_LABEL: "publish", SESSION_LABEL: session}},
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


if __name__ == "__main__":
    unittest.main()
