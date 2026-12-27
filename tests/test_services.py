"""The run arguments of every container shape, whole, against
tests/fixtures/run-golden; and what must hold between the shapes: who has a
network, who mounts which sockets, and that both ends name the same one.

    TOKENCRATE_UPDATE_GOLDEN=1 python3 -m unittest tests.test_services

rewrites the goldens after a deliberate change. A golden is one option a
line, quoted for a shell. <ROOT> is the checkout; the pins, the scripts, and
the user are this file's own, so no pin changes a golden."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from unittest import mock

from tests.support import SOURCE_ROOT
from tokencrate import TokenCrateError, agentmodels, allowlists, devices, env, keyfiles, models, runtime, services
from tokencrate.containers import SPEC_LABEL, Container, Host, run_arguments
from tokencrate.features import Feature, UiSpec
from tokencrate.services import Session

GOLDENS = SOURCE_ROOT / "tests" / "fixtures" / "run-golden"
HOSTS = (Host("podman", "crate", 1001, 1002), Host("docker", "crate", 1001, 1002))
# The shapes with a golden on Docker too: each kind of network, an owned
# tmpfs, and groups. The rest of what the engines spell apart is
# tests/test_containers.py's.
ON_DOCKER = ("filtered-ui", "session-proxy", "publish", "judge-rocm-render-groups", "agent-pi-render-group")
DIGEST = "0" * 64
PINS = "".join(
    f"{name}_TAG={tag}\n{name}_DIGEST={DIGEST}\n"
    for name, tag in (
        ("NODE", "node-tag"),
        *((f"LLAMA_CPP_{backend}", f"{backend.lower()}-b1") for backend in ("CUDA", "VULKAN", "ROCM", "CPU")),
    )
)
PINS += "PI_VERSION=pi-version\nSQUID_VERSION=squid-version\nCUDA_MIN_DRIVER_MAJOR=1\n"
NODE = "/dev/dri/renderD128"
UI = Feature("x", Path("/unused"), "config/uis/x", "a UI", ui=UiSpec("ui-program", 8504, ".ui-state", 4224), kind="ui")
CLOUD = keyfiles.SessionKeys("cloud-keys", keyfiles.CLOUD_KEYS_MOUNT_TARGET, ())
GIT = keyfiles.SessionKeys("git-tokens", keyfiles.GIT_TOKENS_MOUNT_TARGET, ())
AMD = {"LLM_DEVICE": "amd", "LLM_JUDGE_DEVICE": "amd"}
NVIDIA = {"LLM_DEVICE": "nvidia", "LLM_JUDGE_DEVICE": "nvidia"}
CPU = {"LLM_DEVICE": "cpu", "LLM_JUDGE_DEVICE": "cpu"}
NAME_FILES = {"/etc/hosts": "services/agents/hosts", "/etc/resolv.conf": "services/agents/resolv.conf"}


def llama(host: Host, settings: env.Settings) -> Container:
    return services.llama(host, settings, devices.model_device(settings, "LLM_DEVICE"))


def judge(host: Host, settings: env.Settings) -> Container:
    return services.judge(host, settings, devices.model_device(settings, "LLM_JUDGE_DEVICE"))


def session(**changes) -> Session:
    start = {
        "name": "tokencrate-ui-x" if changes.get("ui") else "tokencrate-agent-x",
        "project": Path("/src/a project"),
        "home": Path("/agents/pi/project-x"),
        "features_tag": "features-tag",
        "pids_limit": 512,
        "wrapper": "7:1",
        "profile": "a-profile",
        "skills": "core/a,local/b",
    }
    if changes.get("access", "offline") != "offline":
        start["log"] = Path("/agents/egress/project-x/agent-x.jsonl")
    return Session(**(start | changes))


class ShapeTestCase(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="tokencrate-services-")))
        self.addCleanup(shutil.rmtree, self.root)
        shutil.copy(SOURCE_ROOT / ".env.example", self.root)
        self.write("pins.env", PINS)
        self.write("services/agents/http-forward.js", "// a forwarder\n")
        self.write("build/models.ini", "[*]\n")
        self.write("config/llama/ui-config.json", "{}\n")
        # An AMD host: one render node, whose group is 989.
        self.group = "keep-groups or a number"
        self.backend = "vulkan"
        self.kfd_problem = ""
        for target, fake in (
            ("tokencrate.devices.vendor_render_node", lambda *_: NODE),
            ("tokencrate.devices.amd_backend", lambda *_: (self.backend, "")),
            ("tokencrate.devices.kfd_problem", lambda *_: self.kfd_problem),
            ("tokencrate.devices.render_group", self.render_group),
        ):
            patcher = mock.patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def render_group(self, engine: str, node: str) -> str:
        if not self.group:
            return ""
        return "keep-groups" if engine == "podman" else {NODE: "989"}.get(node, "990")

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def settings(self, **values: str) -> env.Settings:
        return env.load(self.root, values)


class GoldenTests(ShapeTestCase):
    def shapes(self, host: Host) -> dict[str, Container]:
        def on(shape: Callable, backend: str = "", **values: str) -> Container:
            self.backend = backend
            return shape(host, self.settings(**values))

        def of(shape: Callable, *arguments, settings: dict[str, str] | None = None, **changes) -> Container:
            return shape(host, self.settings(**(settings or {})), session(**changes), *arguments)

        filtered = {"access": "filtered"}
        ports = ((4300, 80), (5000, 5000))
        self.group = ""
        shapes = {
            "llama-cpu": on(llama, **CPU),
            "llama-cuda": on(llama, **NVIDIA),
            "llama-cuda-metrics": on(llama, **NVIDIA, LLM_DASHBOARD="true"),
            "llama-vulkan": on(llama, "vulkan", **AMD),
            "llama-rocm": on(llama, "rocm", **AMD),
            "judge-cpu": on(judge, **CPU),
            "judge-cuda": on(judge, **NVIDIA),
            "judge-vulkan": on(judge, "vulkan", **AMD),
            "judge-rocm": on(judge, "rocm", **AMD),
            "llama-publish": services.model_publisher(host, self.settings(RESTART_POLICY="unless-stopped")),
            "agent-pi": of(services.agent, ("pi", "--print", "two words")),
            "agent-pi-judge": of(services.agent, judge=True),
            "agent-pi-memory": of(services.agent, memory=Path("/agents/pi/memory")),
            "agent-pi-publish": of(services.agent, ports=ports),
            "agent-pi-git-author": of(
                services.agent, settings={"GIT_AUTHOR_NAME": "A Name", "GIT_AUTHOR_EMAIL": "a@example.org"}
            ),
            "agent-pi-render-node": of(services.agent, render_node=NODE),
            "filtered-pi": of(services.agent, copies=(CLOUD, GIT), **filtered),
            "report-pi": of(services.agent, access="report"),
            "cloud-only-pi": of(
                services.agent, settings={"LLM_MODEL_SERVER": "false"}, profile="", copies=(CLOUD,), **filtered
            ),
            "ui": of(services.ui, ui=UI),
            "filtered-ui": of(services.ui, ui=UI, judge=True, ports=ports, **filtered),
            "session-proxy": of(services.proxy, **filtered),
            "session-proxy-ui": of(services.proxy, ui=UI, **filtered),
            "publish": of(services.publisher, ports=ports),
            "publish-ui": of(services.publisher, ports=ports, ui=UI),
            "ui-forward": of(services.ui_forwarder, 4299, ui=UI),
        }
        self.group = "a group"
        shapes |= {
            "llama-vulkan-render-group": on(llama, "vulkan", **AMD),
            "judge-rocm-render-groups": on(judge, "rocm", **AMD),
            "agent-pi-render-group": of(services.agent, render_node=NODE),
        }
        return shapes

    def golden(self, host: Host, container: Container) -> str:
        arguments = run_arguments(host, container, "sha256:image")
        spec = arguments.index("--label") + 1
        self.assertTrue(arguments[spec].startswith(f"{SPEC_LABEL}="))
        arguments[spec] = f"{SPEC_LABEL}=<SPEC>"
        lines: list[list[str]] = [[]]
        # An option starts a line; the image has one of its own.
        image = arguments.index(container.image)
        for position, argument in enumerate(arguments):
            if argument.startswith("--") or position in (image, image + 1):
                lines.append([])
            # A digest beside the word "token" reads as a leaked key to gitleaks.
            argument = re.sub("(-sha256=)[0-9a-f]{64}$", r"\1<DIGEST>", argument)
            lines[-1].append(argument.replace(str(self.root), "<ROOT>"))
        return "".join(f"{shlex.join(line)}\n" for line in lines)

    def test_a_shape_differs_between_the_engines_in_its_groups_alone(self) -> None:
        podman, docker = (self.shapes(host) for host in HOSTS)
        for name, container in podman.items():
            with self.subTest(shape=name):
                self.assertEqual(replace(container, groups=()), replace(docker[name], groups=()))
                self.assertEqual(bool(container.groups), bool(docker[name].groups))

    def test_the_arguments_of_every_shape(self) -> None:
        found = {
            f"{host.engine}-{name}.txt": self.golden(host, container)
            for host in HOSTS
            for name, container in self.shapes(host).items()
            if host.engine == "podman" or name in ON_DOCKER
        }
        if os.environ.get("TOKENCRATE_UPDATE_GOLDEN") == "1":
            shutil.rmtree(GOLDENS, ignore_errors=True)
            GOLDENS.mkdir(parents=True)
            for name, text in found.items():
                (GOLDENS / name).write_text(text)
        self.assertEqual(sorted(found), sorted(path.name for path in GOLDENS.iterdir()))
        for name, text in found.items():
            with self.subTest(golden=name):
                self.assertEqual((GOLDENS / name).read_text(), text)


class BoundaryTests(ShapeTestCase):
    """One filtered browser UI with the judge and a published port beside the
    model services: every kind of container at once."""

    def setUp(self) -> None:
        super().setUp()
        self.host = HOSTS[0]
        self.session = session(
            ui=UI, access="filtered", judge=True, ports=((4300, 80),), copies=(CLOUD, GIT), memory=Path("/memory")
        )
        settings = self.settings(LLM_DASHBOARD="true")
        shape = (self.host, settings, self.session)
        self.stack = {
            container.role: container
            for container in (
                llama(self.host, settings),
                judge(self.host, settings),
                services.model_publisher(self.host, settings),
                services.agent(*shape),
                services.ui(*shape),
                services.proxy(*shape),
                services.publisher(*shape),
                services.ui_forwarder(*shape, 4299),
            )
        }

    def test_only_publishers_and_the_proxy_have_a_network(self) -> None:
        self.assertEqual(
            {role: container.network for role, container in self.stack.items()},
            {
                **{"llama": "none", "judge": "none", "agent": "none", "ui": "none"},
                **{"model-publish": "publish", "publish": "publish", "ui-forward": "publish", "proxy": "out"},
            },
        )
        ports = {role for role, container in self.stack.items() if container.ports}
        self.assertEqual(ports, {"model-publish", "publish", "ui-forward"})

    def test_containers_without_a_network_get_the_shipped_name_files(self) -> None:
        for role, container in self.stack.items():
            shipped = {mount.target: mount.source for mount in container.mounts if mount.target in NAME_FILES}
            expected = {target: str(self.root / source) for target, source in NAME_FILES.items()}
            with self.subTest(role=role):
                self.assertEqual(shipped, expected if container.network == "none" else {})

    def test_a_socket_directory_is_writable_only_where_its_server_runs(self) -> None:
        found = {
            role: {
                (mount.source, mount.target): "ro" if mount.read_only else "rw"
                for mount in container.mounts
                if mount.volume
            }
            for role, container in self.stack.items()
        }
        model, judge = ("crate-model", "/run/tc/model"), ("crate-judge", "/run/tc/judge")
        proxy, served = ("crate-ui-x-proxy", "/run/tc/proxy"), ("crate-ui-x-in", "/run/tc/in")
        inside = {model: "ro", judge: "ro", proxy: "ro", served: "rw"}
        self.assertEqual(
            found,
            {
                **{"llama": {model: "rw"}, "judge": {judge: "rw"}, "model-publish": {model: "ro"}},
                **{"agent": inside, "ui": inside, "proxy": {proxy: "rw"}},
                **{"publish": {served: "ro"}, "ui-forward": {served: "ro"}},
            },
        )

    def test_the_host_paths_a_container_may_write(self) -> None:
        inside = ["/src/a project", "/agents/pi/project-x/.pi/agent/sessions", "/agents/pi/project-x/.ui-state"]
        expected = {
            "llama": [str(self.root / "data/metrics")],
            "agent": [*inside, "/memory"],
            "ui": [*inside, "/memory"],
            "proxy": ["/agents/egress/project-x/agent-x.jsonl"],
        }
        for role, container in self.stack.items():
            written = [mount.source for mount in container.mounts if not mount.volume and not mount.read_only]
            self.assertEqual(written, expected.get(role, []), role)

    def test_only_the_session_container_mounts_its_keys(self) -> None:
        private = self.root / "build" / "sessions" / "tokencrate" / "ui-x.private"
        for role, container in self.stack.items():
            keys = [mount for mount in container.mounts if Path(mount.source).is_relative_to(private)]
            self.assertEqual(
                [(mount.source, mount.target, mount.read_only) for mount in keys],
                [
                    (str(private / "cloud-keys"), "/etc/tokencrate/cloud-keys", True),
                    (str(private / "git-tokens"), "/etc/tokencrate/git-tokens", True),
                ]
                if role in ("agent", "ui")
                else [],
                role,
            )
            # Nor does any mount a directory above the copies.
            above = [m.source for m in container.mounts if not m.volume and private.is_relative_to(m.source)]
            self.assertEqual(above, [], role)

    def test_no_two_mounts_share_a_target(self) -> None:
        for role, container in self.stack.items():
            targets = [entry.target for entry in (*container.mounts, *container.tmpfs)]
            self.assertEqual(len(targets), len(set(targets)), role)

    def test_both_ends_of_every_socket_name_the_same_path(self) -> None:
        def specs(words: tuple[str, ...], kind: str) -> dict[str, int]:
            """{socket: port} of the shim specs of a kind."""
            pairs = [word.split(":", 1)[1].split("=") for word in words if word.startswith(f"{kind}:")]
            return {(a if kind == "out" else b): int(b if kind == "out" else a) for a, b in pairs}

        shim = tuple(dict(self.stack["ui"].environment)["TOKENCRATE_SHIM"].split())
        reached, served = specs(shim, "in"), specs(shim, "out")
        listening = {}
        for role in ("llama", "judge"):
            container = self.stack[role]
            loopback, socket = container.command[container.command.index("--host") + 1].split(",")
            self.assertEqual((loopback, dict(container.environment)["TOKENCRATE_SOCKET"]), ("127.0.0.1", socket))
            listening[role] = socket
        (proxy,) = specs(self.stack["proxy"].command, "out")
        self.assertEqual(reached, {listening["llama"]: 4201, listening["judge"]: 4202, proxy: 3128})
        self.assertEqual(self.stack["model-publish"].command[3:], (listening["llama"], "8080"))
        published = specs(self.stack["publish"].command, "pub")
        self.assertEqual(served, published | {self.stack["ui-forward"].command[3]: UI.ui.port})
        self.assertEqual(self.stack["publish"].ports, tuple((4300, port) for port in published.values()))

    def test_the_helpers_and_volumes_of_a_session_are_found_by_its_labels(self) -> None:
        labels = (
            ("io.tokencrate.session", "ui-x"),
            ("io.tokencrate.wrapper", "7:1"),
            ("io.tokencrate.ui", "x"),
        )
        for role in ("agent", "ui", "proxy", "publish", "ui-forward"):
            self.assertEqual(self.stack[role].labels, labels, role)
        for volume in services.session_volumes(self.host, self.session).values():
            self.assertEqual(volume.labels, labels)

    def test_a_session_has_only_the_volumes_it_needs(self) -> None:
        for start, expected in (
            (session(), []),
            (session(access="report"), ["proxy"]),
            (session(ports=((1, 1),)), ["in"]),
            (session(ui=UI), ["in"]),
            (self.session, ["proxy", "in"]),
        ):
            self.assertEqual(list(services.session_volumes(self.host, start)), expected)

    def test_a_session_without_the_judge_has_no_way_to_it(self) -> None:
        for shape, start in ((services.agent, session()), (services.ui, session(ui=UI, access="filtered"))):
            container = shape(self.host, self.settings(LLM_JUDGE_SERVER="true"), start)
            self.assertNotIn(services.judge_volume(self.host).name, [mount.source for mount in container.mounts])
            environment = dict(container.environment)
            self.assertNotIn("judge", environment["TOKENCRATE_SHIM"])
            self.assertEqual(environment["TOKENCRATE_JUDGE_URL"], "")


class ShapeTests(ShapeTestCase):
    def test_the_model_services_and_their_publisher_take_the_restart_policy(self) -> None:
        settings = self.settings(RESTART_POLICY="unless-stopped")
        for shape in (llama, judge, services.model_publisher):
            self.assertEqual(shape(HOSTS[0], settings).restart, "unless-stopped", shape.__name__)

    def test_a_changed_file_that_is_read_once_changes_the_container(self) -> None:
        for shape, file in (
            (llama, "build/models.ini"),
            (llama, "config/llama/ui-config.json"),
            (services.model_publisher, "services/agents/http-forward.js"),
        ):
            before = shape(HOSTS[0], self.settings())
            self.assertEqual(before, shape(HOSTS[0], self.settings()))
            self.write(file, "changed\n")
            self.assertNotEqual(before, shape(HOSTS[0], self.settings()), file)

    def test_the_configuration_label_is_what_a_session_start_compares(self) -> None:
        # The chat UI's defaults are not part of it: no session needs them.
        settings = self.settings()
        self.write("config/llama/ui-config.json", "changed\n")
        self.assertEqual(
            dict(llama(HOSTS[0], settings).labels)["io.tokencrate.config-sha256"], runtime.config_digest(settings)
        )

    def test_rocm_without_its_compute_node_is_refused_naming_the_setting(self) -> None:
        self.backend, self.kfd_problem = "rocm", "/dev/kfd does not exist"
        for shape, key in ((llama, "LLM_DEVICE"), (judge, "LLM_JUDGE_DEVICE")):
            with self.assertRaisesRegex(TokenCrateError, f"^{key}=amd with the ROCm backend: /dev/kfd does not exist"):
                shape(HOSTS[0], self.settings(**AMD))

    def test_the_judge_has_as_long_as_its_device_takes(self) -> None:
        for values, timeout in (
            ({}, "120000"),
            ({"LLM_JUDGE_DEVICE": "nvidia"}, "5000"),
            ({"LLM_DEVICE": "cpu", "LLM_JUDGE_DEVICE": "amd"}, "180000"),
        ):
            with self.subTest(**values):
                environment = dict(services.agent(HOSTS[0], self.settings(**values), session()).environment)
                self.assertEqual(environment["TOKENCRATE_JUDGE_TIMEOUT_MS"], timeout)

    def test_a_process_limit_that_limits_nothing_is_refused(self) -> None:
        for value in ("0", "-1", "many", ""):
            with self.assertRaisesRegex(TokenCrateError, "^LLM_PIDS_LIMIT must be a number of processes"):
                llama(HOSTS[0], self.settings(LLM_PIDS_LIMIT=value))

    def test_the_shipped_files_a_container_mounts_exist(self) -> None:
        settings = env.load(SOURCE_ROOT, {})
        start = session(ui=UI, access="filtered", ports=((1, 1),))
        shape = (HOSTS[0], settings, start)
        with mock.patch("tokencrate.services._digest", return_value=""):
            containers = [
                llama(HOSTS[0], settings),
                services.model_publisher(HOSTS[0], settings),
                services.ui(*shape),
                services.proxy(*shape),
                services.publisher(*shape),
                services.ui_forwarder(*shape, 1),
            ]
        shipped = [SOURCE_ROOT / "services", SOURCE_ROOT / "config"]
        found = {mount.source for item in containers for mount in item.mounts if not mount.volume}
        found |= {item.seccomp for item in containers if item.seccomp}
        found = {path for path in found if any(Path(path).is_relative_to(directory) for directory in shipped)}
        self.assertEqual(sorted(path for path in found if not Path(path).exists()), [])
        self.assertIn(str(SOURCE_ROOT / "services/agents/hosts"), found)
        # What the proxy starts lies in the directory it mounts.
        script = services.proxy(*shape).command[0].removeprefix("/etc/tokencrate/egress/")
        self.assertTrue((SOURCE_ROOT / "services/egress" / script).is_file())

    def test_the_names_a_session_uses_are_its_loopback(self) -> None:
        address, *names = (SOURCE_ROOT / "services/agents/hosts").read_text().split()
        self.assertEqual(address, "127.0.0.1")
        container = services.agent(HOSTS[0], self.settings(), session(judge=True, access="filtered"))
        environment = dict(container.environment)
        judge = environment["TOKENCRATE_JUDGE_URL"].removeprefix("http://").split(":")[0]
        self.assertLessEqual({container.hostname, judge}, set(names))
        # A name left out of no_proxy would be asked of the proxy, which refuses it.
        self.assertLessEqual({address, *names}, set(environment["no_proxy"].split(",")))

    def test_every_file_names_the_same_session_ports(self) -> None:
        check = (SOURCE_ROOT / "services/agents/agent-check.sh").read_text()
        model = f"http://llama:{services.MODEL_PORT}"
        self.assertEqual(agentmodels.LLAMA_URL_FOR_AGENTS, model)
        self.assertIn(f"readonly LLAMA_URL={model}\n", check)
        for port in (services.MODEL_PORT, services.JUDGE_PORT, allowlists.FORWARD_PORT):
            self.assertIn(f"ports+=({port})\n", check)
        judge = (SOURCE_ROOT / "config/features/judge/feature.toml").read_text()
        self.assertEqual(set(re.findall(r"http://judge:[0-9]+", judge)), {services.JUDGE_URL})

    def test_the_judge_serves_the_weights_that_up_requires(self) -> None:
        weights = models.catalog(SOURCE_ROOT / "config")[runtime.JUDGE_WEIGHTS]
        self.assertEqual(services.JUDGE_MODEL, f"/models/{weights.main.destination}")

    def test_the_judge_feature_reads_what_a_session_gets_and_asks_for_the_judges_alias(self) -> None:
        feature = SOURCE_ROOT / "config/features/judge/judge"
        read = set(re.findall(r"process\.env\.(TOKENCRATE_JUDGE_\w+)", (feature / "index.js").read_text()))
        self.assertEqual(read, {"TOKENCRATE_JUDGE_URL", "TOKENCRATE_JUDGE_TIMEOUT_MS"})
        self.assertLessEqual(read, set(dict(services.agent(HOSTS[0], self.settings(), session()).environment)))
        command = judge(HOSTS[0], self.settings()).command
        alias = command[command.index("--alias") + 1]
        self.assertIn(f'const MODEL = "{alias}";', (feature / "client.js").read_text())

    def test_a_question_to_the_judge_fits_one_micro_batch(self) -> None:
        command = judge(HOSTS[0], self.settings()).command
        sizes = [command[command.index(flag) + 1] for flag in ("--ctx-size", "--batch-size", "--ubatch-size")]
        self.assertEqual(set(sizes), {services.JUDGE_CONTEXT})


class AmdHostTests(unittest.TestCase):
    """The model services on a host with one AMD GPU, from its device files."""

    def setUp(self) -> None:
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="tokencrate-services-")))
        self.addCleanup(shutil.rmtree, self.root)

    def settings(self, **values: str) -> env.Settings:
        return env.load(SOURCE_ROOT, {"LLM_DEVICE": "amd", **values})

    def amd_host(self, mode: int = 0o666, kfd: int | None = None, gfx_target_version: int = 100306) -> Path:
        """A sysfs and /dev tree with one AMD render node (renderD128, 226:128)
        of `mode`, group 989, and with `kfd` a compute node of that mode,
        group 990, whose topology names the render node's gfx target."""
        root = Path(tempfile.mkdtemp(dir=self.root))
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
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("tokencrate.devices.os.stat", side_effect=fake_stat)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("tokencrate.devices.os.access", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return root

    def llama(self, host: Host, **values: str) -> Container:
        with mock.patch("tokencrate.services._digest", return_value=""):
            return llama(host, self.settings(**values))

    def test_auto_chooses_rocm_only_for_a_supported_gpu_with_a_usable_compute_node(self) -> None:
        for kfd, version, nodes in (
            (0o666, 110000, ["kfd", "renderD128"]),
            (None, 110000, ["renderD128"]),
            (0o666, 100306, ["renderD128"]),
        ):
            with self.subTest(kfd=kfd, gfx_target_version=version):
                self.amd_host(kfd=kfd, gfx_target_version=version)
                gpu = self.llama(HOSTS[0])
                self.assertEqual([Path(node).name for node in gpu.devices], nodes)
                self.assertEqual(gpu.groups, ())
        # Set explicitly, ROCm is refused without the compute node.
        self.amd_host(kfd=None)
        with self.assertRaisesRegex(TokenCrateError, "LLM_DEVICE=amd with the ROCm backend: .*kfd does not exist"):
            self.llama(HOSTS[0], LLM_AMD_BACKEND="rocm")

    def test_a_node_not_everyone_may_open_adds_its_group(self) -> None:
        self.amd_host(mode=0o660, kfd=0o660)
        groups = {
            (host.engine, backend): self.llama(host, LLM_AMD_BACKEND=backend).groups
            for host in HOSTS
            for backend in ("vulkan", "rocm")
        }
        self.assertEqual(
            groups,
            {
                ("podman", "vulkan"): ("keep-groups",),
                ("podman", "rocm"): ("keep-groups",),
                ("docker", "vulkan"): ("989",),
                ("docker", "rocm"): ("989", "990"),
            },
        )

    def test_a_host_without_an_amd_render_node_is_refused_naming_the_setting(self) -> None:
        root = self.amd_host()
        (root / "sys/class/drm/renderD128/device/vendor").write_text("0x10de\n")
        with self.assertRaisesRegex(TokenCrateError, "^LLM_DEVICE=amd needs the render node of an AMD GPU"):
            self.llama(HOSTS[0])


if __name__ == "__main__":
    unittest.main()
