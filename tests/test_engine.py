"""Engine detection and the Compose invocation, against the fake engine."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import socket
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch

from tests.support import Scratch, free_port
from tokencrate import TokenCrateError, engine, env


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

    def test_docker_compose_plugin_under_podman_blocks_the_gpu_path_only(self) -> None:
        with self.assertRaisesRegex(TokenCrateError, "drops CDI GPU devices"):
            engine.detect(self.settings(CONTAINER_ENGINE="podman", FAKE_PODMAN_COMPOSE_DOCKER_PLUGIN="true"))
        cpu = engine.detect(
            self.settings(CONTAINER_ENGINE="podman", FAKE_PODMAN_COMPOSE_DOCKER_PLUGIN="true", LLM_DEVICE="cpu")
        )
        self.assertEqual(cpu.name, "podman")
        # A judge on nvidia needs the CDI devices too, but only when it runs.
        judged = {"FAKE_PODMAN_COMPOSE_DOCKER_PLUGIN": "true", "LLM_DEVICE": "cpu", "LLM_JUDGE_DEVICE": "nvidia"}
        engine.detect(self.settings(CONTAINER_ENGINE="podman", **judged))
        with self.assertRaisesRegex(TokenCrateError, "drops CDI GPU devices"):
            engine.detect(self.settings(CONTAINER_ENGINE="podman", LLM_JUDGE_SERVER="true", **judged))

    def test_compose_file_list_follows_gpu_engine_and_egress(self) -> None:
        docker = engine.detect(self.settings(CONTAINER_ENGINE="docker"))
        trace = docker.compose("ps", capture=True).stdout
        self.assertIn("--file compose.yaml --file compose/docker.yaml --env-file pins.env ps", trace)
        trace = docker.compose("up", "llama", model_overlays=True, capture=True).stdout
        self.assertIn(
            "--file compose.yaml --file compose/llama-cuda.yaml --file compose/docker.yaml --env-file pins.env up",
            trace,
        )
        self.assertNotIn("compose/podman.yaml", trace)
        podman = engine.detect(self.settings(CONTAINER_ENGINE="podman", LLM_DEVICE="cpu"))
        trace = podman.compose("ps", compose_profiles=("agent-pi",), overlays=("agent-session",), capture=True).stdout
        self.assertIn(
            "--file compose.yaml --file compose/podman.yaml --file compose/agent-session.yaml "
            "--profile agent-pi --env-file pins.env ps",
            trace,
        )
        self.assertNotIn("compose/llama-", trace)
        self.assertNotIn("compose/docker.yaml", trace)
        self.assertNotIn("compose/agent-filtered.yaml", trace)
        # The overlays come in the order the start chose: a later one
        # replaces or appends to the networks an earlier one set.
        trace = podman.compose(
            "ps",
            compose_profiles=("agent-pi",),
            overlays=("agent-session", "agent-filtered", "agent-llama"),
            TOKENCRATE_SESSION_NETWORK="tokencrate_session-agent-x",
            capture=True,
        ).stdout
        self.assertIn(
            "--file compose/agent-session.yaml --file compose/agent-filtered.yaml "
            "--file compose/agent-llama.yaml --profile agent-pi",
            trace,
        )

    def test_a_session_network_is_created_isolated_and_labelled(self) -> None:
        for name, options in (
            ("docker", ["--internal", "--opt", "com.docker.network.bridge.gateway_mode_ipv4=isolated"]),
            ("podman", ["--internal"]),
        ):
            with self.subTest(engine=name):
                selected = engine.Engine(name, self.settings(CONTAINER_ENGINE=name))
                with mock.patch.object(selected, "command") as command:
                    selected.create_network("session-agent-x")
                arguments = list(command.call_args.args)
                self.assertEqual(arguments[:2], ["network", "create"])
                self.assertEqual(arguments[-1], "tokencrate_session-agent-x")
                self.assertIn("com.docker.compose.project=tokencrate", arguments)
                joined = " ".join(arguments)
                self.assertIn(" ".join(options), joined)
                self.assertEqual("gateway_mode" in joined, name == "docker")
        selected = engine.Engine("podman", self.settings(CONTAINER_ENGINE="podman"))
        for stderr, refused in (("Error: unable to find network: network not found", False), ("in use", True)):
            with self.subTest(stderr=stderr), mock.patch.object(selected, "command") as command:
                command.return_value = mock.Mock(returncode=2, stderr=stderr)
                if refused:
                    with self.assertRaisesRegex(
                        TokenCrateError, "network rm tokencrate_session-agent-x failed: in use"
                    ):
                        selected.remove_network("session-agent-x")
                else:
                    selected.remove_network("session-agent-x")
        # By ID, the caller learns whether this call removed the network.
        for returncode, stderr, removed in (
            (0, "", True),
            (2, "Error: unable to find network with name or ID 4f2a: network not found", False),
            (1, "Error response from daemon: network 4f2a not found", False),
        ):
            with self.subTest(stderr=stderr), mock.patch.object(selected, "command") as command:
                command.return_value = mock.Mock(returncode=returncode, stderr=stderr)
                self.assertIs(selected.remove_network_id("4f2a"), removed)
                self.assertEqual(command.call_args.args, ("network", "rm", "4f2a"))
        with mock.patch.object(selected, "command", return_value=mock.Mock(returncode=2, stderr="in use")):
            with self.assertRaisesRegex(TokenCrateError, "network rm 4f2a failed: in use"):
                selected.remove_network_id("4f2a")
        with mock.patch.object(selected, "network_document", return_value={"subnets": [{"subnet": "10.90.0.0/24"}]}):
            self.assertEqual(selected.network_subnets("session-agent-x"), ["10.90.0.0/24"])

    def amd_host(self, mode: int = 0o666, kfd: int | None = None, gfx_target_version: int = 100306) -> Path:
        """A sysfs and /dev tree with one AMD render node (renderD128, 226:128)
        of `mode`, group 989, and with `kfd` a compute node of that mode,
        group 990, whose topology names the render node's gfx target."""
        root = Path(tempfile.mkdtemp(dir=self.scratch.tmp))
        device = root / "sys/class/drm/renderD128"
        (device / "device").mkdir(parents=True)
        (device / "device" / "vendor").write_text("0x1002\n")
        (device / "dev").write_text("226:128\n")
        (root / "dev/dri").mkdir(parents=True)
        (root / "dev/dri/renderD128").touch()
        (root / "dev/kfd").touch()
        node = root / "sys/class/kfd/kfd/topology/nodes/1"
        node.mkdir(parents=True)
        (node / "properties").write_text(f"gfx_target_version {gfx_target_version}\ndrm_render_minor 128\n")
        nodes = {
            str(root / "dev/dri/renderD128"): (mode, 989, os.makedev(226, 128)),
            str(root / "dev/kfd"): (kfd, 990, os.makedev(235, 0)),
        }
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            if str(path) in nodes:
                node_mode, gid, rdev = nodes[str(path)]
                if node_mode is None:
                    raise FileNotFoundError(path)
                result = list(real_stat(root))
                result[stat.ST_MODE], result[stat.ST_GID] = stat.S_IFCHR | node_mode, gid
                return os.stat_result((*result[:10],), {"st_rdev": rdev})
            return real_stat(path, *args, **kwargs)

        for target, value in (
            ("tokencrate.devices.DRM_CLASS", root / "sys/class/drm"),
            ("tokencrate.devices.DRI_DIRECTORY", root / "dev/dri"),
            ("tokencrate.devices.KFD", root / "dev/kfd"),
            ("tokencrate.devices.KFD_TOPOLOGY", root / "sys/class/kfd/kfd/topology/nodes"),
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in ("tokencrate.devices.os.stat", "tokencrate.engine.os.stat"):
            patcher = patch(target, side_effect=fake_stat)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("tokencrate.devices.os.access", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return root

    def model_compose(self, name: str, **overrides: str) -> tuple[list[str], dict[str, str]]:
        """The model-service overlays and the variables of one Compose call."""
        selected = engine.detect(self.settings(CONTAINER_ENGINE=name, **overrides))
        with patch("tokencrate.engine._run") as run:
            run.return_value.returncode = 0
            selected.compose("up", model_overlays=True)
        command, environment = run.call_args.args[:2]
        files = [value for flag, value in zip(command, command[1:], strict=False) if flag == "--file"]
        return files, environment

    def test_the_model_overlays_follow_each_services_device(self) -> None:
        # compose.yaml is the CPU configuration of both services; each
        # service on a GPU gets its backend's overlay, the judge only when it
        # runs, before the engine's overlay. The judge runs on the CPU unless
        # LLM_JUDGE_DEVICE names a GPU.
        root = self.amd_host()
        node = str(root / "dev/dri/renderD128")
        judge_on_amd = {"LLM_AMD_BACKEND": "vulkan", "LLM_JUDGE_SERVER": "true", "LLM_JUDGE_DEVICE": "amd"}
        for name, overrides, expected in (
            ("podman", {}, ["compose/llama-cuda.yaml"]),
            ("docker", {"LLM_JUDGE_SERVER": "true"}, ["compose/llama-cuda.yaml"]),
            (
                "podman",
                {"LLM_JUDGE_SERVER": "true", "LLM_JUDGE_DEVICE": "nvidia"},
                ["compose/llama-cuda.yaml", "compose/judge-cuda.yaml"],
            ),
            ("docker", {"LLM_DEVICE": "cpu"}, []),
            ("podman", {"LLM_DEVICE": "cpu", "LLM_JUDGE_SERVER": "true"}, []),
            (
                "podman",
                {"LLM_DEVICE": "amd", **judge_on_amd},
                ["compose/llama-vulkan.yaml", "compose/judge-vulkan.yaml"],
            ),
            (
                "docker",
                {"LLM_DEVICE": "cpu", "LLM_JUDGE_DEVICE": "amd", "LLM_JUDGE_SERVER": "true"},
                ["compose/judge-vulkan.yaml"],
            ),
        ):
            with self.subTest(engine=name, **overrides):
                files, environment = self.model_compose(name, **overrides)
                engine_overlay = f"compose/{name}.yaml"
                self.assertEqual(files[: files.index(engine_overlay)], ["compose.yaml", *expected])
                on_amd = any(file.endswith("vulkan.yaml") for file in expected)
                self.assertEqual(environment.get("TOKENCRATE_AMD_RENDER_NODE"), node if on_amd else None)
                self.assertNotIn("TOKENCRATE_AMD_RENDER_GROUP", environment)

    def test_the_metrics_overlay_follows_llm_dashboard_after_the_device_overlays(self) -> None:
        for name, overrides, expected in (
            ("podman", {"LLM_DASHBOARD": "true"}, ["compose/llama-cuda.yaml", "compose/llama-metrics.yaml"]),
            ("docker", {"LLM_DASHBOARD": "on", "LLM_DEVICE": "cpu"}, ["compose/llama-metrics.yaml"]),
            ("podman", {"LLM_DASHBOARD": "false"}, ["compose/llama-cuda.yaml"]),
        ):
            with self.subTest(engine=name, **overrides):
                files, _ = self.model_compose(name, **overrides)
                self.assertEqual(files[: files.index(f"compose/{name}.yaml")], ["compose.yaml", *expected])
        # A call that starts no model service does not name it.
        selected = engine.detect(self.settings(CONTAINER_ENGINE="podman", LLM_DASHBOARD="true"))
        with patch("tokencrate.engine._run") as run:
            run.return_value.returncode = 0
            selected.compose("down")
        self.assertNotIn("compose/llama-metrics.yaml", run.call_args.args[0])

    def test_the_judge_timeout_follows_the_judges_device(self) -> None:
        for overrides, timeout in (
            ({}, "60000"),
            ({"LLM_JUDGE_DEVICE": "nvidia"}, "5000"),
            ({"LLM_DEVICE": "cpu"}, "60000"),
            ({"LLM_DEVICE": "cpu", "LLM_JUDGE_DEVICE": "amd"}, "180000"),
        ):
            with self.subTest(**overrides):
                self.assertEqual(self.model_compose("docker", **overrides)[1]["TOKENCRATE_JUDGE_TIMEOUT_MS"], timeout)

    def test_an_amd_node_not_everyone_may_open_adds_a_group_per_service_on_it(self) -> None:
        self.amd_host(mode=0o660)
        amd = {"LLM_DEVICE": "amd", "LLM_AMD_BACKEND": "vulkan", "LLM_JUDGE_SERVER": "true", "LLM_JUDGE_DEVICE": "amd"}
        for name, group in (("podman", "keep-groups"), ("docker", "989")):
            with self.subTest(engine=name):
                files, environment = self.model_compose(name, **amd)
                self.assertEqual(
                    files[1:5],
                    [
                        "compose/llama-vulkan.yaml",
                        "compose/judge-vulkan.yaml",
                        "compose/llama-render-group.yaml",
                        "compose/judge-render-group.yaml",
                    ],
                )
                self.assertEqual(environment["TOKENCRATE_AMD_RENDER_GROUP"], group)
        files, _ = self.model_compose("podman", **{**amd, "LLM_JUDGE_DEVICE": "nvidia"})
        self.assertEqual(
            files[1:4], ["compose/llama-vulkan.yaml", "compose/judge-cuda.yaml", "compose/llama-render-group.yaml"]
        )

    def test_auto_chooses_rocm_only_for_a_supported_gpu_with_a_usable_compute_node(self) -> None:
        amd = {"LLM_DEVICE": "amd"}
        for kfd, version, backend in (
            (0o666, 110000, "rocm"),
            (None, 110000, "vulkan"),
            (0o666, 100306, "vulkan"),
        ):
            with self.subTest(kfd=kfd, gfx_target_version=version):
                self.amd_host(kfd=kfd, gfx_target_version=version)
                self.assertEqual(self.model_compose("podman", **amd)[0][1], f"compose/llama-{backend}.yaml")
        # Set explicitly, ROCm is refused without the compute node, and on
        # Docker when it and the render node need different groups.
        self.amd_host(kfd=None)
        with self.assertRaisesRegex(TokenCrateError, "LLM_DEVICE=amd with the ROCm backend: .*kfd does not exist"):
            self.model_compose("podman", LLM_AMD_BACKEND="rocm", **amd)
        self.amd_host(mode=0o660, kfd=0o660)
        files, environment = self.model_compose("podman", LLM_AMD_BACKEND="rocm", **amd)
        self.assertEqual(files[1:3], ["compose/llama-rocm.yaml", "compose/llama-render-group.yaml"])
        self.assertEqual(environment["TOKENCRATE_AMD_RENDER_GROUP"], "keep-groups")
        with self.assertRaisesRegex(TokenCrateError, r"open to different groups \(989, 990\), and Docker adds one"):
            self.model_compose("docker", LLM_AMD_BACKEND="rocm", **amd)

    def test_amd_without_an_amd_render_node_is_refused_naming_the_setting(self) -> None:
        root = self.amd_host()
        (root / "sys/class/drm/renderD128/device/vendor").write_text("0x10de\n")
        with self.assertRaisesRegex(TokenCrateError, "^LLM_DEVICE=amd needs the render node of an AMD GPU"):
            self.model_compose("docker", LLM_DEVICE="amd")
        # A call that starts no model service looks no device up, so a
        # session, a status, or `down` works when the GPU is gone.
        selected = engine.detect(self.settings(CONTAINER_ENGINE="docker", LLM_DEVICE="amd", LLM_JUDGE_SERVER="true"))
        trace = selected.compose("config", capture=True).stdout
        self.assertIn("--file compose.yaml --file compose/docker.yaml --env-file pins.env config", trace)
        result = self.scratch.run("down", LLM_DEVICE="amd", LLM_JUDGE_SERVER="true")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_render_node_adds_its_overlay_and_a_group_only_when_not_everyone_may_open_it(self) -> None:
        # Docker gets the node's own group id, rootless Podman the caller's
        # groups (keep-groups); a node open to everyone gets no group.
        def node(mode: int) -> os.stat_result:
            return os.stat_result((stat.S_IFCHR | mode, 0, 0, 1, 0, 987, 0, 0, 0, 0))

        for name, mode, group in (
            ("docker", 0o660, "987"),
            ("podman", 0o660, "keep-groups"),
            ("docker", 0o666, ""),
            ("podman", 0o666, ""),
        ):
            with self.subTest(engine=name, mode=oct(mode)):
                selected = engine.detect(self.settings(CONTAINER_ENGINE=name))
                with (
                    patch("tokencrate.engine._run") as run,
                    patch("tokencrate.engine.os.stat", return_value=node(mode)),
                ):
                    run.return_value.returncode = 0
                    selected.compose(
                        "run", "agent-pi", compose_profiles=("agent-pi",), render_node="/dev/dri/renderD128"
                    )
                command, environment = run.call_args.args[:2]
                files = " ".join(command)
                self.assertIn("--file compose/agent-render-node.yaml", files)
                self.assertEqual(environment["TOKENCRATE_RENDER_NODE"], "/dev/dri/renderD128")
                self.assertEqual("--file compose/agent-render-group.yaml" in files, bool(group))
                self.assertEqual(environment.get("TOKENCRATE_RENDER_GROUP", ""), group)
        with patch("tokencrate.engine._run") as run:
            run.return_value.returncode = 0
            selected.compose("run", "agent-pi", compose_profiles=("agent-pi",))
        command, environment = run.call_args.args[:2]
        self.assertFalse(any("render" in item for item in command))
        self.assertNotIn("TOKENCRATE_RENDER_NODE", environment)

    def test_home_tmpfs_owner_uses_the_engine_and_actual_host_identity(self) -> None:
        for name, owner in (("docker", "uid=1234,gid=2345"), ("podman", "U")):
            selected = engine.detect(self.settings(CONTAINER_ENGINE=name))
            with patch("os.getuid", return_value=1234), patch("os.getgid", return_value=2345):
                with patch("tokencrate.engine._run") as run:
                    run.return_value.returncode = 0
                    selected.compose("config", TOKENCRATE_HOME_OWNER="unsafe")
                self.assertEqual(run.call_args.args[1]["TOKENCRATE_HOME_OWNER"], owner)

    def test_network_gateway_reads_either_engine_and_is_empty_without_one(self) -> None:
        docker = engine.detect(self.settings(CONTAINER_ENGINE="docker"))
        # The fake answers with Docker's shape and no gateway (isolated mode).
        self.assertEqual(docker.network_gateway("agents"), "")
        plain = '{"IPAM": {"Config": [{"Subnet": "172.19.0.0/16", "Gateway": "172.19.0.1"}]}}'
        self.assertEqual(
            engine.detect(self.settings(CONTAINER_ENGINE="docker", FAKE_ENGINE_NETWORK=plain)).network_gateway(
                "agents"
            ),
            "172.19.0.1",
        )
        podman = '{"subnets": [{"subnet": "10.89.0.0/24", "gateway": "10.89.0.1"}]}'
        self.assertEqual(
            engine.detect(self.settings(CONTAINER_ENGINE="podman", FAKE_ENGINE_NETWORK=podman)).network_gateway(
                "agents"
            ),
            "10.89.0.1",
        )
        with self.assertRaisesRegex(TokenCrateError, "invalid JSON"):
            engine.detect(self.settings(CONTAINER_ENGINE="docker", FAKE_ENGINE_NETWORK="nope")).network_gateway(
                "agents"
            )
        # The fake answers Podman's shape for the podman name without a setting.
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="podman")).network_gateway("ui"), "10.89.0.1")
        missing = engine.detect(self.settings(CONTAINER_ENGINE="docker", FAKE_ENGINE_NETWORK="missing"))
        with self.assertRaisesRegex(TokenCrateError, "docker network failed"):
            missing.network_gateway("agents")
        self.assertEqual(missing.network_gateway("agents", missing_ok=True), "")

    def test_the_stack_record_decides_the_engine_and_refuses_a_disagreeing_setting(self) -> None:
        # Podman is usable, so detection would pick it; a stack recorded on
        # Docker keeps `down` and `status` on Docker until it is forgotten.
        engine.Engine("docker", self.settings()).record_stack()
        self.assertEqual(
            json.loads((self.scratch.root / "build" / "stack.json").read_text()),
            {"engine": "docker", "project": "tokencrate"},
        )
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE=""), launching=False).name, "docker")
        self.assertEqual(engine.detect(self.settings(CONTAINER_ENGINE="docker")).name, "docker")
        refusal = (
            "the containers run on docker, not podman (build/stack.json); "
            "run: CONTAINER_ENGINE=docker bash bin/tokencrate down"
        )
        with self.assertRaisesRegex(TokenCrateError, re.escape(refusal)):
            engine.detect(self.settings(CONTAINER_ENGINE="podman"), launching=False)
        # `up` passes what doctor gathered; a selection that disagrees with
        # the record is refused the same way, and a consistent one is used
        # without another probe.
        probed = engine.select(self.settings(CONTAINER_ENGINE="docker").subprocess_env(), "docker")
        with patch.object(engine, "select") as select:
            self.assertEqual(engine.detect(self.settings(), selection=probed).name, "docker")
        select.assert_not_called()
        other = engine.select(self.settings().subprocess_env(), "podman")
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

    def test_bridge_forwarding_reads_the_flag_in_the_rootless_namespace(self) -> None:
        for flag, expected in (("0", ("0", "")), ("1", ("1", ""))):
            podman = engine.detect(self.settings(CONTAINER_ENGINE="podman", FAKE_ENGINE_FORWARDING=flag))
            self.assertEqual(podman.bridge_forwarding("podman1"), expected)
        podman = engine.detect(self.settings(CONTAINER_ENGINE="podman", FAKE_ENGINE_FORWARDING="missing"))
        self.assertEqual(
            podman.bridge_forwarding("podman1"),
            ("", "cat: /proc/sys/net/ipv4/conf/podman1/forwarding: No such file or directory"),
        )
        podman = engine.detect(self.settings(CONTAINER_ENGINE="podman", FAKE_ENGINE_FORWARDING="fail"))
        self.assertEqual(podman.bridge_forwarding("podman1"), ("", "Error: cannot join the rootless network namespace"))

    def test_network_address_reads_the_projects_network_and_is_empty_otherwise(self) -> None:
        docker = engine.detect(self.settings(CONTAINER_ENGINE="docker"))
        networks = {"tokencrate_agents": {"IPAddress": "10.89.1.3"}, "tokencrate_default": {"IPAddress": "10.89.0.4"}}
        cases = (
            (subprocess.CompletedProcess([], 0, json.dumps(networks), ""), "10.89.0.4"),
            # Another project's default network is not this one's.
            (subprocess.CompletedProcess([], 0, json.dumps({"other_default": {"IPAddress": "10.1.0.2"}}), ""), ""),
            (subprocess.CompletedProcess([], 0, "null", ""), ""),
            (subprocess.CompletedProcess([], 0, "not json", ""), ""),
            (subprocess.CompletedProcess([], 1, "", "Error: no such container"), ""),
        )
        for result, expected in cases:
            with self.subTest(result=result), patch.object(docker, "command", return_value=result) as command:
                self.assertEqual(docker.network_address("judge-id", "default"), expected)
                command.assert_called_once_with(
                    "inspect", "--format", "{{json .NetworkSettings.Networks}}", "judge-id", capture=True, check=False
                )

    def test_inspect_engine_reads_the_docker_server_version(self) -> None:
        settings = self.settings(CONTAINER_ENGINE="docker")
        facts = engine.inspect_engine("docker", settings.subprocess_env())
        self.assertEqual((facts.usable, facts.server_version), (True, "29.7.2-fake"))
        self.assertEqual(engine.inspect_engine("podman", settings.subprocess_env()).server_version, "")

    def test_token_and_pins_never_reach_the_engine_environment(self) -> None:
        settings = self.settings(CONTAINER_ENGINE="docker", HF_TOKEN="secret-fixture", PI_VERSION="from-shell")
        self.assertEqual(settings.hf_token, "secret-fixture")
        # The fake engine exits 1 when HF_TOKEN is in its environment.
        docker = engine.detect(settings)
        self.assertEqual(docker.compose("ps", capture=True).returncode, 0)

    def test_container_lookup_and_state(self) -> None:
        idle = engine.detect(self.settings(CONTAINER_ENGINE="docker"))
        self.assertEqual(idle.llama_container_ids(), [])
        with self.assertRaisesRegex(TokenCrateError, "is not running"):
            idle.running_llama_id()
        running = engine.detect(self.settings(CONTAINER_ENGINE="docker", FAKE_ENGINE_LLAMA_RUNNING="true"))
        self.assertEqual(running.running_llama_id(), "fake-llama-container")
        self.assertEqual(running.container_state("fake-llama-container"), "running")
        exited = engine.detect(self.settings(CONTAINER_ENGINE="docker", FAKE_ENGINE_STATE="exited"))
        self.assertEqual(exited.container_state("x"), "exited")

    def test_a_failing_engine_command_becomes_a_user_facing_error(self) -> None:
        docker = engine.detect(self.settings(CONTAINER_ENGINE="docker"))
        # The fake engine exits 1 for an invocation the wrapper never makes.
        with self.assertRaisesRegex(TokenCrateError, "docker bogus failed"):
            docker.command("bogus", capture=True)
        self.assertEqual(docker.command("bogus", capture=True, check=False).returncode, 1)

    def test_captured_compose_failures_keep_the_diagnostic(self) -> None:
        docker = engine.Engine("docker", self.settings())
        failure = subprocess.CompletedProcess([], 1, "", "invalid integer in services.llama.pids_limit")
        with patch.object(engine, "_run", return_value=failure):
            with self.assertRaisesRegex(TokenCrateError, "invalid integer in services.llama.pids_limit"):
                docker.compose("config", capture=True)

    def test_removal_tolerates_auto_removed_clients_but_reports_engine_errors(self) -> None:
        docker = engine.Engine("docker", self.settings())
        success = subprocess.CompletedProcess([], 0, "", "")
        missing = subprocess.CompletedProcess([], 1, "", "No such container: terminal")
        with patch.object(engine, "_run", side_effect=[success, missing]):
            docker.remove_containers([{"Id": "terminal"}])
        removing = subprocess.CompletedProcess(
            [], 1, "", "Error response from daemon: removal of container terminal is already in progress"
        )
        with (
            patch.object(engine, "_run", side_effect=[success, removing, missing]) as run,
            patch.object(engine.time, "sleep") as sleep,
        ):
            docker.remove_containers([{"Id": "terminal"}])
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["stop", "rm", "rm"])
        sleep.assert_called_once_with(0.1)
        with (
            patch.object(engine, "_run", side_effect=[success, removing]),
            patch.object(engine.time, "monotonic", side_effect=[0, 0, 31]),
            self.assertRaisesRegex(TokenCrateError, "rm failed: .*removal .* is already in progress"),
        ):
            docker.remove_containers([{"Id": "terminal"}])
        denied = subprocess.CompletedProcess([], 1, "", "permission denied")
        with patch.object(engine, "_run", return_value=denied):
            with self.assertRaisesRegex(TokenCrateError, "stop failed: permission denied"):
                docker.remove_containers([{"Id": "terminal"}])

    def test_fake_config_label_handles_missing_render_and_explicit_overrides(self) -> None:
        for rendered in (False, True):
            if rendered:
                self.scratch.render_fixture("fixture")
            config = self.scratch.root / "build/models.ini"
            expected = hashlib.sha256(config.read_bytes()).hexdigest() if rendered else ""
            for overrides, digest in (
                ({}, expected),
                ({"FAKE_ENGINE_CONFIG_SHA256": "explicit-digest"}, "explicit-digest"),
                ({"FAKE_ENGINE_CONFIG_SHA256": ""}, ""),
            ):
                with self.subTest(rendered=rendered, overrides=overrides):
                    selected = engine.detect(self.settings(FAKE_ENGINE_LLAMA_RUNNING="true", **overrides))
                    result = selected.command(
                        "inspect",
                        "--format",
                        '{{index .Config.Labels "io.tokencrate.config-sha256"}}',
                        selected.running_llama_id(),
                        capture=True,
                    )
                    self.assertEqual(result.stdout, digest + "\n")
                    self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
