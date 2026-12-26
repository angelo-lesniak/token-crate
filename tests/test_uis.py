"""Browser UIs: ports, the start on a fake engine, what a failed start
leaves, and the commands that find a UI by its label."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import signal
import socket
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.fake_engine import FakeEngine, environment
from tests.support import Scratch, free_port
from tokencrate import TokenCrateError, env, profiles, publish, uis
from tokencrate.containers import PROJECT_LABEL, ROLE_LABEL, SESSION_LABEL, UI_LABEL
from tokencrate.engine import label

PROFILE = "qwen3.8-27b-q4-mtp-2x128k"
UI, FORWARD = "tokencrate-ui-pi-web", "tokencrate-ui-forward-pi-web"
MODEL = {"tokencrate-llama", "tokencrate-llama-publish"}


class UiTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.scratch.render_fixture(PROFILE)
        self.fake = FakeEngine(self.scratch)
        self.engine = self.fake.engine(LLM_DEFAULT_PROFILE=PROFILE, FAKE_ENGINE_LLAMA_RUNNING="true")
        self.settings = self.engine.settings


class PortTests(UiTestCase):
    def test_the_host_port_is_the_manifests_unless_port_names_one(self):
        # --port for one launch, else the manifest's host_port; a UI
        # without one needs --port. No setting takes part.
        entry = uis.ui_entry(self.settings, "pi-web")
        self.assertEqual(uis.host_port(entry, ""), "4224")
        self.assertEqual(uis.host_port(entry, "54224"), "54224")
        custom = dataclasses.replace(entry, name="custom", ui=dataclasses.replace(entry.ui, host_port=None))
        with self.assertRaisesRegex(TokenCrateError, "^UI custom declares no host_port; pass --port$"):
            uis.host_port(custom, "")
        self.assertEqual(uis.host_port(custom, "4444"), "4444")
        with self.assertRaisesRegex(TokenCrateError, "coding is a feature, not a ui"):
            uis.ui_entry(self.settings, "coding")
        local = self.scratch.root / ".env"
        local.write_text("LLM_UI_PORT_PI_WEB=4444\n")
        local.chmod(0o600)
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            env.load(self.scratch.root, self.scratch.environment())
        self.assertIn("keys not listed in .env.example are ignored: LLM_UI_PORT_PI_WEB", stderr.getvalue())

    def test_publish_refuses_the_uis_own_ports(self):
        # The UI's host port is its forwarder's; the daemon's port, published
        # plainly, would skip the forwarder's checks.
        with patch.object(self.engine, "require_port") as require:
            for ports, message in (
                ((publish.Port(4224, 5000),), "names host port 4224, which the UI itself publishes"),
                ((publish.Port(9000, 8504),), "names the UI daemon's port 8504, which only its forwarder publishes"),
            ):
                with self.subTest(ports=ports), self.assertRaisesRegex(TokenCrateError, message):
                    uis.start(self.settings, self.engine, None, "pi-web", "", str(self.scratch.project), ports=ports)
        require.assert_not_called()

    def test_port_preflight_allows_recently_closed_connections_but_not_live_listeners(self):
        port = str(free_port())
        with socket.socket() as server:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server.bind(("127.0.0.1", int(port)))
            server.listen()
            with self.assertRaisesRegex(TokenCrateError, "cannot use host port"):
                self.engine.require_port("", port)
            with socket.create_connection(("127.0.0.1", int(port))) as client:
                accepted, _ = server.accept()
                # The server closes first, leaving this port in TIME_WAIT.
                accepted.close()
                self.assertEqual(client.recv(1), b"")
        self.engine.require_port("", port)

    def test_the_printed_address_opens_the_project(self):
        entry = uis.ui_entry(self.settings, "pi-web")
        self.assertEqual(
            uis.address(entry, "4224", Path("/srv/my project")), "http://127.0.0.1:4224/?cwd=%2Fsrv%2Fmy%20project"
        )
        # A path that is not UTF-8 is quoted byte by byte.
        undecodable = Path(os.fsdecode(b"/srv/caf\xe9"))
        self.assertEqual(uis.address(entry, "4224", undecodable), "http://127.0.0.1:4224/?cwd=%2Fsrv%2Fcaf%E9")
        plain = dataclasses.replace(entry, ui=dataclasses.replace(entry.ui, path="/"))
        self.assertEqual(uis.address(plain, "4224", Path("/srv/x")), "http://127.0.0.1:4224/")


class StartTests(UiTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Whether an image needs a build is tests/test_images.py's.
        for name, target in (("building", "tokencrate.images.build"), ("ready", "tokencrate.uis.http_get")):
            patched = patch(target, return_value="ok")
            setattr(self, name, patched.start())
            self.addCleanup(patched.stop)
        self.port = str(free_port())
        self.configuration = profiles.load(self.settings.config_dir, 999999)

    def start(self, **options) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            uis.start(
                self.settings,
                self.engine,
                self.configuration,
                "pi-web",
                "",
                str(self.scratch.project),
                port=self.port,
                **options,
            )
        return out.getvalue()

    def ours(self) -> set[str]:
        return set(self.fake.containers()) - MODEL

    def test_a_ui_runs_beside_its_forwarder_and_a_second_start_replaces_both(self) -> None:
        out = self.start()
        self.assertIn(f"pi-web is ready at http://127.0.0.1:{self.port}/?cwd=", out)
        self.assertEqual(self.ours(), {UI, FORWARD})
        self.assertIn("tokencrate-ui-pi-web-in", self.fake.volumes())
        # The forwarder can listen before the UI does, so it starts last.
        self.assertEqual([call[call.index("--name") + 1] for call in self.fake.calls("run")], [UI, FORWARD])
        self.assertEqual(environment(self.fake.calls("run")[0])["TOKENCRATE_PROJECT_DIR"], str(self.scratch.project))
        self.fake.add_ui("custom", "1")
        self.fake.forget_calls()
        # The port is its own, so the second start may take it.
        with socket.create_server(("127.0.0.1", int(self.port))):
            self.start(egress="pypi", ports=(publish.Port(free_port(), 5000),))
        ui = {UI, FORWARD, "tokencrate-proxy-ui-pi-web", "tokencrate-publish-ui-pi-web"}
        self.assertEqual(self.ours(), ui | {"tokencrate-ui-custom", "tokencrate-ui-forward-custom"})
        self.assertEqual({call[-1] for call in self.fake.calls("rm")}, {f"id-{UI}", f"id-{FORWARD}"})
        # Back to offline: the proxy and the publisher go too.
        self.start()
        self.assertEqual(self.ours(), {UI, FORWARD, "tokencrate-ui-custom", "tokencrate-ui-forward-custom"})

    def test_a_failed_build_leaves_the_running_ui_alone(self) -> None:
        self.start()
        self.fake.forget_calls()
        self.building.side_effect = TokenCrateError("failed build")
        with self.assertRaisesRegex(TokenCrateError, "failed build"):
            self.start()
        self.assertEqual((self.fake.calls("rm"), self.fake.calls("run")), ([], []))
        self.assertEqual(self.ours(), {UI, FORWARD})

    def test_a_start_that_fails_halfway_leaves_nothing(self) -> None:
        for step in ("tokencrate-proxy-", "tokencrate-ui-pi-web ", "tokencrate-ui-forward-"):
            with self.subTest(step=step):
                self.settings.environ["FAKE_ENGINE_FAIL"] = f"^run .*--name {step}"
                with self.assertRaisesRegex(TokenCrateError, "^docker run failed: "):
                    self.start(egress="pypi")
                self.assertEqual(self.ours(), set())
                self.assertEqual(set(self.fake.volumes()), {"tokencrate-model"})
                self.assertEqual(list((self.settings.build_dir / "sessions").iterdir()), [])

    def test_ctrl_c_while_a_ui_is_replaced_ends_the_start_with_nothing_left(self) -> None:
        self.start(egress="pypi")
        self.fake.forget_calls()
        command = self.engine.command

        def pressed(*arguments: str, **options):
            if arguments[0] == "stop":
                signal.raise_signal(signal.SIGINT)
            return command(*arguments, **options)

        with patch.object(self.engine, "command", pressed), self.assertRaises(KeyboardInterrupt):
            self.start(egress="pypi")
        self.assertEqual((self.ours(), self.fake.calls("run")), (set(), []))
        self.assertEqual(set(self.fake.volumes()), {"tokencrate-model"})

    def test_a_port_taken_during_the_build_leaves_the_running_ui_alone(self) -> None:
        self.start()
        port = free_port()
        with contextlib.ExitStack() as servers:
            self.building.side_effect = lambda *_: servers.enter_context(socket.create_server(("127.0.0.1", port)))
            with self.assertRaisesRegex(TokenCrateError, f"cannot use host port {port}"):
                self.start(ports=(publish.Port(port, 5000),))
        self.assertEqual(self.ours(), {UI, FORWARD})

    def test_a_ui_that_does_not_become_ready_stays_for_its_logs(self) -> None:
        self.start()
        # The model's server keeps the state it has.
        del self.settings.environ["FAKE_ENGINE_LLAMA_RUNNING"]
        self.settings.environ["FAKE_ENGINE_STATE"] = "exited"
        self.ready.reset_mock()
        with self.assertRaisesRegex(
            TokenCrateError, f"the container {UI} is exited before it was ready. Check: .* ui logs pi-web$"
        ):
            self.start()
        self.ready.assert_not_called()
        self.assertEqual(self.ours(), {UI, FORWARD})

    def test_a_name_held_by_another_checkout_is_refused_and_its_container_kept(self) -> None:
        # The names are not project-scoped.
        labels = {PROJECT_LABEL: "other", SESSION_LABEL: "ui-pi-web", UI_LABEL: "pi-web"}
        for name in (UI, FORWARD, "tokencrate-publish-ui-pi-web", "tokencrate-proxy-ui-pi-web"):
            with self.subTest(name=name):
                self.fake.add_container(name, labels)
                with self.assertRaisesRegex(
                    TokenCrateError,
                    f"^the container {name} belongs to another checkout's UI; "
                    "free it there with: bash bin/tokencrate ui stop pi-web$",
                ):
                    self.start()
                self.building.assert_called()
                self.assertEqual((self.ours(), self.fake.calls("run"), self.fake.calls("rm")), ({name}, [], []))
                self.fake.end(name)
                self.engine.command("rm", name, capture=True)
                self.fake.forget_calls()
        self.assertFalse(self.engine.foreign_container("tokencrate-llama"))
        self.assertFalse(self.engine.foreign_container("nothing"))

    def test_an_older_stack_is_refused(self) -> None:
        older = {"com.docker.compose.project": "tokencrate", "com.docker.compose.service": "llama"}
        self.fake.add_container("tokencrate-llama-1", older)
        with self.assertRaisesRegex(TokenCrateError, "older TokenCrate version are present; run: .* up$"):
            self.start()
        self.building.assert_not_called()


def container(name: str, *variables: str) -> dict:
    return {"Config": {"Labels": {UI_LABEL: name}, "Env": [f"TOKENCRATE_{item}" for item in variables]}}


class CommandTests(UiTestCase):
    def output(self, command, *arguments: str) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            command(self.engine, *arguments)
        return out.getvalue()

    def test_status_reports_the_project_and_the_access_of_the_ui_container(self) -> None:
        self.assertEqual(uis.access(container("a", "PROJECT_DIR=/p")), "")
        proxy = "EGRESS_PROXY=http://127.0.0.1:3128"
        self.assertEqual(uis.access(container("a", proxy)), "filtered")
        self.assertEqual(uis.access(container("a", proxy, "CLOUD=1")), "cloud filtered")
        self.assertEqual(uis.access(container("a", proxy, "CLOUD=1", "EGRESS_REPORT=1")), "cloud report")
        self.fake.add_ui("pi-web", "4224")
        # A UI whose forwarder never started still holds its project and,
        # with --cloud, the keys: it must show.
        labels = {PROJECT_LABEL: "tokencrate", ROLE_LABEL: "ui", UI_LABEL: "other", SESSION_LABEL: "ui-other"}
        self.fake.add_container("tokencrate-ui-other", labels)
        self.assertEqual(
            self.output(uis.print_status).splitlines(),
            [
                "UI other: forwarder missing project=unknown",
                "UI pi-web: forwarder running http://127.0.0.1:4224/ project=unknown",
            ],
        )
        # The forwarder of a UI that ended still runs, and nothing answers.
        self.fake.end(UI)
        self.assertIn(
            "UI pi-web: exited, see: bash bin/tokencrate ui logs pi-web; project=unknown\n",
            self.output(uis.print_status),
        )

    def test_a_ui_of_an_older_version_is_named_with_the_command_that_ends_it(self) -> None:
        self.assertEqual(self.output(uis.stop), "no browser UIs are running\n")
        older = {"com.docker.compose.project": "tokencrate", "com.docker.compose.service": "agent-ui"}
        self.fake.add_container(UI, older)
        for command, name in ((uis.stop, ""), (uis.stop, "pi-web"), (uis.logs, ""), (uis.logs, "pi-web")):
            with self.subTest(command=command.__name__, name=name):
                with self.assertRaisesRegex(TokenCrateError, f"older TokenCrate version are running: {UI}; .* down$"):
                    command(self.engine, name)
        self.assertEqual(self.fake.containers()[UI]["State"]["Status"], "running")

    def test_stop_removes_one_ui_or_all_of_them_with_everything_they_own(self) -> None:
        for name in ("pi-web", "custom", "third"):
            self.fake.add_ui(name, "1")
            labels = {PROJECT_LABEL: "tokencrate", SESSION_LABEL: f"ui-{name}", UI_LABEL: name}
            self.fake.add_container(f"tokencrate-proxy-ui-{name}", {**labels, ROLE_LABEL: "proxy"})
            self.fake.add_volume(f"tokencrate-ui-{name}-in", labels)
        # The UI container of the third is gone; its helpers count.
        self.fake.end("tokencrate-ui-third")
        self.engine.command("rm", "tokencrate-ui-third")
        # Of a fourth, a failed end left a volume.
        self.fake.add_volume("tokencrate-ui-fourth-in", {**labels, SESSION_LABEL: "ui-fourth", UI_LABEL: "fourth"})
        with self.assertRaisesRegex(TokenCrateError, "^no UI container found: absent$"):
            uis.stop(self.engine, "absent")
        self.assertEqual(self.output(uis.stop, "pi-web"), "Stopped UI pi-web\n")
        left = {label(item, UI_LABEL) for item in (*self.fake.containers().values(), *self.fake.volumes().values())}
        self.assertEqual(left - {""}, {"custom", "third", "fourth"})
        self.assertEqual(self.output(uis.stop), "Stopped UI custom\nStopped UI fourth\nStopped UI third\n")
        self.assertEqual((set(self.fake.containers()), set(self.fake.volumes())), (MODEL, {"tokencrate-model"}))
        self.assertEqual(self.output(uis.stop), "no browser UIs are running\n")

    def test_logs_are_the_ui_containers_and_need_a_name_only_among_several(self) -> None:
        with self.assertRaisesRegex(TokenCrateError, "^no UI container found$"):
            uis.logs(self.engine)
        self.fake.add_ui("pi-web", "1")

        def followed(name: str = "") -> list[str]:
            self.fake.forget_calls()
            uis.logs(self.engine, name)
            return self.fake.calls("logs")

        self.assertEqual(followed(), [["logs", "--follow", f"id-{UI}"]])
        self.fake.add_ui("custom", "2")
        with self.assertRaisesRegex(TokenCrateError, "^several UIs are present; name one: "):
            uis.logs(self.engine)
        self.assertEqual(followed("custom"), [["logs", "--follow", "id-tokencrate-ui-custom"]])
        with self.assertRaisesRegex(TokenCrateError, "^no UI container found: absent$"):
            uis.logs(self.engine, "absent")
