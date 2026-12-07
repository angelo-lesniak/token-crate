"""Repository contracts that need no container engine.

Every test parses the artifact it inspects (Compose YAML, JSON, TOML, the
Dockerfiles, the Markdown pages) and fails with the rule it enforces.
Behavior is proven elsewhere: the package by the other unit tests, the
images and the running stack by tests/integration.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:
    raise ImportError(
        "the repository contracts need PyYAML: python3 -m pip install -r requirements-dev.txt "
        "(a silent skip would hollow out the gate, so the dependency is mandatory)"
    ) from None

from tests.support import HOME_IN_CONTAINER, home_tmpfs_directories
from tokencrate import PROJECT_ROOT, agenthome, env, features, profiles, runtime, session, stacks, uis
from tokencrate.cli import USAGE
from tokencrate.env import PIN_KEYS

# The pinned keys come from the package; none may grow a duplicate default
# in a Dockerfile or Compose file. Host-side inputs are not image build inputs.
BUILD_PIN_KEYS = set(PIN_KEYS) - {"CUDA_MIN_DRIVER_MAJOR"}
AGENT_SERVICES = ("agent-pi", "agent-omp")
# Docker's default seccomp profile, which every agent container loads on
# both engines: byte-for-byte seccomp/default.json of
# https://github.com/moby/profiles at tag seccomp/v0.3.0 (Apache-2.0), the
# version Docker Engine 29.10 vendors. A bump must change the hash.
SECCOMP_PROFILE = "services/agents/seccomp.json"
SECCOMP_PROFILE_SHA256 = "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6"
SECCOMP_PROFILE_SOURCE = "${TOKENCRATE_ROOT:?set by bin/tokencrate}/" + SECCOMP_PROFILE
# The browser-UI service is the pi image with another command; the forwarder publishes it.
UI_SERVICES = ("agent-ui", "ui-forward")
# Publishes the ports a terminal session or a browser UI names (`--publish`).
PUBLISH_SERVICE = "port-forward"
# The model services' forwarders on the default network, the same script.
MODEL_FORWARDERS = ("llama-forward", "judge-forward")
# The dashboard services: the exporter on the Node image, VictoriaMetrics, Grafana,
# and with the GPU the DCGM exporter in its own profile.
DASHBOARD_SERVICES = ("llama-exporter", "victoriametrics", "grafana", "gpu-exporter")
# The memory server of the hindsight feature (Compose profile `memory`).
MEMORY_SERVICE = "hindsight"
# The decision model of the judge feature (Compose profile `judge`).
JUDGE_SERVICE = "judge"
# One per session that needs one (Compose profile `session-proxy`): the
# relay of the model services and the allowlist's forward proxy.
SESSION_PROXY = "session-proxy"
# What each service may carry, so a second key cannot undo a hardening one
# (`privileged`, `pid`, `network_mode`, `cap_add`, `devices`), and its bind
# targets outside the home, so no service gains a bind the tests do not
# name; the home binds are pinned per agent in assert_agent_service.
HARDENED_KEYS = {"init", "read_only", "cap_drop", "security_opt", "user", "pids_limit", "tmpfs", "networks"}
AGENT_KEYS = HARDENED_KEYS | {
    "mem_limit",
    "image",
    "build",
    "profiles",
    "stdin_open",
    "tty",
    "working_dir",
    "environment",
    "volumes",
}
SERVICE_KEYS = {
    "llama": HARDENED_KEYS
    | {"image", "build", "restart", "stop_grace_period", "depends_on", "volumes", "environment", "labels"},
    "llama-forward": HARDENED_KEYS | {"image", "restart", "sysctls", "ports", "environment", "volumes", "command"},
    "judge-forward": HARDENED_KEYS
    | {"image", "profiles", "restart", "sysctls", "ports", "environment", "volumes", "command"},
    "agent-pi": AGENT_KEYS,
    "agent-omp": AGENT_KEYS,
    "agent-ui": AGENT_KEYS | {"labels", "command"},
    "ui-forward": HARDENED_KEYS | {"image", "profiles", "labels", "ports", "environment", "volumes", "command"},
    # Its ports are `run --publish` arguments, one per published port.
    "port-forward": HARDENED_KEYS | {"image", "profiles", "sysctls", "labels", "environment", "volumes", "command"},
    "llama-exporter": HARDENED_KEYS | {"image", "profiles", "environment", "volumes", "command"},
    "victoriametrics": HARDENED_KEYS | {"image", "profiles", "volumes", "command"},
    "grafana": HARDENED_KEYS | {"image", "profiles", "ports", "environment", "volumes"},
    "gpu-exporter": HARDENED_KEYS | {"image", "profiles", "environment"},
    "hindsight": HARDENED_KEYS | {"image", "profiles", "shm_size", "stop_grace_period", "environment", "volumes"},
    "judge": HARDENED_KEYS
    | {
        "image",
        "build",
        "profiles",
        "restart",
        "stop_grace_period",
        "depends_on",
        "entrypoint",
        "command",
        "volumes",
        "environment",
    },
    SESSION_PROXY: HARDENED_KEYS | {"image", "build", "profiles", "sysctls", "labels", "volumes"},
}
AGENT_MOUNTS = {
    "${LLM_AGENT_PROJECT_DIR:-/workspace}",
    "/opt/tokencrate/skills",
    "/opt/tokencrate/skills-local",
    "/etc/tokencrate/agent",
}
MOUNT_TARGETS = {
    "llama": {
        "/models",
        f"/etc/tokencrate/{profiles.CONFIG_FILE_NAME}",
        "/etc/tokencrate/chat-templates",
        "/etc/tokencrate/ui-config.json",
    },
    "agent-pi": AGENT_MOUNTS | {"/etc/tokencrate/agent-generated/models.json"},
    "agent-omp": AGENT_MOUNTS | {"/etc/tokencrate/agent-generated/models.yml"},
    "agent-ui": AGENT_MOUNTS | {"/etc/tokencrate/agent-generated/models.json"},
    "ui-forward": {"/etc/tokencrate/ui-forward.js"},
    "port-forward": {"/etc/tokencrate/port-forward.js"},
    "llama-forward": {"/etc/tokencrate/port-forward.js"},
    "judge-forward": {"/etc/tokencrate/port-forward.js"},
    "llama-exporter": {"/etc/tokencrate/llama-exporter.js"},
    "victoriametrics": {"/etc/tokencrate/scrape.yaml", "/victoria-metrics-data"},
    "grafana": {"/etc/tokencrate/provisioning"},
    "gpu-exporter": set(),
    "hindsight": {"/home/hindsight/.pg0"},
    "judge": {"/models"},
    SESSION_PROXY: {"/etc/tokencrate/egress"},
}
# Where a bind may come from: the checkout, a storage setting, or the
# per-start project and home. The engine socket and a host directory have
# no such source.
MOUNT_SOURCES = (
    "./",
    "${TOKENCRATE_ROOT:?",
    "${LLM_WEIGHTS_DIR:?",
    "${LLM_SKILLS_DIR:?",
    "${LLM_LOCAL_SKILLS_DIR:?",
    "${LLM_AGENTS_DIR:?",
    "${LLM_AGENT_PROJECT_DIR:-",
    "${TOKENCRATE_AGENT_HOME:-",
    "${TOKENCRATE_SESSION_DIR:?",
    "${TOKENCRATE_PROXY_LOG:-",
)
# The overlays of the model services: a GPU backend's per service
# (compose.yaml is the CPU configuration of both), and the group that opens
# an AMD node.
MODEL_OVERLAYS = tuple(
    f"compose/{service}-{kind}.yaml"
    for service in ("llama", JUDGE_SERVICE)
    for kind in ("cuda", "vulkan", "rocm", "render-group")
)
COMPOSE_FILES = (
    "compose.yaml",
    *MODEL_OVERLAYS,
    "compose/podman.yaml",
    "compose/docker.yaml",
    "compose/agent-egress.yaml",
    "compose/agent-llama.yaml",
    "compose/agent-memory.yaml",
    "compose/agent-render-node.yaml",
    "compose/agent-render-group.yaml",
    "compose/agent-session.yaml",
    "compose/agent-filtered.yaml",
    "compose/agent-peers.yaml",
    "compose/agent-relay-memory.yaml",
    "compose/session-proxy.yaml",
    "compose/session-proxy-offline.yaml",
)
# The internal networks: agents and the model; the browser UI, the model, and
# the forwarder; the dashboard services and the model; the memory server and
# the sessions with a route out that asked for it; the filtered sessions
# that keep their peers; the model services and their forwarders.
# ui-publish carries the forwarder's published port alone,
# dashboard-publish Grafana's.
INTERNAL_NETWORKS = ("agents", "ui", "dashboard", "memory", "filtered", "model")
# The variables one agent or UI start sets, and the labels `up` and a
# session proxy's start set: the only ones a Compose file may give a fallback, because both parsers
# interpolate every service on every call (compose.yaml, the interpolation
# note). Every setting of .env.example is required instead.
PER_START_VARIABLES = {
    "LLM_AGENT_PROJECT_DIR",
    "TOKENCRATE_AGENT_HOME",
    "TOKENCRATE_PROFILE",
    "TOKENCRATE_FEATURES_TAG",
    "TOKENCRATE_AGENT_PIDS_LIMIT",
    "TOKENCRATE_SKILLS",
    "TOKENCRATE_PI_MODEL_LIST",
    "TOKENCRATE_CONFIG_SHA256",
    "TOKENCRATE_UI",
    "TOKENCRATE_UI_COMMAND",
    "TOKENCRATE_UI_PORT",
    "TOKENCRATE_UI_STATE",
    "TOKENCRATE_UI_HOST_PORT",
    "TOKENCRATE_PUBLISH_TARGET",
    "TOKENCRATE_PUBLISH",
    "TOKENCRATE_LLAMA_ADDRESS",
    "TOKENCRATE_PROXY_LOG",
}
# Optional settings: commented out in .env.example, so the wrapper exports
# them only when .env names them.
OPTIONAL_SETTINGS = {"GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"}
MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\((?P<target>[^)]+)\)")
# Every `${NAME...}` reference with its operator: `:-` (fallback), `:?` or
# `?` (required), or none.
COMPOSE_VARIABLE_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)(:-|:\?|\?|)")
# Every base image is pulled by the pinned digest, never by the tag alone.
PINNED_FROM_RE = re.compile(r":\$\{[A-Z_]+_TAG\}@sha256:\$\{[A-Z_]+_DIGEST\}")


def read_text(relative: str) -> str:
    return (PROJECT_ROOT / relative).read_text(encoding="utf-8")


class ComposeLoader(yaml.SafeLoader):
    """The Compose merge tags an overlay may carry; `!override` replaces the
    base value instead of merging into it (both Compose parsers honour it)."""


ComposeLoader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node))
ComposeLoader.add_constructor("!reset", lambda loader, node: None)


def load_yaml(relative: str) -> dict:
    document = yaml.load(read_text(relative), Loader=ComposeLoader)
    if not isinstance(document, dict):
        raise AssertionError(f"{relative} did not parse to a YAML mapping")
    return document


def markdown_pages() -> list[Path]:
    """The tracked Markdown files: what ships, not a reviewer's notes or a
    report left in the checkout. A `git archive` extract has no work tree
    (the gate runs there too), so it scans the directory instead."""
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.md"], cwd=PROJECT_ROOT, capture_output=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        skipped = {".git", "data", "local", "build", "reports"}
        return sorted(path for path in PROJECT_ROOT.rglob("*.md") if not skipped & set(path.parts))
    return sorted(path for path in (PROJECT_ROOT / p for p in listed.decode().split("\0") if p) if path.is_file())


def walk_strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from walk_strings(key)
            yield from walk_strings(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from walk_strings(item)


def find_mount(service: dict, target: str) -> dict | None:
    for mount in service.get("volumes") or []:
        if isinstance(mount, dict) and mount.get("target") == target:
            return mount
    return None


def heading_anchors(text: str) -> set[str]:
    """The anchors GitHub derives from a page's headings."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in text.splitlines():
        if not line.startswith("#"):
            continue
        title = line.lstrip("#").strip()
        base = "".join(character for character in title.lower() if character.isalnum() or character in " -_")
        base = base.replace(" ", "-")
        count = counts.get(base, 0)
        counts[base] = count + 1
        anchors.add(base if count == 0 else f"{base}-{count}")
    return anchors


class ProjectContractTests(unittest.TestCase):
    def service(self, compose: dict, name: str) -> dict:
        service = compose.get("services", {}).get(name)
        self.assertIsInstance(service, dict, f"compose.yaml must define the {name} service")
        return service

    def assert_hardened(self, name: str, service: dict) -> None:
        self.assertIs(service.get("read_only"), True, f"service {name} must set read_only: true")
        self.assertIn("ALL", service.get("cap_drop") or [], f"service {name} must drop all Linux capabilities")
        self.assertIn(
            "no-new-privileges:true",
            service.get("security_opt") or [],
            f"service {name} must set security_opt no-new-privileges:true",
        )
        self.assertTrue(service.get("pids_limit"), f"service {name} must set pids_limit")

    def assert_mount(self, name: str, service: dict, target: str, source: str, *, read_only: bool) -> None:
        mount = find_mount(service, target)
        how = "read-only" if read_only else "read-write"
        self.assertIsNotNone(mount, f"service {name} must mount {source} at {target} {how}")
        self.assertEqual(mount.get("source"), source, f"service {name} must mount {target} from {source}")
        self.assertEqual(bool(mount.get("read_only")), read_only, f"service {name} must mount {target} {how}")

    def test_yaml_mappings_have_no_duplicate_keys(self) -> None:
        # A duplicate key in a literal YAML mapping silently overwrites the
        # earlier one, so a hardening line could vanish without a diff hunk
        # that says so.
        def walk(node: yaml.Node, relative: Path, path: tuple[str, ...] = ()) -> None:
            if isinstance(node, yaml.MappingNode):
                seen: set[str] = set()
                for key_node, value_node in node.value:
                    key = key_node.value if isinstance(key_node, yaml.ScalarNode) else "<complex>"
                    self.assertFalse(
                        key != "<<" and key in seen, f"duplicate YAML key in {relative}: {'.'.join((*path, key))}"
                    )
                    seen.add(key)
                    walk(value_node, relative, (*path, key))
            elif isinstance(node, yaml.SequenceNode):
                for index, item in enumerate(node.value):
                    walk(item, relative, (*path, str(index)))

        paths = [PROJECT_ROOT / "compose.yaml", *sorted((PROJECT_ROOT / "compose").glob("*.yaml"))]
        paths.extend(sorted((PROJECT_ROOT / ".github" / "workflows").glob("*.yml")))
        for path in paths:
            node = yaml.compose(path.read_text(encoding="utf-8"))
            if node is not None:
                walk(node, path.relative_to(PROJECT_ROOT))

    def test_the_llama_image_boots_the_rendered_configuration(self) -> None:
        self.assertIn(
            f"/etc/tokencrate/{profiles.CONFIG_FILE_NAME}",
            read_text("services/llama/Dockerfile"),
            f"services/llama/Dockerfile must boot /etc/tokencrate/{profiles.CONFIG_FILE_NAME}",
        )

    def test_llama_server_refuses_media_urls_of_private_addresses(self) -> None:
        """Pins llama-server's refusal of media URLs (image_url) that point
        to private addresses: llama sits on `ui` and `dashboard` as well as
        `agents` and downloads a chat request's image URLs itself, so that
        refusal alone keeps a terminal session off those networks. It is the
        default of `--media-allow-private-urls` (and of the MCP proxy's
        `--ui-mcp-proxy-allow-private-urls`) in b12826, read from its --help.
        Pinned: no Compose file, llama Dockerfile line, or rendered models.ini
        sets either switch or its LLAMA_ARG_ variable, and [server.extra]
        cannot pass one; the build pin stays at b12826 or later; and the
        image build fails when --help stops saying the default is disabled
        (services/llama/Dockerfile), which catches an upstream change on a
        bump. No runtime test sends a private media URL: that needs a
        projector loaded."""
        private_urls = re.compile(r"allow[-_]private[-_]urls", re.IGNORECASE)
        for relative in COMPOSE_FILES:
            for text in walk_strings(load_yaml(relative)):
                self.assertNotRegex(text, private_urls, f"{relative} lets llama-server fetch private addresses")
        # Every instruction counts (ARG, ENV, CMD, RUN, ENTRYPOINT); comment
        # lines do not, and the help check below is the one allowed mention.
        lines = read_text("services/llama/Dockerfile").splitlines()
        dockerfile = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
        for help_check in (
            '--help 2>&1 | grep -A1 -E "^--media-allow-private-urls "',
            'grep -F "(default: disabled, only public addresses)"',
        ):
            self.assertIn(help_check, dockerfile)
            dockerfile = dockerfile.replace(help_check, "")
        self.assertNotRegex(dockerfile, private_urls, "the llama Dockerfile lets llama-server fetch private addresses")
        self.assertEqual([key for key in profiles.EXTRA_KEYS if private_urls.search(key)], [])
        configuration = profiles.load(PROJECT_ROOT / "config", 0)
        rendered = [profiles.RenderedProfile(profile, True, [], "") for profile in configuration.profiles]
        self.assertNotRegex(profiles.build_config(rendered, configuration.weights_catalog, ""), private_urls)
        self.assertGreaterEqual(env.pinned_llama_build(env.load_pins(PROJECT_ROOT / "pins.env")), 12826)

    def test_pins_env_is_the_only_place_a_pinned_value_lives(self) -> None:
        for dockerfile in ("services/llama/Dockerfile", "services/agents/Dockerfile", "services/egress/Dockerfile"):
            text = read_text(dockerfile)
            for key in sorted(BUILD_PIN_KEYS):
                default = re.search(rf"^ARG {re.escape(key)}=.*$", text, re.MULTILINE)
                self.assertIsNone(default, f"pinned ARG {key} has a duplicate default in {dockerfile}")
            for line in text.splitlines():
                if line.startswith("FROM "):
                    self.assertRegex(line, PINNED_FROM_RE, f"{dockerfile} must pin the base image by tag and digest")
        compose_strings = [value for relative in COMPOSE_FILES for value in walk_strings(load_yaml(relative))]
        for key in sorted(BUILD_PIN_KEYS):
            pattern = re.compile(rf"\$\{{{re.escape(key)}:-([^}}]*)\}}")
            for value in compose_strings:
                for match in pattern.finditer(value):
                    self.assertFalse(match.group(1), f"pinned value {key} has a duplicate Compose default ({value})")

    def test_the_session_proxy_installs_the_pinned_squid(self) -> None:
        # squid requires squid-common at its own version or newer, so both
        # are pinned; apt refuses a version the mirrors do not serve.
        build = load_yaml("compose.yaml")["services"][SESSION_PROXY]["build"]
        self.assertEqual(build["dockerfile"], "services/egress/Dockerfile")
        self.assertEqual(build["args"]["SQUID_VERSION"], "${SQUID_VERSION:?pin it in pins.env}")
        self.assertIn(
            'squid="${SQUID_VERSION}" squid-common="${SQUID_VERSION}"', read_text("services/egress/Dockerfile")
        )

    def test_each_backend_builds_the_one_llama_image_from_its_own_pins(self) -> None:
        # compose.yaml builds both model services from the CPU pins, and each
        # GPU overlay replaces the image and the two build arguments with its
        # backend's, for one service; the Dockerfile is the same for all four.
        compose = load_yaml("compose.yaml")["services"]
        for relative, service, backend in [
            ("compose.yaml", "llama", "CPU"),
            ("compose.yaml", JUDGE_SERVICE, "CPU"),
            *(
                (f"compose/{service}-{backend.lower()}.yaml", service, backend)
                for service in ("llama", JUDGE_SERVICE)
                for backend in ("CUDA", "VULKAN", "ROCM")
            ),
        ]:
            with self.subTest(file=relative, service=service):
                entry = compose[service] if relative == "compose.yaml" else load_yaml(relative)["services"][service]
                tag, digest = (f"${{LLAMA_CPP_{backend}_{kind}:?pin it in pins.env}}" for kind in ("TAG", "DIGEST"))
                self.assertEqual(entry["image"], f"tokencrate/llama:{tag}")
                self.assertEqual(entry["build"]["args"], {"LLAMA_CPP_TAG": tag, "LLAMA_CPP_DIGEST": digest})
                if relative == "compose.yaml":
                    self.assertEqual(entry["build"]["dockerfile"], "services/llama/Dockerfile")
                else:
                    self.assertEqual(set(entry["build"]), {"args"}, "an overlay keeps compose.yaml's Dockerfile")
        self.assertEqual(set(env.LLAMA_TAG_KEYS), {"cuda", "vulkan", "rocm", "cpu"})
        # Every overlay the wrapper can name exists and is listed, and no other.
        shipped = {f"compose/{path.name}" for path in (PROJECT_ROOT / "compose").glob("*-*.yaml")} - {
            name for name in COMPOSE_FILES if name.startswith(("compose/agent-", "compose/session-proxy"))
        }
        self.assertEqual(shipped, set(MODEL_OVERLAYS))
        self.assertIn('f"compose/{service}-{backend}.yaml"', read_text("tokencrate/engine.py"))
        self.assertIn('f"compose/{service}-render-group.yaml"', read_text("tokencrate/engine.py"))

    def test_a_gpu_reaches_a_model_service_only_through_its_overlay(self) -> None:
        # NVIDIA's CDI device on the CUDA overlays (and the dashboard's GPU
        # exporter beside llama's); the one AMD render node the wrapper
        # found on Vulkan and ROCm, plus ROCm's compute node; nothing else.
        expected = {
            "cuda": ["${GPU_DEVICE:?exported by bin/tokencrate from .env}"],
            "vulkan": ["${TOKENCRATE_AMD_RENDER_NODE:?set by bin/tokencrate}"],
            "rocm": ["/dev/kfd", "${TOKENCRATE_AMD_RENDER_NODE:?set by bin/tokencrate}"],
        }
        for service in ("llama", JUDGE_SERVICE):
            for backend, devices in expected.items():
                overlay = load_yaml(f"compose/{service}-{backend}.yaml")["services"]
                self.assertEqual(overlay[service]["devices"], devices, f"{service} on {backend}")
            group = load_yaml(f"compose/{service}-render-group.yaml")["services"]
            self.assertEqual(group, {service: {"group_add": ["${TOKENCRATE_AMD_RENDER_GROUP:?set by bin/tokencrate}"]}})
        self.assertEqual(
            load_yaml("compose/llama-cuda.yaml")["services"]["gpu-exporter"], {"devices": expected["cuda"]}
        )
        for service in ("llama", JUDGE_SERVICE):
            cuda = load_yaml(f"compose/{service}-cuda.yaml")["services"][service]["environment"]
            self.assertEqual(cuda.get("NVIDIA_TF32_OVERRIDE"), "0", f"{service} on CUDA keeps fp32 GEMMs exact")

    def test_the_llama_service_publishes_on_loopback_through_its_forwarder_with_read_only_mounts(self) -> None:
        compose = load_yaml("compose.yaml")
        llama = self.service(compose, "llama")
        self.assert_hardened("llama", llama)
        self.assertNotIn("devices", llama, "compose.yaml is the CPU configuration; a GPU comes from an overlay")
        for name, target in (("llama-forward", "llama"), ("judge-forward", JUDGE_SERVICE)):
            forwarder = self.service(compose, name)
            self.assert_hardened(name, forwarder)
            self.assertEqual(
                forwarder["environment"],
                {"HOME": "/tmp", "TOKENCRATE_PUBLISH_TARGET": target, "TOKENCRATE_PUBLISH": "8080"},
                f"{name} forwards port 8080 to {target} by name",
            )
            self.assert_mount(
                name,
                forwarder,
                "/etc/tokencrate/port-forward.js",
                "${TOKENCRATE_ROOT:?set by bin/tokencrate}/services/agents/port-forward.js",
                read_only=True,
            )
            # On rootless Podman the first container with a route out turns
            # forwarding on for every bridge that exists (compose.yaml).
            self.assertEqual(self.service(compose, target).get("depends_on"), [name], f"{target} starts after {name}")
        ports = [str(port) for port in compose["services"]["llama-forward"]["ports"]]
        self.assertTrue(
            len(ports) == 1 and ports[0].startswith("127.0.0.1:") and ports[0].endswith(":8080"),
            f"llama-forward must publish llama's port on 127.0.0.1: {ports}",
        )
        self.assertEqual(compose["services"]["judge-forward"]["ports"], [], "the judge publishes nothing")
        models = find_mount(llama, "/models")
        self.assertIsNotNone(models, "the llama service must mount the model library at /models")
        self.assertTrue(
            str(models.get("source")).startswith("${LLM_WEIGHTS_DIR"), "the library comes from LLM_WEIGHTS_DIR"
        )
        self.assertIs(models.get("read_only"), True, "the llama service must mount /models read-only")
        for target, source in (
            (f"/etc/tokencrate/{profiles.CONFIG_FILE_NAME}", f"./build/{profiles.CONFIG_FILE_NAME}"),
            ("/etc/tokencrate/chat-templates", "./config/chat-templates"),
            ("/etc/tokencrate/ui-config.json", "./config/llama/ui-config.json"),
        ):
            self.assert_mount("llama", llama, target, source, read_only=True)
        environment = llama.get("environment") or {}
        self.assertEqual(
            environment.get("NVIDIA_VISIBLE_DEVICES"),
            "void",
            "the llama service must set NVIDIA_VISIBLE_DEVICES=void so CDI is the only device source",
        )
        self.assertEqual(
            environment.get("LLAMA_ARG_OFFLINE"),
            "1",
            "the llama service must set LLAMA_ARG_OFFLINE=1 so no model server downloads files at start",
        )
        exporter = self.service(compose, "gpu-exporter")
        self.assertNotIn("devices", exporter, "the GPU exporter's device request belongs in compose/llama-cuda.yaml")
        self.assertEqual(exporter["environment"].get("NVIDIA_VISIBLE_DEVICES"), "void")

    def test_the_network_layout_contains_agents_and_publishes_on_loopback_alone(self) -> None:
        # The placement the privacy model rests on, as invariants over who
        # shares a network with whom (tests/podman-compose.sh proves the same
        # from the rendered `run` arguments): the model and the judge server
        # sit on internal networks alone; their forwarders and the session
        # proxy are the only services on the default network, where
        # sessions with a route out reach the model services by a
        # forwarder's address, and the forwarders share `model` with the
        # model services alone; a publisher sits alone on its publish
        # network and holds no agent; the port forwarder sits on
        # `port-publish` alone here, and `publish.start` connects it to its
        # target's network at run time, which makes it, on `agents`, a
        # container with a route out: it connects only to the one address
        # it is given, and no session reaches its `port-publish` side
        # (`smoke --agent`); a terminal agent reaches the model and the
        # other offline sessions; a browser UI reaches the model and its
        # forwarder; the dashboard reaches the model and itself; every
        # published port binds the loopback address.
        compose = load_yaml("compose.yaml")
        networks = compose.get("networks") or {}
        internal = {name for name, network in networks.items() if (network or {}).get("internal")}
        self.assertEqual(
            internal, set(INTERNAL_NETWORKS), "the internal networks are agents, ui, dashboard, memory, filtered, model"
        )
        publish = {name for name in networks if name.endswith("-publish")}
        self.assertEqual(
            set(networks) - internal, {"default", *publish}, "every other network is default or a publisher's"
        )
        services = compose.get("services") or {}
        self.assertEqual(
            set(services),
            {
                "llama",
                *AGENT_SERVICES,
                *UI_SERVICES,
                PUBLISH_SERVICE,
                *MODEL_FORWARDERS,
                *DASHBOARD_SERVICES,
                MEMORY_SERVICE,
                JUDGE_SERVICE,
                SESSION_PROXY,
            },
            "compose.yaml must define exactly the llama, agent, UI, port forwarder, model forwarder, dashboard, "
            "memory, judge, and session proxy services; helpers run in-process",
        )
        placement = {name: set(service.get("networks") or ["default"]) for name, service in services.items()}
        for name, joined in placement.items():
            self.assertTrue(joined <= set(networks), f"{name} names an undefined network: {joined - set(networks)}")

        def neighbours(name: str) -> set[str]:
            return {other for other, joined in placement.items() if other != name and joined & placement[name]}

        self.assertEqual(
            {name for name, joined in placement.items() if "default" in joined}, {*MODEL_FORWARDERS, SESSION_PROXY}
        )
        for name in ("llama", JUDGE_SERVICE):
            self.assertLessEqual(placement[name], internal, f"{name} must sit on internal networks alone")
        self.assertEqual(
            {name for name, joined in placement.items() if "model" in joined},
            {"llama", JUDGE_SERVICE, *MODEL_FORWARDERS},
            "the model network carries the model services and their forwarders alone",
        )
        # The port forwarder's ports are `run --publish` arguments
        # (publish.publish_arguments, which tests/test_publish.py pins to
        # 127.0.0.1).
        self.assertNotIn("ports", services[PUBLISH_SERVICE])
        publishers = {name for name, service in services.items() if service.get("ports")} | {PUBLISH_SERVICE}
        for network in publish:
            members = {name for name, joined in placement.items() if network in joined}
            self.assertEqual(len(members), 1, f"{network} must carry exactly one service: {sorted(members)}")
            (member,) = members
            self.assertIn(member, publishers, f"{member} sits on {network} and publishes nothing")
            self.assertNotIn(member, (*AGENT_SERVICES, "agent-ui"), f"an agent ({member}) must not sit on {network}")
            self.assertNotIn("agents", placement[member], f"{member} has a route out and sits with terminal agents")
        self.assertEqual(placement[PUBLISH_SERVICE], {"port-publish"})
        self.assertEqual(
            publishers,
            {"llama-forward", *(name for name in publishers if placement[name] & publish)},
            "only publishers publish",
        )
        for name in publishers - {PUBLISH_SERVICE}:
            for port in services[name]["ports"]:
                self.assertTrue(str(port).startswith("127.0.0.1:"), f"{name} must publish on 127.0.0.1 alone: {port}")
        for name in AGENT_SERVICES:
            self.assertEqual(
                neighbours(name),
                {"llama", MEMORY_SERVICE, JUDGE_SERVICE, *AGENT_SERVICES} - {name},
                f"a terminal agent ({name}) reaches the model, the memory and judge servers, and the other "
                "offline sessions",
            )
        self.assertEqual(
            neighbours(MEMORY_SERVICE),
            {"llama", JUDGE_SERVICE, *AGENT_SERVICES},
            "the memory server reaches the model and the offline sessions, nothing else",
        )
        self.assertEqual(
            neighbours(JUDGE_SERVICE),
            {"llama", MEMORY_SERVICE, *AGENT_SERVICES, *UI_SERVICES, *MODEL_FORWARDERS},
            "the judge server shares the offline sessions' and the browser UIs' networks, and the model's",
        )
        # Its session network comes from compose/session-proxy.yaml; no
        # agent shares the default network with it.
        self.assertEqual(
            neighbours(SESSION_PROXY),
            set(MODEL_FORWARDERS),
            "a session proxy shares the default network with the model services' forwarders, nothing else",
        )
        for name in MODEL_FORWARDERS:
            self.assertEqual(
                neighbours(name),
                {"llama", JUDGE_SERVICE, SESSION_PROXY, *MODEL_FORWARDERS} - {name},
                f"{name} reaches the model services, and the session proxy and the other forwarder reach it",
            )
            self.assertEqual(
                services[name]["sysctls"],
                ["net.ipv4.ip_forward=0"],
                f"{name} routes nothing between the default network and the model services'",
            )
        self.assertEqual(
            services[SESSION_PROXY]["sysctls"],
            ["net.ipv4.ip_forward=0"],
            "a session proxy routes nothing between its session and the default network",
        )
        self.assertEqual(
            services[PUBLISH_SERVICE]["sysctls"],
            ["net.ipv4.ip_forward=0"],
            "a port forwarder routes nothing between port-publish and its target's network",
        )
        self.assertEqual(
            neighbours("agent-ui"),
            {"llama", "ui-forward", JUDGE_SERVICE},
            "a browser UI reaches the model, the judge server, and its forwarder",
        )
        for name in DASHBOARD_SERVICES:
            self.assertLessEqual(
                neighbours(name), {"llama", *DASHBOARD_SERVICES}, f"{name} reaches the model and the dashboard"
            )
        # Docker keeps a host address on an internal bridge unless told
        # otherwise; the overlay isolates exactly the internal networks.
        docker = load_yaml("compose/docker.yaml")
        self.assertEqual(
            {key for key in docker if not key.startswith("x-")},
            {"networks"},
            "compose/docker.yaml must set network options and nothing else",
        )
        self.assertEqual(set(docker["networks"]), internal, "compose/docker.yaml must cover the internal networks")
        for name, network in docker["networks"].items():
            options = (network or {}).get("driver_opts") or {}
            for key in ("com.docker.network.bridge.gateway_mode_ipv4", "com.docker.network.bridge.gateway_mode_ipv6"):
                self.assertEqual(
                    options.get(key), "isolated", f"compose/docker.yaml must set {key}: isolated on the {name} network"
                )

    def test_no_service_carries_a_key_or_a_bind_the_contracts_do_not_name(self) -> None:
        # The other tests pin what must be present; this one pins what must
        # be absent, since one more key or bind (`privileged`, the engine
        # socket, a host directory) widens a boundary without failing a
        # presence check. Each overlay carries its one concern and nothing else.
        compose = load_yaml("compose.yaml")
        self.assertEqual({key for key in compose if not key.startswith("x-")}, {"name", "services", "networks"})
        for name, service in compose["services"].items():
            with self.subTest(service=name):
                self.assertEqual(set(service), SERVICE_KEYS[name], f"{name} carries a key the contracts do not name")
                targets = set()
                for mount in service.get("volumes") or []:
                    self.assertIsInstance(mount, dict, f"{name}: every mount is a long-form bind: {mount}")
                    self.assertEqual(mount.get("type"), "bind", f"{name}: every mount is a bind: {mount}")
                    source = str(mount.get("source"))
                    self.assertTrue(source.startswith(MOUNT_SOURCES), f"{name} binds {source}, not a named source")
                    targets.add(mount["target"])
                outside_home = {target for target in targets if not target.startswith(HOME_IN_CONTAINER)}
                self.assertEqual(outside_home, MOUNT_TARGETS[name], f"{name} binds a target the contracts do not name")
        overlays = {
            # A backend's image, build arguments, and device, for one model
            # service; NVIDIA's environment; the group of an AMD node.
            "compose/llama-cuda.yaml": {
                "llama": {"image", "build", "devices", "environment"},
                "gpu-exporter": {"devices"},
            },
            "compose/judge-cuda.yaml": {JUDGE_SERVICE: {"image", "build", "devices", "environment"}},
            **{
                f"compose/{service}-{backend}.yaml": {service: {"image", "build", "devices"}}
                for service in ("llama", JUDGE_SERVICE)
                for backend in ("vulkan", "rocm")
            },
            **{
                f"compose/{service}-render-group.yaml": {service: {"group_add"}} for service in ("llama", JUDGE_SERVICE)
            },
            "compose/podman.yaml": {name: {"userns_mode"} for name in compose["services"]},
            # The route out, and no judge name with it.
            "compose/agent-egress.yaml": {
                "agent-pi": {"networks", "environment"},
                "agent-omp": {"networks", "environment"},
                "agent-ui": {"networks", "labels", "environment"},
            },
            # One render node, and the group that opens it; the wrapper names both.
            "compose/agent-render-node.yaml": {"agent-pi": {"devices"}, "agent-ui": {"devices"}},
            "compose/agent-render-group.yaml": {"agent-pi": {"group_add"}, "agent-ui": {"group_add"}},
        }
        for relative, expected in overlays.items():
            overlay = load_yaml(relative)
            self.assertEqual(
                {key for key in overlay if not key.startswith("x-")}, {"services"}, f"{relative} changes services alone"
            )
            self.assertEqual(
                {name: set(service) for name, service in overlay["services"].items()},
                expected,
                f"{relative} must set exactly the keys of its one concern",
            )

    def test_agent_containers_load_dockers_seccomp_profile_and_a_memory_limit_on_both_engines(self) -> None:
        # Podman's own profile allows `unshare -Ur`; Docker's refuses it
        # without CAP_SYS_ADMIN. compose.yaml sets both for every engine,
        # so no other Compose file may set or replace either.
        profile = PROJECT_ROOT / SECCOMP_PROFILE
        self.assertEqual(hashlib.sha256(profile.read_bytes()).hexdigest(), SECCOMP_PROFILE_SHA256)
        document = json.loads(profile.read_text(encoding="utf-8"))
        self.assertEqual(document["defaultAction"], "SCMP_ACT_ERRNO")
        unshare = [rule for rule in document["syscalls"] if "unshare" in rule["names"]]
        self.assertTrue(unshare and all(rule.get("includes", {}).get("caps") for rule in unshare), unshare)
        for relative in COMPOSE_FILES[1:]:
            for name, service in (load_yaml(relative).get("services") or {}).items():
                if name in (*AGENT_SERVICES, "agent-ui"):
                    self.assertFalse({"security_opt", "mem_limit"} & set(service or {}), f"{relative}: {name}")
        self.assertIn("LLM_AGENT_MEMORY_LIMIT", env.parse_env_file(PROJECT_ROOT / ".env.example"))

    def test_agent_services_run_hardened_on_the_internal_network_with_a_tmpfs_home(self) -> None:
        compose = load_yaml("compose.yaml")
        dockerfile = read_text("services/agents/Dockerfile")
        for name in (*AGENT_SERVICES, "agent-ui"):
            with self.subTest(service=name):
                self.assert_agent_service(name, self.service(compose, name), dockerfile)

    def assert_agent_service(self, name: str, service: dict, dockerfile: str) -> None:
        self.assert_hardened(name, service)
        # A start sets the limit its selection needs; without one, the
        # default the wrapper also starts from.
        self.assertEqual(
            service.get("pids_limit"), f"${{TOKENCRATE_AGENT_PIDS_LIMIT:-{features.AGENT_PIDS_LIMIT}}}", name
        )
        # Docker's seccomp profile on both engines, and the memory limit of
        # .env; no overlay replaces either (test_engine_overlays_leave_...).
        self.assertIn(f"seccomp={SECCOMP_PROFILE_SOURCE}", service.get("security_opt") or [], name)
        self.assertEqual(service.get("mem_limit"), "${LLM_AGENT_MEMORY_LIMIT:?exported by bin/tokencrate from .env}")
        for target in (
            "/opt/tokencrate/skills",
            "/opt/tokencrate/skills-local",
            "/etc/tokencrate/agent",
        ):
            mount = find_mount(service, target)
            self.assertTrue(mount is not None and mount.get("read_only") is True, f"{name}: {target} must be read-only")
        self.assert_mount(
            name,
            service,
            "${LLM_AGENT_PROJECT_DIR:-/workspace}",
            "${LLM_AGENT_PROJECT_DIR:-./local/project}",
            read_only=False,
        )
        # The service name and the agent name the entrypoint sees are the
        # same thing; the pi image is rendered from the features, so its
        # service builds the rendered Dockerfile's `agent` stage on top of
        # the static `pi` stage.
        agent = "pi" if name == "agent-ui" else name.removeprefix("agent-")
        filename = "models.json" if agent == "pi" else "models.yml"
        generated = find_mount(service, f"/etc/tokencrate/agent-generated/{filename}")
        self.assertIsNotNone(generated)
        self.assertTrue(generated["read_only"])
        # pi's list is chosen per start (session.prepare): the local one, or
        # the one without the local provider when LLM_MODEL_SERVER is false.
        listed = f"${{TOKENCRATE_PI_MODEL_LIST:-{profiles.PI_MODEL_LIST.name}}}" if agent == "pi" else filename
        self.assertTrue(generated["source"].endswith(f"/build/agents/{agent}/{listed}"), generated["source"])
        self.assertEqual(profiles.PI_CLOUD_ONLY_LIST.parent, profiles.PI_MODEL_LIST.parent)
        self.assertIsNone(find_mount(service, "/etc/tokencrate/agent-generated"))
        self.assertIn(agent, agenthome.AGENTS, f"{name} is not an agent of agenthome.AGENTS")
        # The home is a per-container tmpfs. The retained directories are its
        # only binds (both agents take their configuration from /etc/tokencrate
        # through the entrypoint, which writes it into the home), and every
        # ancestor of a bind has an owned tmpfs of its own.
        home = HOME_IN_CONTAINER
        # The UI state directory is the UI's own; compose.yaml carries the
        # variable, whose fallback only lets a render without the wrapper resolve.
        state = "${TOKENCRATE_UI_STATE:-.ui-state}" if name == "agent-ui" else None
        retained = session.persistent_directories(agent, state)
        home_mounts = {
            mount["target"]: mount
            for mount in service.get("volumes") or []
            if isinstance(mount, dict) and (mount["target"] == home or mount["target"].startswith(home + "/"))
        }
        self.assertEqual(
            set(home_mounts),
            {f"{home}/{relative}" for relative in retained},
            f"{name} must bind exactly the retained home directories",
        )
        for relative in retained:
            source = f"${{TOKENCRATE_AGENT_HOME:-./data/agents/{agent}}}/{relative}"
            self.assert_mount(name, service, f"{home}/{relative}", source, read_only=False)
        home_tmpfs = dict(
            item.split(":", 1)
            for item in service.get("tmpfs") or []
            if item.startswith(home + ":") or item.startswith(home + "/")
        )
        self.assertEqual(
            set(home_tmpfs),
            {str(Path(home) / relative) for relative in home_tmpfs_directories(agent)},
            f"{name} must provide a tmpfs for the home and every ancestor of a home bind, nothing else",
        )
        for target, options in home_tmpfs.items():
            self.assertIn(
                "exec", options.split(","), f"{name}: the tmpfs {target} must be executable (Docker says noexec)"
            )
            self.assertIn(
                "${TOKENCRATE_HOME_OWNER:?", options, f"{name}: the tmpfs {target} must be owned by the host user"
            )
            # The size docs/configuration.md states for the home.
            self.assertIn("size=256m", options.split(","), f"{name}: the tmpfs {target} must be 256 MiB")
        for target in home_mounts:
            for parent in Path(target).parents:
                if parent.is_relative_to(home):
                    self.assertIn(str(parent), home_tmpfs, f"{name} mounts {target} below {parent} without a tmpfs")
        build = service.get("build") or {}
        rendered = "build/agents/pi/${TOKENCRATE_FEATURES_TAG:-unrendered}/Dockerfile"
        expected = (rendered, "agent") if agent == "pi" else ("services/agents/Dockerfile", agent)
        built = (build.get("dockerfile"), build.get("target"))
        self.assertEqual(built, expected, f"{name} must build {expected[1]} from {expected[0]}")
        self.assertIn(f" AS {agent}\n", dockerfile, f"services/agents/Dockerfile must define the stage {agent}")
        environment = service.get("environment") or {}
        self.assertEqual(environment.get("TOKENCRATE_AGENT"), agent, f"{name} must set TOKENCRATE_AGENT={agent}")
        # Without it oh-my-pi runs its bash tool as a login shell, which
        # executes a ~/.profile written into the home during the session.
        self.assertEqual(str(environment.get("PI_BASH_NO_LOGIN")), "1", f"{name} must set PI_BASH_NO_LOGIN=1")

    def test_the_dashboard_services_are_hardened_pinned_and_read_only(self) -> None:
        # The dashboard services are hardened like the rest, pull pinned
        # images, and publish Grafana alone, on the dashboard port setting.
        compose = load_yaml("compose.yaml")
        for name in DASHBOARD_SERVICES:
            service = self.service(compose, name)
            self.assert_hardened(name, service)
            compose_profile = "dashboard-gpu" if name == "gpu-exporter" else "dashboard"
            self.assertEqual(
                service.get("profiles"), [compose_profile], f"{name} must be in the {compose_profile} Compose profile"
            )
            self.assertRegex(str(service.get("image")), r"@sha256:\$\{[A-Z_]+_DIGEST:\?", f"{name} must pin a digest")
            ports = [str(port) for port in service.get("ports") or []]
            if name == "grafana":
                self.assertEqual(len(ports), 1, "grafana publishes one port")
                self.assertTrue(
                    ports[0].startswith("127.0.0.1:${LLM_DASHBOARD_PORT"), f"grafana's port is the setting: {ports}"
                )
            else:
                self.assertEqual(ports, [], f"{name} publishes nothing")
        grafana = self.service(compose, "grafana")
        self.assertEqual(grafana["environment"].get("GF_AUTH_ANONYMOUS_ORG_ROLE"), "Viewer")
        for switch in (
            "GF_ANALYTICS_REPORTING_ENABLED",
            "GF_ANALYTICS_CHECK_FOR_UPDATES",
            "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES",
            "GF_ANALYTICS_FEEDBACK_LINKS_ENABLED",
            "GF_NEWS_NEWS_FEED_ENABLED",
            "GF_SNAPSHOTS_EXTERNAL_ENABLED",
        ):
            self.assertEqual(grafana["environment"].get(switch), "false", f"grafana must switch {switch} off")
        for switch in (
            "GF_PLUGINS_PUBLIC_KEY_RETRIEVAL_DISABLED",
            "GF_PLUGINS_PREINSTALL_DISABLED",
            "GF_SECURITY_DISABLE_GRAVATAR",
            "GF_SERVER_ENFORCE_DOMAIN",
        ):
            self.assertEqual(grafana["environment"].get(switch), "true", f"grafana must set {switch}")
        # The Host check redirects every other name to the address the
        # wrapper prints, on the published port.
        self.assertEqual(grafana["environment"].get("GF_SERVER_DOMAIN"), "127.0.0.1")
        self.assertRegex(
            str(grafana["environment"].get("GF_SERVER_ROOT_URL")),
            r"^http://127\.0\.0\.1:\$\{LLM_DASHBOARD_PORT[:?].*\}/$",
        )
        self.assert_mount(
            "grafana", grafana, "/etc/tokencrate/provisioning", "./config/dashboard/grafana", read_only=True
        )
        # The provisioned dashboard: valid JSON, read-only, every panel on
        # the provisioned datasource, and no soft axis maximum (Grafana
        # ignores it on a stat panel).
        dashboard = json.loads(
            (PROJECT_ROOT / "config/dashboard/grafana/dashboards/model-server.json").read_text(encoding="utf-8")
        )
        self.assertEqual((dashboard["uid"], dashboard["editable"]), ("tokencrate-model-server", False))
        for panel in dashboard["panels"]:
            self.assertEqual(panel["datasource"]["uid"], "tokencrate-victoriametrics", panel["title"])
            self.assertNotIn("axisSoftMax", json.dumps(panel), panel["title"])
        self.assert_mount(
            "victoriametrics",
            self.service(compose, "victoriametrics"),
            "/etc/tokencrate/scrape.yaml",
            "./config/dashboard/scrape.yaml",
            read_only=True,
        )

    def test_the_memory_server_is_hardened_pinned_offline_and_extracts_with_the_default_profile(self) -> None:
        compose = load_yaml("compose.yaml")
        service = self.service(compose, MEMORY_SERVICE)
        self.assert_hardened(MEMORY_SERVICE, service)
        self.assertEqual(service.get("profiles"), ["memory"])
        self.assertRegex(
            str(service.get("image")),
            r"^ghcr\.io/vectorize-io/hindsight-api:\$\{HINDSIGHT_TAG:\?[^}]*\}@sha256:\$\{HINDSIGHT_DIGEST:\?",
        )
        self.assertEqual(
            service.get("networks"),
            ["agents", "memory"],
            "the memory server sits on internal networks alone: its API registers webhooks to public addresses",
        )
        self.assertNotIn("ports", service)
        # The image's start script gives PostgreSQL up to 60 seconds to stop.
        self.assertEqual(service.get("stop_grace_period"), "75s")
        environment = service.get("environment") or {}
        for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
            self.assertEqual(environment.get(key), "1", f"the memory server must set {key}=1 (its models are baked in)")
        self.assertEqual(environment.get("HINDSIGHT_API_LLM_BASE_URL"), "http://llama:8080/v1")
        self.assertEqual(
            environment.get("HINDSIGHT_API_LLM_MODEL"), "${LLM_DEFAULT_PROFILE?exported by bin/tokencrate from .env}"
        )
        self.assertEqual(environment.get("HINDSIGHT_API_LLM_MAX_CONCURRENT"), "1")
        self.assert_mount(
            MEMORY_SERVICE,
            service,
            "/home/hindsight/.pg0",
            "${LLM_AGENTS_DIR:?exported by bin/tokencrate from .env}/hindsight",
            read_only=False,
        )

    def test_the_judge_server_is_the_llama_server_on_the_judge_weights(self) -> None:
        compose = load_yaml("compose.yaml")
        llama, judge = self.service(compose, "llama"), self.service(compose, JUDGE_SERVICE)
        self.assert_hardened(JUDGE_SERVICE, judge)
        self.assertEqual(judge.get("profiles"), ["judge"])
        for key in ("image", "build", "environment", "tmpfs", "restart", "stop_grace_period", "pids_limit"):
            self.assertEqual(judge.get(key), llama.get(key), f"the judge server must share llama's {key}")
        self.assertEqual(
            judge.get("volumes"),
            [find_mount(llama, "/models")],
            "the judge mounts the library alone",
        )
        self.assertEqual(
            judge.get("networks"),
            ["model", "agents", "ui"],
            "the judge server sits with its forwarder, the offline sessions, and the browser UIs",
        )
        self.assertNotIn("ports", judge)
        self.assertNotIn("devices", judge, "compose.yaml is the CPU configuration; a GPU comes from an overlay")
        # The router's entrypoint is replaced by one server on the judge's
        # weights, at the path the renderer would give its weights.
        self.assertEqual(judge.get("entrypoint"), ["/app/llama-server"])
        command = judge.get("command") or []
        main_file = profiles.load(PROJECT_ROOT / "config", 0).weights_catalog[runtime.JUDGE_WEIGHTS].main
        self.assertEqual(command[command.index("--model") + 1], profiles.model_path(main_file.destination))
        self.assertEqual(command[command.index("--port") + 1], "8080", "the judge feature asks judge:8080")
        # The judge feature asks only a server whose /v1/models names this alias.
        alias = command[command.index("--alias") + 1]
        self.assertIn(f'const MODEL = "{alias}";', read_text("config/features/judge/judge/client.js"))
        # The judge feature takes the service from the environment, which names
        # it for the offline services and the browser UIs; a start with a
        # route out gets an address from the wrapper (session.judge_url).
        self.assertIn("process.env.TOKENCRATE_JUDGE_URL", read_text("config/features/judge/judge/index.js"))
        # And how long an answer may take on the judge's device, which every
        # Compose call sets (engine.model_files).
        self.assertIn("process.env.TOKENCRATE_JUDGE_TIMEOUT_MS", read_text("config/features/judge/judge/index.js"))
        for name in (*AGENT_SERVICES, "agent-ui"):
            self.assertEqual(
                self.service(compose, name).get("environment", {}).get("TOKENCRATE_JUDGE_URL"),
                "http://judge:8080",
                name,
            )
            self.assertEqual(
                self.service(compose, name)["environment"].get("TOKENCRATE_JUDGE_TIMEOUT_MS"),
                "${TOKENCRATE_JUDGE_TIMEOUT_MS:?set by bin/tokencrate}",
                name,
            )

    def test_only_the_egress_overlay_moves_a_session_to_the_default_network(self) -> None:
        # The overlay replaces the network list (`!override`, which the
        # loader honours): an egress session is on the default network only,
        # so it shares none with offline sessions and cannot relay for them.
        egress = load_yaml("compose/agent-egress.yaml").get("services", {})
        for name in AGENT_SERVICES:
            self.assertEqual(
                egress.get(name, {}).get("networks"),
                ["default"],
                f"compose/agent-egress.yaml must put {name} on the default network only",
            )
        # A browser UI keeps the ui network for its forwarder and joins the
        # default network first, so on rootless Podman the ui bridge is
        # created after forwarding is on and stays off; the overlay marks
        # it for status and the check.
        ui = egress.get("agent-ui", {})
        self.assertEqual(
            ui.get("networks"), ["default", "ui"], "compose/agent-egress.yaml must add default to the UI, first"
        )
        self.assertEqual(ui.get("labels"), {uis.EGRESS_LABEL: "1"}, "the overlay must label an egress UI")
        self.assertNotIn("ui-forward", egress, "the forwarder never gets a route out")
        # With a route out the bare name `judge` could resolve outside, so no
        # container the overlay touches is given the name; the wrapper's
        # `run` passes an address when the judge runs. TOKENCRATE_EGRESS
        # tells the entrypoint and the check that the route exists.
        for name in (*AGENT_SERVICES, "agent-ui"):
            self.assertEqual(
                egress.get(name, {}).get("environment"),
                {"TOKENCRATE_JUDGE_URL": "", "TOKENCRATE_EGRESS": "1"},
                f"compose/agent-egress.yaml must empty the judge URL and mark the route out for {name}",
            )
        self.assertNotIn("TOKENCRATE_EGRESS", load_yaml("compose.yaml")["x-agent-environment"])

    def test_the_llama_overlay_gives_every_online_session_the_model_by_address(self) -> None:
        # Off the internal networks `llama` could resolve outside; a hosts
        # entry keeps the name away from the resolver of the default network.
        overlay = load_yaml("compose/agent-llama.yaml")
        self.assertEqual(set(overlay), {"services"})
        entry = {"extra_hosts": ["llama:${TOKENCRATE_LLAMA_ADDRESS:?set by bin/tokencrate}"]}
        self.assertEqual(overlay["services"], {name: entry for name in (*AGENT_SERVICES, "agent-ui")})

    def test_the_memory_overlay_gives_one_online_session_the_server_by_address(self) -> None:
        # The server joins no network with a route out; the session joins the
        # server's internal network besides the one the egress or session
        # overlay before it set (a list appends), and a hosts entry keeps the
        # name away from the resolver of the default network.
        overlay = load_yaml("compose/agent-memory.yaml")
        self.assertEqual(set(overlay), {"services"})
        self.assertEqual(
            overlay["services"],
            {
                "agent-pi": {
                    "networks": ["memory"],
                    "extra_hosts": ["hindsight:${TOKENCRATE_MEMORY_ADDRESS:?set by bin/tokencrate}"],
                }
            },
            "only a pi session joins the memory network",
        )
        placement = load_yaml("compose.yaml")["services"]
        members = {name for name, service in placement.items() if "memory" in (service.get("networks") or [])}
        self.assertEqual(members, {MEMORY_SERVICE}, "the memory network holds no service that has a route out")

    def test_a_device_reaches_an_agent_container_only_as_the_render_node_the_wrapper_found(self) -> None:
        # The wrapper adds the overlay only for a selection that asks for a
        # render node, with the node whose vendor it checked in sysfs; no
        # other Compose file passes a device to an agent or UI container.
        node = load_yaml("compose/agent-render-node.yaml")["services"]
        group = load_yaml("compose/agent-render-group.yaml")["services"]
        for name in ("agent-pi", "agent-ui"):
            self.assertEqual(node[name], {"devices": ["${TOKENCRATE_RENDER_NODE:?set by bin/tokencrate}"]}, name)
            self.assertEqual(group[name], {"group_add": ["${TOKENCRATE_RENDER_GROUP:?set by bin/tokencrate}"]}, name)
        for relative in COMPOSE_FILES:
            if relative in ("compose/agent-render-node.yaml", "compose/agent-render-group.yaml"):
                continue
            services = load_yaml(relative).get("services", {})
            for name in (*AGENT_SERVICES, "agent-ui"):
                for key in ("devices", "group_add", "device_cgroup_rules", "privileged"):
                    self.assertNotIn(key, services.get(name) or {}, f"{relative} gives {name} {key}")

    def test_no_compose_file_carries_the_cloud_keys(self) -> None:
        # The keys reach a container only as the file the `run -v` of
        # `agent --cloud` binds read-only and the entrypoint exports; no
        # Compose file names the file, its setting, or its mount target, so
        # no other service can receive it.
        self.assertIn(session.KEYS_MOUNT_TARGET, read_text("services/agents/entrypoint.sh"))
        for relative in COMPOSE_FILES:
            text = read_text(relative)
            for needle in (session.KEYS_MOUNT_TARGET, "LLM_CLOUD_KEYS_FILE", "TOKENCRATE_CLOUD"):
                self.assertNotIn(needle, text, f"{relative} names {needle}; the keys travel only as the run's mount")
        self.assertIn("LLM_CLOUD_KEYS_FILE", env.documented_keys(PROJECT_ROOT / ".env.example"))

    def test_the_ui_services_publish_the_selected_ui_on_loopback_through_the_forwarder(self) -> None:
        compose = load_yaml("compose.yaml")
        ui = self.service(compose, "agent-ui")
        self.assertEqual(
            ui.get("environment", {}).get("TOKENCRATE_UI_PORT"),
            "${TOKENCRATE_UI_PORT:-}",
            "the agent-ui service must pass the selected UI manifest port to its launcher",
        )
        self.assertEqual(ui.get("profiles"), ["ui"], "the agent-ui service must be in the ui Compose profile")
        for name in UI_SERVICES:
            self.assertEqual(
                self.service(compose, name).get("labels"),
                {uis.UI_LABEL: "${TOKENCRATE_UI:-}"},
                f"{name} must carry the UI label the wrapper finds its containers by",
            )
        self.assertTrue(
            str(ui.get("command", [""])[0]).startswith("${TOKENCRATE_UI_COMMAND"),
            "the agent-ui service must run the wrapper's TOKENCRATE_UI_COMMAND",
        )
        forward = self.service(compose, "ui-forward")
        self.assert_hardened("ui-forward", forward)
        self.assertEqual(forward.get("profiles"), ["ui"], "the ui-forward service must be in the ui Compose profile")
        ports = [str(port) for port in forward.get("ports") or []]
        self.assertTrue(
            ports and ports[0].startswith("127.0.0.1:${TOKENCRATE_UI_HOST_PORT"),
            f"the ui-forward port must publish TOKENCRATE_UI_HOST_PORT on 127.0.0.1: {ports}",
        )
        self.assert_mount(
            "ui-forward",
            forward,
            "/etc/tokencrate/ui-forward.js",
            "${TOKENCRATE_ROOT:?set by bin/tokencrate}/services/agents/ui-forward.js",
            read_only=True,
        )
        self.assertNotIn("depends_on", forward, "the template must not start a generic UI dependency")
        command = forward.get("command") or []
        self.assertEqual(command[:1], ["node"], "the ui-forward service must run node")
        # The forwarder's target is the UI container, by the name the
        # wrapper gives it; a rename on one side would time out every UI start.
        self.assertEqual(
            command[2:3],
            [uis.container_names("${TOKENCRATE_UI:-}")[0]],
            "ui-forward must target the UI container by the name uis.container_names spells",
        )

    def test_every_service_runs_as_the_host_user(self) -> None:
        # Podman additionally keeps the id mapping.
        compose = load_yaml("compose.yaml")
        podman = load_yaml("compose/podman.yaml").get("services", {})
        for name, service in compose.get("services", {}).items():
            with self.subTest(service=name):
                user = str(service.get("user", ""))
                self.assertTrue(user.startswith("${HOST_UID"), f"compose.yaml must set the host user for {name}")
                self.assertTrue(
                    str(podman.get(name, {}).get("userns_mode", "")).startswith("keep-id:"),
                    f"compose/podman.yaml must use keep-id for {name}",
                )

    def test_the_token_never_reaches_compose(self) -> None:
        for relative in COMPOSE_FILES:
            self.assertNotIn("HF_TOKEN", read_text(relative), f"HF_TOKEN must stay in the wrapper, not in {relative}")

    def test_the_agent_settings_switch_telemetry_off(self) -> None:
        # The switches docs/privacy.md lists.
        pi_settings = json.loads(read_text("config/agents/pi/settings.json"))
        self.assertIs(
            pi_settings.get("enableAnalytics"),
            False,
            "config/agents/pi/settings.json must set enableAnalytics to false",
        )
        self.assertEqual(
            pi_settings.get("defaultProjectTrust"), "ask", "config/agents/pi/settings.json must set defaultProjectTrust"
        )
        # MCP is pi's built-in extension; the mcp feature brings it back.
        self.assertIn("-builtin:mcp", pi_settings.get("extensions") or [], "pi's MCP extension must be off by default")
        # pi's `idle` default sends cache-refresh requests to a cloud
        # provider for up to 30 minutes after a run.
        self.assertEqual(pi_settings.get("cacheWarming"), "off", "config/agents/pi/settings.json must set cacheWarming")
        omp = load_yaml("config/agents/omp/config.yml")
        self.assertIs(
            (omp.get("autolearn") or {}).get("enabled"), False, "config/agents/omp/config.yml must disable autolearn"
        )
        # omp asks the npm registry for its latest version unless this is off.
        self.assertIs(
            (omp.get("startup") or {}).get("checkUpdate"),
            False,
            "config/agents/omp/config.yml must set startup.checkUpdate",
        )

    def test_a_ui_declares_its_port_once(self) -> None:
        # The wrapper passes the manifest port to the launcher and to the
        # forwarder; a launcher that writes the number itself could drift
        # from the manifest, and the mismatch would show only as the `ui`
        # start timeout.
        manifests = sorted((PROJECT_ROOT / "config" / "uis").glob(f"*/{features.UI_MANIFEST}"))
        self.assertTrue(manifests, "config/uis ships no UI")
        for manifest in manifests:
            entry = features.read_manifest(manifest.parent, f"config/uis/{manifest.parent.name}", "ui")
            launcher = entry.directory / entry.ui.command
            self.assertTrue(launcher.is_file(), f"{entry.name} must ship its launcher {entry.ui.command}")
            self.assertNotIn(
                str(entry.ui.port),
                launcher.read_text(encoding="utf-8"),
                f"{launcher.relative_to(PROJECT_ROOT)} writes the port that {entry.name}'s manifest declares",
            )

    def test_only_the_per_start_variables_have_a_compose_fallback(self) -> None:
        # Every setting of .env.example, and the identity and root the
        # wrapper derives, is exported on every Compose call, so each is
        # required (`:?`, or `?` where an empty value is a documented
        # setting); a fallback would be a second copy of the default. Only
        # the variables one start sets keep one, since both parsers
        # interpolate every service on every call, selected profile or not.
        settings = set(env.parse_env_file(PROJECT_ROOT / ".env.example"))
        references: dict[str, set[str]] = {}
        for relative in COMPOSE_FILES:
            for key, operator in COMPOSE_VARIABLE_RE.findall(read_text(relative)):
                references.setdefault(key, set()).add(operator)
        with_fallback = {key for key, operators in references.items() if ":-" in operators}
        self.assertEqual(
            with_fallback,
            PER_START_VARIABLES | OPTIONAL_SETTINGS,
            "a Compose fallback exists for exactly the per-start variables and the optional settings",
        )
        self.assertTrue(PER_START_VARIABLES.isdisjoint(settings), "a per-start variable is not a setting")
        for key in (*settings, "HOST_UID", "HOST_GID", "TOKENCRATE_ROOT", "TOKENCRATE_HOME_OWNER", *PIN_KEYS):
            self.assertLessEqual(
                references.get(key, set()), {":?", "?"}, f"{key} is exported on every call, so Compose must require it"
            )

    def test_every_npm_feature_and_ui_gets_security_updates(self) -> None:
        # A manifest directory whose package.json is not listed gets no
        # advisory, and nothing else in the tree would say so.
        listed = {
            str(directory).strip("/")
            for entry in yaml.safe_load(read_text(".github/dependabot.yml"))["updates"]
            if entry.get("package-ecosystem") == "npm"
            for directory in entry.get("directories") or ([entry["directory"]] if entry.get("directory") else [])
        }
        present = {
            f"config/{folder}/{path.parent.name}"
            for folder in ("features", "uis")
            for path in (PROJECT_ROOT / "config" / folder).glob("*/package.json")
        }
        self.assertEqual(listed, present, ".github/dependabot.yml must list every feature and UI with a package.json")

    def test_every_shipped_item_is_named_on_its_owner_page(self) -> None:
        # CONTRIBUTING.md asks a maintainer to add the row; this names the
        # page a forgotten one belongs on.
        config = PROJECT_ROOT / "config"
        feature_names = sorted(path.name for path in (config / "features").iterdir() if path.is_dir())
        ui_names = sorted(path.name for path in (config / "uis").iterdir() if path.is_dir())
        owners = (
            ("feature", feature_names, "features"),
            ("UI", ui_names, "features"),
            ("stack", sorted(path.stem for path in (config / "stacks").glob("*.toml")), "features"),
            ("weights", sorted(path.stem for path in (config / "weights").glob("*.toml")), "models"),
            ("profile", sorted(path.stem for path in (config / "profiles").glob("*.toml")), "models"),
            ("setting", sorted(env.parse_env_file(PROJECT_ROOT / ".env.example")), "configuration"),
        )
        for kind, names, page in owners:
            text = read_text(f"docs/{page}.md")
            for name in names:
                self.assertIn(f"`{name}`", text, f"{kind} {name} is not named in docs/{page}.md")

    def test_every_shipped_stack_keeps_the_default_features(self) -> None:
        # A stack replaces LLM_FEATURES, so one without the defaults drops them.
        default = set(env.parse_env_file(PROJECT_ROOT / ".env.example")["LLM_FEATURES"].split(","))
        for name, entry in stacks.stacks(PROJECT_ROOT).items():
            self.assertLessEqual(default, set(entry.features), f"stack {name} drops a default feature")

    def test_the_cloud_keys_template_holds_no_value(self) -> None:
        # Every line is a comment: a copy exports nothing until edited, and
        # the names are pi's, spelled the way the entrypoint accepts them.
        for line in read_text("cloud-keys.env.example").splitlines():
            self.assertTrue(not line.strip() or line.startswith("#"), f"cloud-keys.env.example line: {line}")
        names = re.findall(r"^# ([A-Z][A-Z0-9_]*)=", read_text("cloud-keys.env.example"), re.MULTILINE)
        self.assertIn("ANTHROPIC_API_KEY", names)

    def test_no_test_builds_its_path_from_a_system_directory(self) -> None:
        # A CI runner installs node, rg, and the tested Python outside
        # /usr/bin and /bin, so a PATH built from them runs another program
        # there, or none; a test names what it runs with support.tool_path.
        system_directory = re.compile(r"(?<![\w.-])/(?:usr/)?bin(?![\w/.-])")
        this_file = Path(__file__).resolve()
        for path in sorted((PROJECT_ROOT / "tests").rglob("*.py")):
            if path.resolve() == this_file:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "PATH" in line and system_directory.search(line):
                    self.fail(
                        f"{path.relative_to(PROJECT_ROOT)}:{number} builds PATH from a system directory; "
                        "name the tools with tests.support.tool_path"
                    )

    def test_the_documentation_links_resolve_and_index_every_page_and_usage_line(self) -> None:
        pages = {path: path.read_text(encoding="utf-8") for path in markdown_pages()}
        for path, text in pages.items():
            for match in MARKDOWN_LINK_RE.finditer(text):
                raw_target = match.group("target").strip().strip("<>")
                target, _, fragment = raw_target.partition("#")
                if "://" in target or target.startswith("mailto:"):
                    continue
                resolved = (path.parent / target).resolve() if target else path
                self.assertTrue(
                    resolved.exists(), f"broken Markdown link in {path.relative_to(PROJECT_ROOT)}: {raw_target}"
                )
                if fragment and resolved.suffix == ".md":
                    anchors = heading_anchors(pages.get(resolved, resolved.read_text(encoding="utf-8")))
                    self.assertIn(
                        fragment, anchors, f"broken heading anchor in {path.relative_to(PROJECT_ROOT)}: {raw_target}"
                    )
        readme = pages[PROJECT_ROOT / "README.md"]
        self.assertIn("## Choose what to do next", readme, "README lost the table that indexes every page")
        index = readme.split("## Choose what to do next", 1)[1].split("\n## ", 1)[0]
        docs = PROJECT_ROOT / "docs"
        for page in [*sorted(docs.glob("*.md")), PROJECT_ROOT / "CONTRIBUTING.md", PROJECT_ROOT / "SECURITY.md"]:
            relative = page.relative_to(PROJECT_ROOT)
            self.assertTrue(
                f"({relative})" in index or f"({relative}#" in index,
                f'README\'s "Choose what to do next" table must link {relative}',
            )
        cli_page = pages[docs / "cli.md"]
        for line in USAGE.splitlines():
            if line.startswith("  bin/tokencrate "):
                self.assertIn(line.strip(), cli_page, f"docs/cli.md must show the usage line verbatim: {line.strip()}")

    @unittest.skipUnless(shutil.which("node"), "node is required to run the image checks")
    def test_image_checks_that_drive_a_features_own_code_pass_against_the_tree(self) -> None:
        # An image check that imports a feature's extension, and nothing from
        # node_modules, runs here too, with the feature's directory in place of
        # its path in the image: a change to the extension that breaks the
        # check fails before an image is built.
        features_dir = PROJECT_ROOT / "config" / "features"
        environment = {**os.environ, "TOKENCRATE_JUDGE_URL": "http://judge:8080", "TOKENCRATE_JUDGE_TIMEOUT_MS": "5000"}
        ran = []
        for manifest in sorted(features_dir.glob("*/feature.toml")):
            for command in tomllib.loads(manifest.read_text(encoding="utf-8")).get("check", []):
                if 'import("/opt/tokencrate/features/' not in command or "node_modules" in command:
                    continue
                ran.append(manifest.parent.name)
                local = command.replace("/opt/tokencrate/features/", f"{features_dir}/")
                with self.subTest(feature=manifest.parent.name, check=command[:80]):
                    run = subprocess.run(
                        ["bash", "-c", local], capture_output=True, text=True, env=environment, timeout=60, check=False
                    )
                    self.assertEqual(run.returncode, 0, run.stderr[-1500:])
        self.assertGreaterEqual(ran.count("guard"), 2)
        self.assertGreaterEqual(ran.count("judge"), 3)


if __name__ == "__main__":
    unittest.main()
