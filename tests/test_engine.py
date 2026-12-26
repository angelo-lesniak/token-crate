"""Engine detection, and the containers, volumes, and networks of a project,
on the fake engine."""

from __future__ import annotations

import io
import json
import os
import re
import signal
import socket
import stat
import subprocess
import threading
import unittest
from unittest import mock
from unittest.mock import patch

from tests.fake_engine import FakeEngine
from tests.support import Scratch, free_port
from tokencrate import TokenCrateError, devices, engine, env
from tokencrate.containers import PROJECT_LABEL, ROLE_LABEL, Container, Mount, Volume, volume_options


class FailingWrite:
    """An opened file whose write fails, as it does on a full disk."""

    def __init__(self, handle) -> None:
        self.handle = handle

    def write(self, text: str) -> int:
        raise OSError("disk full")

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.handle.close()


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.fake = FakeEngine(self.scratch)

    def settings(self, **overrides: str) -> env.Settings:
        return env.load(self.scratch.root, self.scratch.environment(**overrides))

    def test_requested_engine_is_used_and_unknown_values_are_refused(self) -> None:
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="docker")).name, "docker")
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="podman")).name, "podman")
        with self.assertRaisesRegex(TokenCrateError, "unsupported CONTAINER_ENGINE=lxc"):
            engine.detect(self.settings(CONTAINER_ENGINE="lxc"))

    def test_podman_is_preferred_and_must_be_rootless_with_crun(self) -> None:
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="")).name, "podman")
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="", FAKE_PODMAN_ROOTLESS="false")).name, "docker")
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="", FAKE_PODMAN_RUNTIME="runc")).name, "docker")
        with self.assertRaisesRegex(TokenCrateError, "rootless with crun"):
            engine.detect(self.settings(CONTAINER_ENGINE="podman", FAKE_PODMAN_ROOTLESS="false"))

    def test_the_stack_record_decides_the_engine_and_refuses_a_disagreeing_setting(self) -> None:
        # Podman is usable, so detection would pick it; a stack recorded on
        # Docker keeps `down` and `status` on Docker until it is forgotten.
        engine.Engine("docker", self.settings()).record_stack()
        self.assertEqual(
            json.loads((self.scratch.root / "build" / "stack.json").read_text()),
            {"engine": "docker", "project": "tokencrate"},
        )
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="")).name, "docker")
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="docker")).name, "docker")
        refusal = (
            "the containers run on docker, not podman (build/stack.json); "
            "run: CONTAINER_ENGINE=docker bash bin/tokencrate down"
        )
        with self.assertRaisesRegex(TokenCrateError, re.escape(refusal)):
            engine.detect(self.settings(CONTAINER_ENGINE="podman"))
        # `up` passes what doctor gathered; a selection that disagrees with
        # the record is refused the same way, and a consistent one is used
        # without another probe.
        probed = engine.select(self.settings(CONTAINER_ENGINE="docker").environ, "docker")
        with patch.object(engine, "select") as select:
            self.assertEqual(engine.detect(self.settings(), selection=probed).name, "docker")
        select.assert_not_called()
        other = engine.select(self.settings().environ, "podman")
        with self.assertRaisesRegex(TokenCrateError, "the containers run on docker, not podman"):
            engine.detect(self.settings(), selection=other)
        # Another project's record, and no record, leave detection alone.
        engine.Engine("docker", self.settings(COMPOSE_PROJECT_NAME="other")).record_stack()
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="")).name, "podman")
        engine.Engine("docker", self.settings()).forget_stack()
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="")).name, "podman")
        engine.Engine("docker", self.settings()).forget_stack()
        (self.scratch.root / "build" / "stack.json").write_text("{")
        with self.assertRaisesRegex(
            TokenCrateError, "cannot read the record of the running containers .*stack.json: .*; remove it"
        ):
            engine.detect(self.settings(CONTAINER_ENGINE=""))

    def test_the_stack_record_is_written_whole_or_not_at_all(self) -> None:
        # The remedy for an unreadable record deletes it, so a write that
        # fails midway (a full disk) must leave the previous record intact.
        settings = self.settings()
        docker = engine.Engine("docker", settings)
        docker.record_stack()
        failing = patch.object(io, "open", lambda *args, **kwargs: FailingWrite(open(*args, **kwargs)))
        with failing, self.assertRaisesRegex(OSError, "disk full"):
            engine.Engine("podman", settings).record_stack()
        self.assertEqual(engine.recorded_engine(settings), "docker")
        self.assertEqual([path.name for path in docker.stack_record.parent.iterdir()], ["stack.json"])

    def test_the_lock_is_per_project_and_names_its_holder_while_it_waits(self) -> None:
        settings = self.settings()
        docker, podman = engine.Engine("docker", settings), engine.Engine("podman", settings)
        self.assertEqual(docker.lock_file, self.scratch.root / "build" / "locks" / "tokencrate.lock")
        self.assertEqual(docker.lock_file, podman.lock_file)
        entered, finished = threading.Event(), threading.Event()

        def other():
            entered.set()
            with podman.lock("down"):
                finished.set()

        with docker.lock("up"), patch.object(engine, "warn") as warn:
            self.assertEqual(docker.lock_file.read_text(), f"{os.getpid()} up\n")
            thread = threading.Thread(target=other)
            thread.start()
            self.assertTrue(entered.wait(2))
            self.assertFalse(finished.wait(0.1))
        thread.join(2)
        self.assertTrue(finished.is_set())
        warn.assert_called_once_with(f"waiting for `up` (pid {os.getpid()}) to finish")
        self.assertEqual(docker.lock_file.read_text(), f"{os.getpid()} down\n")
        # A caller that names no command is still serialized and reported.
        with docker.lock():
            self.assertEqual(docker.lock_file.read_text(), f"{os.getpid()}\n")

    def test_the_port_check_is_one_bind_for_doctor_and_the_start(self) -> None:
        docker = engine.Engine("docker", self.settings())
        port = str(free_port())
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", int(port)))
            listener.listen(1)
            self.assertIn("in use", engine.loopback_bind_error(port))
            with self.assertRaisesRegex(TokenCrateError, f"cannot use host port {port}: "):
                docker.require_port("llama", port)
        self.assertEqual(engine.loopback_bind_error(port), "")
        docker.require_port("llama", port)

    def test_a_docker_whose_ports_other_machines_reach_publishes_none(self) -> None:
        port = free_port()
        publisher = Container("publisher", "publish", "fake", network="publish", ports=((port, 8080),))
        for version in ("27.5.1", "", "dev"):
            with self.subTest(version=version):
                docker = self.fake.engine(FAKE_DOCKER_VERSION=version)
                refusal = f"28 or newer is required to publish a port .found: {version or 'unknown'}.*; update Docker$"
                with self.assertRaisesRegex(TokenCrateError, refusal):
                    docker.require_port("publisher", str(port))
                with self.assertRaisesRegex(TokenCrateError, refusal):
                    docker.start(publisher)
        self.assertEqual(self.fake.containers(), {})
        for name, version in (("docker", "28.0.0"), ("docker", "29.0.0"), ("podman", "27.5.1")):
            with self.subTest(name=name, version=version):
                self.fake.engine(name, FAKE_DOCKER_VERSION=version).start(publisher)
                self.fake.engine(name).remove_containers(["publisher"])

    def test_docker_is_asked_for_its_version_once_and_only_for_a_port(self) -> None:
        docker = engine.detect(self.settings(CONTAINER_ENGINE="docker"))
        docker.start(Container("quiet", "agent", "fake"))
        self.assertEqual(self.fake.calls("version"), [])
        ports = (free_port(), free_port())
        for port in ports:
            docker.require_port("", str(port))
            docker.start(Container(f"publisher-{port}", "publish", "fake", network="publish", ports=((port, 8080),)))
        self.assertEqual(len(self.fake.calls("version")), 1)
        # What doctor read serves the start that follows it.
        settings = self.settings(CONTAINER_ENGINE="docker")
        selection = engine.select(settings.environ, "docker")
        assert selection.chosen is not None
        selection.chosen.server_version = "27.5.1"
        with self.assertRaisesRegex(TokenCrateError, "found: 27.5.1"):
            engine.detect(settings, selection=selection).require_port("", str(free_port()))
        self.assertEqual(len(self.fake.calls("version")), 1)

    def test_the_token_never_reaches_the_engine(self) -> None:
        docker = self.fake.engine(HF_TOKEN="secret-fixture")
        self.assertEqual(docker.settings.hf_token, "secret-fixture")
        # The fake engine exits 1 when HF_TOKEN is in its environment.
        self.assertEqual(docker.containers(), [])

    def test_a_device_node_gets_a_group_only_when_not_everyone_may_open_it(self) -> None:
        # Docker gets the node's own group id, rootless Podman the caller's
        # groups.
        for name, mode, group in (
            ("docker", 0o660, "987"),
            ("podman", 0o660, "keep-groups"),
            ("docker", 0o666, ""),
            ("podman", 0o666, ""),
        ):
            node = os.stat_result((stat.S_IFCHR | mode, 0, 0, 1, 0, 987, 0, 0, 0, 0))
            with self.subTest(engine=name, mode=oct(mode)), patch.object(devices.os, "stat", return_value=node):
                self.assertEqual(devices.render_group(name, "/dev/dri/renderD128"), group)

    def test_containers_are_found_by_their_labels_alone(self) -> None:
        docker = self.fake.engine()
        self.assertIsNone(docker.running("llama"))
        self.fake.add_container("tokencrate-llama", {})
        self.assertEqual((docker.containers(), docker.container("llama")), ([], None))
        self.assertTrue(docker.foreign_container("tokencrate-llama"))
        self.assertFalse(docker.foreign_container("nothing"))
        self.fake.add_role("judge", state="exited")
        self.assertEqual(engine.name_of(docker.container("judge")), "tokencrate-judge")
        self.assertIsNone(docker.running("judge"))
        self.assertEqual(docker.containers(all_states=False), [])
        self.assertEqual(docker.container_state("tokencrate-judge"), "exited")
        self.assertEqual(docker.container_state("nothing"), "removed")
        self.fake.add_container("mine", {PROJECT_LABEL: "tokencrate", ROLE_LABEL: "llama"})
        self.assertEqual(docker.running("llama")["Id"], "id-mine")

    def test_a_container_that_ends_between_a_listing_and_its_inspection_is_left_out(self) -> None:
        docker = self.fake.engine()
        self.fake.add_role("llama")
        with patch.object(engine.Engine, "_listed", return_value=["id-gone", "id-tokencrate-llama"]):
            self.assertEqual([engine.name_of(item) for item in docker.containers()], ["tokencrate-llama"])
        docker.env["FAKE_ENGINE_FAIL"] = "container inspect"
        with self.assertRaisesRegex(TokenCrateError, "docker container inspect failed: .*makes this call fail"):
            docker.containers()

    def test_a_port_belongs_to_the_container_that_may_have_it(self) -> None:
        docker = self.fake.engine()
        self.fake.add_ui("pi-web", "4224")
        docker.require_port("tokencrate-ui-forward-pi-web", "4224")
        with self.assertRaisesRegex(TokenCrateError, "port 4224 belongs to the container tokencrate-ui-forward-pi-web"):
            docker.require_port("", "4224")

    def test_a_volume_is_kept_replaced_when_its_options_differ_and_refused_when_foreign(self) -> None:
        for name in engine.ENGINES:
            volume = Volume(f"{name}-x", (("a", "b"),))
            tested = self.fake.engine(name)
            with self.subTest(engine=name):
                tested.ensure_volume(volume)
                made = self.fake.volumes()[volume.name]
                self.assertEqual(made["Options"], volume_options(tested.host))
                self.assertEqual(made["Labels"], {"a": "b", PROJECT_LABEL: "tokencrate"})
                self.fake.forget_calls()
                tested.ensure_volume(volume)
                self.assertEqual(self.fake.calls("volume", "create"), [])
                self.fake.add_volume(volume.name, {PROJECT_LABEL: "tokencrate"})
                tested.ensure_volume(volume)
                self.assertEqual(self.fake.volumes()[volume.name], made)
                self.fake.add_volume(volume.name)
                with self.assertRaisesRegex(TokenCrateError, f"remove it \\({name} volume rm {name}-x\\) or set"):
                    tested.ensure_volume(volume)
                self.assertEqual(self.fake.volumes()[volume.name]["Options"], None)

    def test_a_volume_in_use_with_other_options_is_named_with_the_way_out(self) -> None:
        docker = self.fake.engine()
        self.fake.add_volume("x", {PROJECT_LABEL: "tokencrate"})
        self.fake.add_container("user", {}, Volumes=["x"])
        with self.assertRaisesRegex(TokenCrateError, "volume x has other options .*being used.*; run: .* down$"):
            docker.ensure_volume(Volume("x"))

    def test_a_volume_that_cannot_be_removed_is_an_error(self) -> None:
        docker = self.fake.engine()
        self.fake.add_volume("x", {PROJECT_LABEL: "tokencrate"})
        self.fake.add_container("user", {}, Volumes=["x"])
        with self.assertRaisesRegex(TokenCrateError, "^docker volume rm failed: .*volume x is being used"):
            docker.remove_all("volume")

    def test_docker_gets_a_bridge_for_each_kind_of_network_and_podman_none(self) -> None:
        for name in engine.ENGINES:
            tested = self.fake.engine(name)
            for network in ("none", *engine.DOCKER_BRIDGES):
                tested.start(Container(name=f"{name}-{network}", image="x", role="proxy", network=network))
        isolated = {"com.docker.network.bridge.enable_icc": "false"}
        self.assertEqual(
            {name: network["Options"] for name, network in self.fake.networks().items()},
            {
                "tokencrate_pub": {**isolated, "com.docker.network.bridge.enable_ip_masquerade": "false"},
                "tokencrate_out": isolated,
            },
        )
        for network in self.fake.networks().values():
            self.assertEqual(network["Labels"], {PROJECT_LABEL: "tokencrate"})

    def test_a_failing_engine_command_becomes_a_user_facing_error(self) -> None:
        docker = engine.detect(self.settings(CONTAINER_ENGINE="docker"))
        # The fake engine fails for an invocation the wrapper never makes.
        with self.assertRaisesRegex(TokenCrateError, "docker bogus failed"):
            docker.command("bogus", capture=True)
        self.assertEqual(docker.command("bogus", capture=True, check=False).returncode, 125)

    def test_removal_tolerates_auto_removed_clients_but_reports_engine_errors(self) -> None:
        docker = engine.Engine("docker", self.settings())
        success = subprocess.CompletedProcess([], 0, "", "")
        missing = subprocess.CompletedProcess([], 1, "", "No such container: terminal")
        with patch.object(engine, "_run", side_effect=[success, missing]):
            docker.remove_containers(["terminal"])
        removing = subprocess.CompletedProcess(
            [], 1, "", "Error response from daemon: removal of container terminal is already in progress"
        )
        with (
            patch.object(engine, "_run", side_effect=[success, removing, missing]) as run,
            patch.object(engine.time, "sleep") as sleep,
        ):
            docker.remove_containers(["terminal"])
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["stop", "rm", "rm"])
        sleep.assert_called_once_with(0.1)
        with (
            patch.object(engine, "_run", side_effect=[success, removing]),
            patch.object(engine.time, "monotonic", side_effect=[0, 0, 31]),
            self.assertRaisesRegex(TokenCrateError, "rm failed: .*removal .* is already in progress"),
        ):
            docker.remove_containers(["terminal"])
        denied = subprocess.CompletedProcess([], 1, "", "permission denied")
        with patch.object(engine, "_run", return_value=denied):
            with self.assertRaisesRegex(TokenCrateError, "stop failed: permission denied"):
                docker.remove_containers(["terminal"])

    def test_a_missing_volume_names_up_only_where_up_makes_it(self) -> None:
        container = Container(name="x", image="x", role="agent", mounts=(Mount("x-proxy", "/x", volume=True),))
        for server, remedy in (("true", "run: bash bin/tokencrate up"), ("false", "start the session again")):
            docker = self.fake.engine(LLM_MODEL_SERVER=server)
            for start in (docker.start, docker.attach):
                with self.assertRaisesRegex(TokenCrateError, f"^the volume x-proxy is gone; {remedy}$"):
                    start(container)
        self.assertEqual(self.fake.calls("run"), [])

    def test_an_interrupted_start_stops_the_container_its_client_still_creates(self) -> None:
        docker = self.fake.engine()
        client = mock.Mock()
        client.wait.side_effect = [KeyboardInterrupt, subprocess.TimeoutExpired("run", 0.5), 0, 0]
        client.poll.side_effect = [None, None, 137]
        # Another Ctrl-C meanwhile does not end the tries.
        with (
            patch.object(engine.subprocess, "Popen", return_value=client),
            patch.object(
                engine.Engine, "command", side_effect=lambda *_, **__: signal.raise_signal(signal.SIGINT)
            ) as command,
            self.assertRaises(KeyboardInterrupt),
        ):
            docker.attach(Container(name="terminal", image="x", role="agent"))
        self.assertEqual([call.args for call in command.call_args_list], [("stop", "-t", "5", "terminal")] * 2)
        self.assertTrue(docker.interrupted)


if __name__ == "__main__":
    unittest.main()
