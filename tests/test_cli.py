"""The promises a user can observe from bin/tokencrate without a container
engine, routed through the fake engine in tests/fixtures/engine-bin."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tomllib
import unittest
import urllib.parse
from pathlib import Path

from tests.fake_engine import FakeEngine, binds, environment, values
from tests.support import SOURCE_ROOT, Scratch, free_port, shipped
from tokencrate import TokenCrateError, agenthome, cli, env, profiles

# The build-gate messages name the pinned build, which moves with every
# llama.cpp upgrade; read it from the file the scratch checkout copies.
PINNED_BUILD = f"b{env.pinned_llama_build(env.load_pins(SOURCE_ROOT / 'pins.env'))}"
VALIDATED = f"Validated {len(shipped('profiles'))} profile(s) against {len(shipped('weights'))} weights manifest(s)."


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.fake = FakeEngine(self.scratch)

    def proxies(self) -> list[str]:
        """The names of the session proxies the test's commands started."""
        names = [name for call in self.fake.calls("run", "--detach") for name in values(call, "--name")]
        return [name for name in names if name.startswith("tokencrate-proxy-")]

    def mounts_keys(self, role: str) -> bool:
        return "/etc/tokencrate/cloud-keys" in binds(self.fake.role(role)["Arguments"])

    def skills(self) -> str:
        return environment(self.terminal_run())["TOKENCRATE_SKILLS"]

    def assert_model_list(self, profile: str, name: str) -> dict[str, str]:
        """The last session's profile and model list, and its environment."""
        started = self.terminal_run()
        source, writable = binds(started)["/etc/tokencrate/agent-generated/models.json"]
        self.assertEqual((Path(source).name, writable), (name, False))
        variables = environment(started)
        self.assertEqual(variables["TOKENCRATE_PROFILE"], profile)
        return variables

    def terminal_run(self) -> list[str]:
        """The engine call that started the last container in the foreground."""
        return [call for call in self.fake.calls("run") if "--detach" not in call][-1]

    def expect_failure(self, expected: str, *arguments: str, **overrides: str) -> None:
        result = self.scratch.run(*arguments, **overrides)
        self.assertNotEqual(result.returncode, 0, f"unexpectedly succeeded: {arguments}\n{result.stdout}")
        self.assertIn(expected, result.stdout + result.stderr, f"{arguments}\n{result.stdout}{result.stderr}")

    def succeed(self, *arguments: str, **overrides: str) -> str:
        result = self.scratch.run(*arguments, **overrides)
        self.assertEqual(result.returncode, 0, f"{arguments} failed:\n{result.stdout}{result.stderr}")
        return result.stdout + result.stderr

    def test_help_pins_and_listings_work_without_the_engine(self) -> None:
        self.expect_failure(
            "--features applies to smoke --agent", "smoke", "--features", "missing", PATH=self.scratch.tools
        )
        self.assertIn("Usage:", self.succeed("--help"))
        self.assertIn("Usage:", self.succeed())
        # `pins` prints pins.env without its comments and blank lines, nothing else.
        pinned = [
            line for line in (SOURCE_ROOT / "pins.env").read_text().splitlines() if line and not line.startswith("#")
        ]
        self.assertEqual(self.succeed("pins", PATH=self.scratch.tools).splitlines(), pinned)
        weights_catalog = self.succeed("weights", "list", PATH=self.scratch.tools)
        self.assertIn("qwen3.8-27b-ud-q4-k-xl", weights_catalog)
        self.assertIn("gpt-oss-20b-mxfp4", weights_catalog)
        # One line per shipped profile: name, weights, requirements, and
        # for a gated one its wait; the values are the profile files' own.
        profile_list = self.succeed("profiles", "list", PATH=self.scratch.tools)
        for profile in profiles.load(self.scratch.root / "config", PINNED_BUILD).profiles:
            self.assertIn(f"{profile.name} [{profile.weights}] needs ", profile_list)
        self.assertIn(
            f"waits for an unreleased llama.cpp build (pinned: {PINNED_BUILD}) - GLM-5.3-Flash Q2 uncensored",
            profile_list,
        )
        sources = self.succeed("skills", "list", PATH=self.scratch.tools)
        self.assertIn("pocock - ", sources)
        self.assertIn("  wayfinder [not fetched; requires grilling, domain-modeling", sources)
        self.assertIn("skill-crate - ", sources)
        self.assertIn("local - private skills below", sources)
        skill_sets = self.succeed("skill-sets", "list", PATH=self.scratch.tools)
        self.assertIn(
            "core - The default selection: orchestrating long projects with subagents: skill-crate/orchestrating",
            skill_sets,
        )
        uis = self.succeed("ui", "list", PATH=self.scratch.tools)
        self.assertIn("pi-web [4224] - ", uis)
        stack_list = self.succeed("stacks", "list", PATH=self.scratch.tools)
        self.assertIn(": features coding, refs, metrics, guard, roles, web, browser; skill sets game-dev\n", stack_list)
        self.assertIn("Private stacks go below local/stacks.", stack_list)

    def test_help_after_a_command_prints_its_usage(self) -> None:
        for arguments in (("agent", "--help"), ("skills", "fetch", "-h"), ("ui", "pi-web", "-h"), ("weights", "-h")):
            with self.subTest(arguments=arguments):
                shown = self.succeed(*arguments, PATH=self.scratch.tools)
                self.assertIn(f"bin/tokencrate {arguments[0]}", shown)
        self.assertIn("bin/tokencrate skills fetch <source>", self.succeed("skills", "list", "--help"))
        # After `--`, --help belongs to the agent.
        self.assertEqual(cli.parse(cli.BY_NAME["agent"], ["pi", "--", "--help"])[0]["--"], ["--help"])

    def test_a_closed_pipe_ends_a_listing_without_a_traceback(self) -> None:
        # A listing fits the pipe buffer, so a reader that is gone (`| head`)
        # is first seen by the final flush; left to interpreter shutdown it
        # is an "Exception ignored" line and exit status 120.
        for command in (["pins"], ["help"]):
            with self.subTest(command=command):
                read_end, write_end = os.pipe()
                os.close(read_end)
                result = subprocess.run(
                    [sys.executable, "-m", "tokencrate", *command],
                    cwd=self.scratch.root,
                    env=self.scratch.environment(PATH=self.scratch.tools),
                    stdout=write_end,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
                os.close(write_end)
                self.assertEqual((result.returncode, result.stderr), (1, ""))

    def test_shim_runs_the_package_from_a_project_directory(self) -> None:
        result = self.scratch.run_shim("pins")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PI_VERSION=", result.stdout)

    def test_shim_ignores_a_tokencrate_package_inside_the_project(self) -> None:
        # A regular package (with __init__.py) in the caller's directory would
        # shadow the real one on a default module path; -P keeps it off.
        decoy = self.scratch.project / "tokencrate"
        decoy.mkdir()
        (decoy / "__init__.py").write_text("")
        (decoy / "__main__.py").write_text('import sys\nprint("HIJACKED")\nsys.exit(99)\n')
        result = self.scratch.run_shim("pins")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PI_VERSION=", result.stdout)
        self.assertNotIn("HIJACKED", result.stdout + result.stderr)

    def test_doctor_reads_the_profile_requirements_from_the_profile_file(self) -> None:
        output = self.succeed(
            "doctor", "--profile", "qwen3.8-27b-q4-mtp-2x128k", CONTAINER_ENGINE="podman", LLM_DEVICE="cpu"
        )
        self.assertIn("checking host requirements of profile qwen3.8-27b-q4-mtp-2x128k", output)
        self.assertIn("[ok] devices: model server on cpu; the NVIDIA checks are skipped", output)
        self.assertIn("podman version 6.1.0-fake", output)
        self.assertIn("Doctor completed with 0 failure(s)", output)

    def gate_the_gpt_oss_weights(self) -> str:
        """Make the shipped gpt-oss weights require an unreleased build in the scratch checkout."""
        manifest = self.scratch.root / "config" / "weights" / "gpt-oss-20b-mxfp4.toml"
        manifest.write_text(manifest.read_text() + '\n[requires]\nllama_build = "unreleased"\n')
        return f"waits for an unreleased llama.cpp build (pinned: {PINNED_BUILD})"

    def test_a_profile_behind_the_build_gate_is_marked_everywhere_and_never_the_default(self) -> None:
        wait = self.gate_the_gpt_oss_weights()
        listing = self.succeed("profiles", "list", PATH=self.scratch.tools)
        self.assertRegex(
            listing, rf"gpt-oss-20b-2x128k \[gpt-oss-20b-mxfp4\] needs [0-9]+ GiB GPU memory; {re.escape(wait)} - "
        )
        self.assertRegex(
            listing, r"qwen3.8-27b-q4-mtp-2x128k \[qwen3.8-27b-ud-q4-k-xl\] needs [0-9]+ GiB GPU memory - "
        )
        validated = self.succeed("profiles", "check", PATH=self.scratch.tools)
        self.assertIn(f"gpt-oss-20b-2x128k: {wait}\n", validated)
        self.assertIn(VALIDATED, validated)
        checked = self.succeed("doctor", "--profile", "gpt-oss-20b-2x128k", CONTAINER_ENGINE="podman", LLM_DEVICE="cpu")
        self.assertIn(f"[warn] profile gpt-oss-20b-2x128k {wait}; up leaves it out", checked)
        self.assertIn("Doctor completed with 0 failure(s) and 1 warning(s).", checked)
        # up refuses the gated default before the stack starts, and before
        # the download a weights argument asks for.
        for arguments in (("up",), ("up", "--weights", "gpt-oss-20b-mxfp4")):
            refused = self.scratch.run(*arguments, LLM_DEFAULT_PROFILE="gpt-oss-20b-2x128k", LLM_DEVICE="cpu")
            self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
            self.assertIn(f"profile gpt-oss-20b-2x128k {wait}; bash bin/tokencrate profiles list", refused.stderr)
            self.assertNotIn("Downloading", refused.stdout + refused.stderr)
            self.assertNotIn("huggingface.co", refused.stdout + refused.stderr)
        # A session or a probe on the waiting profile names the wait, not a fetch.
        named = f"profile gpt-oss-20b-2x128k {wait}; bash bin/tokencrate profiles list shows the others"
        running = {"FAKE_ENGINE_LLAMA_RUNNING": "true"}
        self.expect_failure(named, "smoke", "--profile", "gpt-oss-20b-2x128k", **running)
        self.expect_failure(named, "bench", "--profiles", "gpt-oss-20b-2x128k", **running)
        self.expect_failure(named, "smoke", "--agent", "pi", "--profile", "gpt-oss-20b-2x128k", **running)

    def test_profiles_check_validates_without_an_engine_and_writes_nothing(self) -> None:
        output = self.succeed("profiles", "check", PATH=self.scratch.tools)
        self.assertIn(VALIDATED, output)
        self.assertFalse((self.scratch.root / "build").exists())
        self.expect_failure("unknown option for profiles check: --check", "profiles", "check", "--check")

    def test_up_with_llm_dashboard_gives_the_model_the_collector_and_its_directory(self) -> None:
        # A loopback listener answers GET /models the way a router with
        # nothing rendered would; with no default profile that is "healthy".
        # LLM_DASHBOARD starts no service of its own: the llama container
        # gets the collector's directory, which up creates. Off, neither. The
        # publisher that is already there accounts for the listener's port.
        import http.server
        import threading

        handler = type("Models", (http.server.BaseHTTPRequestHandler,), {})
        handler.log_message = lambda *_args: None
        handler.do_GET = lambda self: (
            self.send_response(200),
            self.send_header("Content-Length", "11"),
            self.end_headers(),
            self.wfile.write(b'{"data":[]}'),
        )
        server = http.server.HTTPServer(("127.0.0.1", int(self.scratch.port)), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        metrics = self.scratch.root / "data" / "metrics"
        started = self.succeed(
            "up", "--timeout", "5", FAKE_ENGINE_LLAMA_RUNNING="true", LLM_DEVICE="cpu", LLM_DASHBOARD="false"
        )
        self.assertNotIn("LLM_DASHBOARD=true", self.fake.role("llama")["Config"]["Env"])
        self.assertFalse(metrics.exists())
        # What a killed session left goes first: its proxy has a route out.
        labels = {f"io.tokencrate.{key}": value for key, value in (("project", "tokencrate"), ("session", "agent-x"))}
        self.fake.add_container("tokencrate-proxy-agent-x", labels)
        started = self.succeed(
            "up", "--timeout", "5", FAKE_ENGINE_LLAMA_RUNNING="true", LLM_DEVICE="cpu", LLM_DASHBOARD="true"
        )
        self.assertIn("TokenCrate is healthy", started)
        self.assertNotIn("tokencrate-proxy-agent-x", self.fake.containers())
        self.assertNotIn("dashboard", started.lower())
        llama = self.fake.role("llama")
        self.assertIn("LLM_DASHBOARD=true", llama["Config"]["Env"])
        self.assertIn((str(metrics), True), binds(llama["Arguments"]).values())
        self.assertTrue(metrics.is_dir() and not metrics.is_symlink())
        self.assertEqual(metrics.stat().st_mode & 0o777, 0o700)
        self.assertFalse((self.scratch.root / "data" / "dashboard").exists())

    def test_up_replaces_a_running_stack_of_a_version_that_used_compose(self) -> None:
        # What Compose started from that version's compose.yaml with every
        # service on; its llama publishes the port itself.
        project = {"com.docker.compose.project": "tokencrate"}
        ports = {"llama": self.scratch.port, "grafana": "4211"}
        services = ("llama", "judge", "llama-exporter", "victoriametrics", "grafana", "gpu-exporter", "hindsight")
        for service in services:
            labels = {**project, "com.docker.compose.service": service}
            self.fake.add_container(f"tokencrate-{service}-1", labels, port=ports.get(service, ""))
        self.fake.add_network("tokencrate_default", project)
        settings = {"LLM_DEVICE": "cpu", "CONTAINER_ENGINE": "docker"}
        with socket.create_server(("127.0.0.1", int(self.scratch.port))):
            older = "containers of an older TokenCrate version are present; run: bash bin/tokencrate up"
            self.assertIn(older, self.succeed("status", **settings))
            self.assertIn("0 failure(s)", self.succeed("doctor", **settings))
            # The listener stands in for Compose's llama to the end, so the
            # port is still taken once the older stack is gone.
            self.expect_failure(f"cannot use host port {self.scratch.port}", "up", **settings)
        self.assertEqual((self.fake.containers(), self.fake.networks()), ({}, {}))
        labels = {**project, "com.docker.compose.service": "llama"}
        self.fake.add_container("tokencrate-llama-1", labels, port="4211")
        with socket.create_server(("127.0.0.1", int(self.scratch.port))):
            self.expect_failure(f"[fail] host port {self.scratch.port} is already in use", "doctor", **settings)

    def test_up_runs_the_host_checks_first_and_stops_on_a_failure(self) -> None:
        # The scratch host has no GPU: with the GPU wanted, doctor fails and
        # up stops before the download and the stack start.
        result = self.scratch.run("up", LLM_DEFAULT_PROFILE="gpt-oss-20b-2x128k")
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("[fail] nvidia-smi found no NVIDIA GPU", output)
        self.assertIn("fix the [fail] lines above before starting", output)
        self.assertNotIn("Building the image", output)
        self.assertNotIn("are not downloaded", output)
        # A .env that names a profile that does not exist fails before the
        # download, naming the profile.
        self.expect_failure(
            "unknown profile: no-such-profile", "up", LLM_DEFAULT_PROFILE="no-such-profile", LLM_DEVICE="cpu"
        )

    def test_up_refuses_a_default_profile_without_files_and_traces_the_stack_start(self) -> None:
        self.expect_failure(
            "are not downloaded; run: bash bin/tokencrate up --weights gpt-oss-20b-mxfp4",
            "up",
            LLM_DEFAULT_PROFILE="gpt-oss-20b-2x128k",
            LLM_DEVICE="cpu",
        )
        # Nor does it download other weights first; a download it may start
        # stops at the dead proxy, or before it for want of space, and leaves
        # models.ini, which the sessions of a running model server depend on,
        # as it was.
        fetching = "Review and accept the model licenses before downloading"
        cases = {
            "nemotron-3.5-decision-8b-q4-k-m": "are not downloaded; run: bash bin/tokencrate up --weights gpt-oss",
            "gpt-oss-20b-mxfp4": fetching,
        }
        for weights, expected in cases.items():
            with self.subTest(weights=weights):
                result = self.scratch.run(
                    *("up", "--weights", weights),
                    LLM_DEFAULT_PROFILE="gpt-oss-20b-2x128k",
                    LLM_DEVICE="cpu",
                    HTTPS_PROXY="http://127.0.0.1:9",
                )
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, output)
                self.assertEqual(expected == fetching, fetching in output)
                self.assertFalse((self.scratch.root / "build" / "models.ini").exists())
        # Nothing listens on the scratch port, so the readiness wait times out
        # after the stack start was traced through the fake engine.
        result = self.scratch.run(
            "up", "--timeout", "1", HF_TOKEN="secret-fixture", FAKE_ENGINE_LLAMA_RUNNING="true", LLM_DEVICE="cpu"
        )
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("Doctor completed with 0 failure(s)", output)
        self.assertIn("Building the image tokencrate/llama:server-b", output)
        self.assertNotIn("secret-fixture", output)
        self.assertRegex(self.fake.role("llama")["Config"]["Labels"]["io.tokencrate.config-sha256"], "^[0-9a-f]{64}$")
        self.assertIn("did not become ready within 1s", output)
        self.fake.end("tokencrate-llama")
        self.expect_failure(
            "is exited before it was ready",
            "up",
            FAKE_ENGINE_LLAMA_RUNNING="true",
            FAKE_ENGINE_STATE="exited",
            LLM_DEVICE="cpu",
        )

    def test_agent_refuses_dangerous_or_unprepared_sessions(self) -> None:
        project = str(self.scratch.project)
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-2x128k")
        # The project rules are tested in tests/test_agents.py; one case here
        # proves the refusal precedes the pre-flight and the engine.
        self.expect_failure(
            "refusing to mount the root filesystem",
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            "/",
        )
        self.expect_failure("no profile selected", "agent", "pi", "--dir", project)
        self.expect_failure("unknown agent: omp (the agent is pi)", "agent", "omp")
        self.expect_failure("--agent requires pi", "smoke", "--agent", "omp")
        # A host with no model server yet learns of the cloud-only setting.
        cloud_only = (
            "or, to run pi on cloud models only, set LLM_MODEL_SERVER=false in .env and start it with --cloud and"
        )
        self.expect_failure(
            f"is not ready; download its weights and start with: bash bin/tokencrate up "
            f"--weights qwen3.8-27b-ud-q4-k-xl; {cloud_only}",
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-160k",
            "--dir",
            project,
        )
        self.expect_failure(
            f"the model server is not running (run: bash bin/tokencrate up); {cloud_only}",
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
        )
        for command in (
            ("agent", "pi", "--dir", project),
            ("ui", "pi-web", "--dir", project, "--port", str(self.scratch.ui_port)),
            ("smoke", "--agent", "pi"),
        ):
            for digest in ("", "stale-digest"):
                with self.subTest(command=command, digest=digest):
                    self.expect_failure(
                        "runs an older configuration",
                        *command,
                        "--profile",
                        "qwen3.8-27b-q4-mtp-2x128k",
                        FAKE_ENGINE_LLAMA_RUNNING="true",
                        FAKE_ENGINE_CONFIG_SHA256=digest,
                    )
        self.expect_failure(
            "unknown skill set: pocock-core (run: bash bin/tokencrate skill-sets list)",
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
            LLM_SKILL_SETS="pocock-core",
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        self.expect_failure(
            "unknown skill: nothing",
            "agent",
            "pi",
            "--skills",
            "nothing",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        # A selected skill that is missing is fetched at the start; when the
        # fetch fails (no Git host reachable here), the start is refused and
        # names the skill.
        self.expect_failure(
            "skill pocock/tdd is not fetched and the fetch failed",
            "agent",
            "pi",
            "--skills",
            "pocock/tdd",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
            FAKE_ENGINE_LLAMA_RUNNING="true",
            # Git refuses every https transport, so the fetch fails offline.
            GIT_ALLOW_PROTOCOL="file",
        )
        self.expect_failure(
            "--profile may be given once with agent",
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
        )

    def test_a_learned_allowlist_is_written_from_the_log_and_a_start_takes_it(self) -> None:
        project = os.path.realpath(self.scratch.project)
        logs = self.scratch.storage / "agents" / "egress" / agenthome.agent_home_name(Path(project))
        logs.mkdir(parents=True)
        line = '{{"time":"1796766298.465","method":"CONNECT","host":"{}","port":"443","status":"{}","result":"{}"}}\n'
        (logs / "agent-0123456789ab.jsonl").write_text(
            line.format("example.com", "200", "TCP_TUNNEL") + line.format("localtest.me", "403", "TCP_DENIED")
        )
        learn = ("allowlists", "learn", "mine", "--dir", project)
        written = self.succeed(*learn, PATH=self.scratch.tools)
        self.assertIn(f"Read {logs / 'agent-0123456789ab.jsonl'}.", written)
        path = self.scratch.root / "local" / "allowlists" / "mine.toml"
        self.assertIn(f"Wrote {path}: 1 host(s), class full (equivalent to full egress)", written)
        self.assertIn("Review it before you use it", written)
        self.expect_failure("local/allowlists/mine.toml exists; --replace overwrites it", *learn)
        self.assertNotIn("A browser UI", written)
        self.succeed(*learn, "--replace", "--since", "2026-01-01")
        self.expect_failure("is a shipped allowlist", "allowlists", "learn", "github", "--dir", project)
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-2x128k")
        start = ("agent", "pi", "--profile", "qwen3.8-27b-q4-mtp-2x128k", "--features", "", "--dir", project)
        session = self.succeed(*start, "--egress", "mine", "--", "--help", FAKE_ENGINE_LLAMA_RUNNING="true")
        self.assertIn("  mine: example.com - equivalent to full egress", session)
        (logs / "ui-pi-web.jsonl").write_text(
            line.format("example.org", "200", "TCP_TUNNEL").replace("1796766298", "1796766299")
        )
        self.assertIn(
            "A browser UI appends to one log, so this holds every earlier start of it too; --since limits it.",
            self.succeed(*learn, "--replace"),
        )

    def test_an_agent_session_has_a_proxy_only_when_egress_is_requested(self) -> None:
        project = str(self.scratch.project)
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-2x128k")
        start = ("agent", "pi", "--profile", "qwen3.8-27b-q4-mtp-2x128k", "--features", "", "--dir", project)
        for value in ("all", "report,all"):
            self.expect_failure(cli.allowlists.ALL_RETIRED, *start, "--egress", value, FAKE_ENGINE_LLAMA_RUNNING="true")
        session = self.succeed(*start, "--egress", "report", "--", "--help", FAKE_ENGINE_LLAMA_RUNNING="true")
        self.assertIn("report mode: this session reaches every public host name through its proxy", session)
        started = self.terminal_run()
        self.assertEqual(started[-2:], ["pi", "--help"])
        [name] = values(started, "--name")
        self.assertRegex(name, "^tokencrate-agent-[0-9a-f]{12}$")
        self.assertEqual(environment(started)["TOKENCRATE_EGRESS_REPORT"], "1")
        self.assertEqual(binds(started)[project], (project, True))
        self.assertEqual(self.proxies(), [name.replace("agent", "proxy-agent", 1)])
        # A pi session renders the selected features first and tags the
        # image with the selection; --features overrides LLM_FEATURES.
        rendered = self.succeed(
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--features",
            "debug",
            "--dir",
            project,
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        [tag] = re.findall(r"Features: debug \(image tag suffix ([0-9a-f]{12})\)", rendered)
        render_dir = self.scratch.root / "build" / "agents" / "pi" / tag
        self.assertIn("/opt/tokencrate/features/debug/piex-dap", (render_dir / "pi-packages.txt").read_text())
        self.expect_failure(
            "unknown feature: nope",
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--features",
            "nope",
            "--dir",
            project,
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        self.expect_failure("--features is only valid with smoke --agent, agent, or ui", "bench", "--features", "debug")
        listing = self.succeed("features", "list")
        self.assertIn("coding - ", listing)
        self.assertIn("odin - ", listing)
        private = self.scratch.root / "local" / "allowlists" / "corp.toml"
        private.parent.mkdir(parents=True)
        private.write_text('schema = 1\ndescription = "Ours"\nclass = "uploads"\nhosts = ["*.corp.example"]\n')
        listing = self.succeed("allowlists", "list", PATH=self.scratch.tools)
        self.assertIn("nuget [downloads] - ", listing)
        self.assertIn(": api.nuget.org\n", listing)
        self.assertIn("corp [local] [uploads] - Ours: *.corp.example\n", listing)
        self.assertTrue(listing.endswith("private allowlists go below local/allowlists.\n"), listing)
        private.write_text("schema = 1\n")
        doctor = self.scratch.run("doctor", LLM_DEVICE="cpu")
        self.assertIn("[warn] the allowlists do not load (allowlist corp:", doctor.stdout)
        plain = self.succeed(
            "agent", "pi", "--profile", "qwen3.8-27b-q4-mtp-2x128k", "--dir", project, FAKE_ENGINE_LLAMA_RUNNING="true"
        )
        self.assertNotIn("report mode", plain)
        self.assertEqual(len(self.proxies()), 1)
        started = self.terminal_run()
        self.assertEqual(environment(started)["TOKENCRATE_PROFILE"], "qwen3.8-27b-q4-mtp-2x128k")
        sessions, _ = binds(started)["/home/agent/.pi/agent/sessions"]
        self.assertTrue(sessions.startswith(str(self.scratch.storage / "agents" / "pi" / "project-")), sessions)
        # The skills the pre-flight resolved are the ones the container links:
        # the value reaches the engine even when no setting names one.
        self.assertEqual(self.skills(), "")
        for manifest in (self.scratch.root / "config" / "skill-sources").glob("*.toml"):
            for skill in tomllib.loads(manifest.read_text())["skill"]:
                fetched = self.scratch.storage / "skills" / manifest.stem / skill["name"]
                fetched.mkdir(parents=True)
                (fetched / "SKILL.md").write_text(f"---\nname: {skill['name']}\n---\n")
        omitted = self.succeed(
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
            FAKE_ENGINE_LLAMA_RUNNING="true",
            LLM_SKILL_SETS=None,
            LLM_SKILLS=None,
        )
        # The default selection; a copy at another digest is used, with a warning.
        self.assertEqual(self.skills(), "skill-crate/orchestrating")
        self.assertIn("skill skill-crate/orchestrating is not at its pin", omitted)
        # Either flag replaces both settings; requirements come along.
        self.succeed(
            "agent",
            "pi",
            "--skills",
            "wayfinder",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
            FAKE_ENGINE_LLAMA_RUNNING="true",
            LLM_SKILL_SETS="core",
        )
        self.assertEqual(
            self.skills(),
            "pocock/wayfinder,pocock/grilling,pocock/domain-modeling,pocock/prototype,pocock/research,"
            "pocock/setup-matt-pocock-skills",
        )
        # A feature brings the features it requires and adds its skills to
        # whatever either flag selected; the expanded selection is the tag.
        fixture = self.scratch.root / "local" / "features" / "fixture"
        fixture.mkdir(parents=True)
        (fixture / "feature.toml").write_text(
            'schema = 1\ndescription = "x"\ncheck = []\nrequires = ["debug"]\nskills = ["pocock/tdd"]\n'
        )
        common = ("--profile", "qwen3.8-27b-q4-mtp-2x128k", "--dir", project)
        tags = []
        for flags, linked in (
            (
                ("--features", "fixture", "--skills", "wayfinder"),
                "pocock/wayfinder,pocock/tdd,pocock/grilling,pocock/domain-modeling,pocock/prototype,"
                "pocock/research,pocock/setup-matt-pocock-skills,pocock/codebase-design",
            ),
            (
                ("--features", "fixture,debug", "--skill-sets", "core"),
                "skill-crate/orchestrating,pocock/tdd,pocock/codebase-design",
            ),
            (("--features", "debug,fixture", "--skills", ""), "pocock/tdd,pocock/codebase-design"),
        ):
            started = self.succeed("agent", "pi", *flags, *common, FAKE_ENGINE_LLAMA_RUNNING="true")
            self.assertIn("Skills the features select: pocock/tdd (fixture)", started)
            self.assertEqual(self.skills(), linked)
            [tag] = re.findall(r"Features: debug, fixture \(image tag suffix ([0-9a-f]{12})\)", started)
            tags.append(tag)
        self.assertEqual(len(set(tags)), 1)
        self.assertIn("fixture - x [requires debug; skills pocock/tdd]\n", self.succeed("features", "list"))
        # The container's process limit is the default unless a selected
        # feature asks for more.
        self.assertEqual(values(self.terminal_run(), "--pids-limit"), ["512"])
        (fixture / "feature.toml").write_text('schema = 1\ndescription = "x"\ncheck = []\npids_limit = 2048\n')
        self.succeed("agent", "pi", "--features", "fixture,debug", *common, FAKE_ENGINE_LLAMA_RUNNING="true")
        self.assertEqual(values(self.terminal_run(), "--pids-limit"), ["2048"])

    def test_a_stack_starts_what_its_flags_start(self) -> None:
        project = str(self.scratch.project)
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-2x128k")
        for manifest in (self.scratch.root / "config" / "skill-sources").glob("*.toml"):
            for skill in tomllib.loads(manifest.read_text())["skill"]:
                fetched = self.scratch.storage / "skills" / manifest.stem / skill["name"]
                fetched.mkdir(parents=True)
                (fetched / "SKILL.md").write_text(f"---\nname: {skill['name']}\n---\n")
        common = ("--profile", "qwen3.8-27b-q4-mtp-2x128k", "--dir", project)
        # Every start a stack applies to, with the UI's image apart.
        starts = {
            ("agent", "pi", "--dir", project): "",
            ("smoke", "--agent", "pi"): "",
            ("ui", "pi-web", "--dir", project, "--port", str(self.scratch.ui_port)): "; UI: pi-web",
        }
        for command, shown in starts.items():
            selections = []
            for flags in (
                ("--stack", "web-game"),
                ("--features", "browser,web,roles,refs,metrics,guard,coding", "--skill-sets", "game-dev"),
            ):
                self.fake.add_ui("pi-web", str(self.scratch.ui_port))
                with self.subTest(command=command, flags=flags), self.scratch.ui_listener():
                    started = self.succeed(
                        *command, *flags, "--profile", "qwen3.8-27b-q4-mtp-2x128k", FAKE_ENGINE_LLAMA_RUNNING="true"
                    )
                [tag] = re.findall(
                    rf"Features: browser, coding, guard, metrics, refs, roles, web{shown} "
                    r"\(image tag suffix ([0-9a-f]{12})\)",
                    started,
                )
                sessions = [call for call in self.fake.calls("run") if "TOKENCRATE_SKILLS" in environment(call)]
                linked = environment(sessions[-1])["TOKENCRATE_SKILLS"]
                selections.append((tag, linked))
            self.assertEqual(selections[0], selections[1], command)
            self.assertEqual(
                selections[0][1], "skill-crate/orchestrating,skill-crate/game-design,playwright/playwright-cli"
            )
        # The stack names the features and skills, so no flag for them may join it.
        for extra in (("--features", ""), ("--skills", "tdd"), ("--skill-sets", "core")):
            with self.subTest(extra=extra):
                self.expect_failure(
                    f"--stack cannot be combined with {extra[0]}: the stack names the features and skills",
                    "agent",
                    "pi",
                    "--stack",
                    "web-game",
                    *extra,
                    *common,
                )
        self.expect_failure(
            "--stack cannot be combined with --features", "ui", "pi-web", "--stack", "web-game", "--features", ""
        )
        self.expect_failure(
            "unknown stack: nope (run: bash bin/tokencrate stacks list)", "agent", "pi", "--stack", "nope"
        )
        self.expect_failure("--stack requires a stack name", "agent", "pi", "--stack", "../x")

    def test_ui_starts_the_ui_detached_behind_the_forwarder(self) -> None:
        project = str(self.scratch.project)
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-2x128k")
        # The manifests' host ports are taken on a developer host; the
        # launches name the scratch port the fake engine and the listener use.
        port = str(self.scratch.ui_port)
        common = {"FAKE_ENGINE_LLAMA_RUNNING": "true"}
        self.expect_failure(
            "coding is a feature, not a ui",
            "ui",
            "coding",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
            **common,
        )
        self.expect_failure(
            "unknown UI: nope (run: bash bin/tokencrate ui list)",
            "ui",
            "nope",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
            **common,
        )
        self.expect_failure("unsafe UI name: ../x", "ui", "../x", **common)
        self.expect_failure("no profile selected", "ui", "pi-web", "--dir", project, "--port", port, **common)
        self.expect_failure("--port requires a port from 1 to 65535", "ui", "pi-web", "--port", "x", **common)
        model = {"tokencrate-llama", "tokencrate-llama-publish"}
        self.fake.add_ui("pi-web", port)
        with self.scratch.ui_listener():
            started = self.succeed(
                "ui", "pi-web", "--profile", "qwen3.8-27b-q4-mtp-2x128k", "--dir", project, "--port", port, **common
            )
        # The UI is appended to LLM_FEATURES, the image is built for
        # that selection, and the UI and its forwarder start detached under
        # their fixed names; without a flag, no proxy does.
        self.assertIn("Features: coding, metrics, refs; UI: pi-web (image tag suffix ", started)
        self.assertIn("Building the image tokencrate/agent-pi:", started)
        self.assertEqual(set(self.fake.containers()), {*model, "tokencrate-ui-pi-web", "tokencrate-ui-forward-pi-web"})
        ports = self.fake.role("ui-forward")["NetworkSettings"]["Ports"]
        self.assertEqual(ports, {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": port}]})
        self.assertIn(
            f"pi-web is ready at http://127.0.0.1:{self.scratch.ui_port}/?cwd={urllib.parse.quote(project, safe='')} "
            f"for {project}",
            started,
        )
        self.assertIn("bash bin/tokencrate ui stop", started)
        [render_dir] = (p for p in (self.scratch.root / "build" / "agents" / "pi").iterdir() if p.is_dir())
        self.assertIn("# --- UI pi-web", (render_dir / "Dockerfile").read_text())
        # A UI is not a feature: --features cannot name it.
        self.expect_failure(
            "pi-web is a UI, not a feature; start it with: bash bin/tokencrate ui pi-web",
            "ui",
            "pi-web",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--features",
            "pi-web",
            "--dir",
            project,
            "--port",
            port,
            **common,
        )
        # --egress gives the UI a proxy; `all` is retired.
        ui_start = ("ui", "pi-web", "--profile", "qwen3.8-27b-q4-mtp-2x128k", "--dir", project, "--port", port)
        self.expect_failure(cli.allowlists.ALL_RETIRED, *ui_start, "--egress", "all", **common)
        with self.scratch.ui_listener():
            egress = self.succeed(*ui_start, "--egress", "report", **common)
        self.assertIn("TOKENCRATE_EGRESS_REPORT=1", self.fake.role("ui")["Config"]["Env"])
        self.assertIn("tokencrate-proxy-ui-pi-web", self.fake.containers())
        self.assertIn("report mode: this session reaches every public host name through its proxy", egress)
        # --cloud mounts the session's copy of the keys file into the UI
        # container alone, not into its proxy or forwarder.
        keys = self.scratch.tmp / "cloud-keys.env"
        keys.write_text("OPENAI_API_KEY=sk-test\n")
        keys.chmod(0o600)
        with self.scratch.ui_listener():
            cloud = self.succeed(*ui_start, "--cloud", "report", **{**common, "LLM_CLOUD_KEYS_FILE": str(keys)})
        self.assertIn("TOKENCRATE_CLOUD=1", self.fake.role("ui")["Config"]["Env"])
        holders = [role for role in ("ui", "ui-forward", "proxy", "llama") if self.mounts_keys(role)]
        self.assertEqual(holders, ["ui"])
        self.assertNotIn("sk-test", cloud)
        self.assertIn(f"this session gets every line of {keys}", cloud)
        self.succeed("ui", "logs", **common)
        self.assertEqual(self.fake.calls("logs")[-1], ["logs", "--follow", "id-tokencrate-ui-pi-web"])
        self.succeed("ui", "stop", **common)
        self.assertEqual(set(self.fake.containers()), model)
        self.succeed("down", **common)
        self.assertEqual((self.fake.containers(), self.fake.volumes(), self.fake.networks()), ({}, {}, {}))
        # The UI name reaches no path and no command: the engine's labels
        # are filtered by it, so any spelling is at most "not found".
        self.expect_failure("no UI container found: ../now", "ui", "stop", "../now", **common)
        self.expect_failure("usage: bin/tokencrate ui <name>", "ui", **common)
        self.expect_failure("--egress is only valid with smoke --agent, agent, or ui", "bench", "--egress")

    def test_agent_check_uses_the_selected_profile_and_never_egress(self) -> None:
        # The check starts the container the way `agent` does, so the same
        # pre-flight applies: `up` must have prepared the profile.
        self.expect_failure(
            "is not ready; download its weights",
            "smoke",
            "--agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-160k",
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-160k")
        agents = self.scratch.storage / "agents"
        check = self.succeed(
            "smoke", "--agent", "pi", "--profile", "qwen3.8-27b-q4-mtp-160k", FAKE_ENGINE_LLAMA_RUNNING="true"
        )
        checked = self.terminal_run()
        self.assertRegex(values(checked, "--name")[0], "^tokencrate-agent-check-[0-9a-f]{12}$")
        self.assertEqual(checked[-1], "/usr/local/bin/tokencrate-agent-check")
        variables = environment(checked)
        self.assertEqual(variables["TOKENCRATE_PROFILE"], "qwen3.8-27b-q4-mtp-160k")
        self.assertEqual(variables["TOKENCRATE_CHECK_ACCESS"], "offline")
        self.assertEqual(
            variables["TOKENCRATE_HOST_FINDINGS"],
            "ok|llama has no network;ok|llama resolves no public name (example.com)",
        )
        self.assertNotIn("report mode", check)
        self.assertEqual(self.proxies(), [])
        # Its project and home are scratch directories of its own.
        sources = {source for source, writable in binds(checked).values() if writable}
        self.assertTrue(sources)
        self.assertFalse([source for source in sources if source.startswith((str(self.scratch.root), str(agents)))])
        # --ui builds that UI into the checked image, so its check lines run;
        # the container stays the terminal agent's.
        with_ui = self.succeed(
            "smoke",
            "--agent",
            "pi",
            "--ui",
            "pi-web",
            "--features",
            "coding",
            "--profile",
            "qwen3.8-27b-q4-mtp-160k",
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        self.assertIn("Features: coding; UI: pi-web (image tag suffix ", with_ui)
        self.assertEqual(values(self.terminal_run(), "--label").count("io.tokencrate.role=agent"), 1)
        self.expect_failure(
            "coding is a feature, not a ui",
            "smoke",
            "--agent",
            "pi",
            "--ui",
            "coding",
            "--profile",
            "qwen3.8-27b-q4-mtp-160k",
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        self.expect_failure(
            "no profile selected; set LLM_DEFAULT_PROFILE in .env or pass --profile",
            "smoke",
            "--agent",
            "pi",
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        self.expect_failure(
            "--basic is not valid with --agent",
            "smoke",
            "--agent",
            "pi",
            "--basic",
            LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k",
        )

    def test_without_the_model_server_pi_starts_on_the_cloud_and_the_model_commands_are_refused(self) -> None:
        project = str(self.scratch.project)
        port = str(self.scratch.ui_port)
        # A local render stays; the session mounts a list without the local provider.
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-2x128k")
        keys = self.scratch.tmp / "cloud-keys.env"
        keys.write_text("OPENAI_API_KEY=sk-test\n")
        keys.chmod(0o600)
        off = {"LLM_MODEL_SERVER": "false", "LLM_CLOUD_KEYS_FILE": str(keys)}
        for arguments, message in (
            (("up",), "up needs the local model server, and LLM_MODEL_SERVER is false; agents start without it"),
            (("logs",), "logs needs the local model server, and LLM_MODEL_SERVER is false; browser UIs have ui logs"),
            (("smoke",), "smoke needs the local model server"),
            (("bench",), "bench needs the local model server"),
            (
                ("agent", "pi", "--dir", project),
                "so agent pi has no local model; add --cloud and the provider's allowlist",
            ),
            (("agent", "pi", "--cloud", "--dir", project), cli.session.CLOUD_NEEDS_EGRESS),
            # Before the agent's name, --cloud takes no value: it names the agent.
            (("agent", "--cloud", "pi", "--dir", project), cli.session.CLOUD_NEEDS_EGRESS),
            (("ui", "--cloud", "pi-web", "--dir", project, "--port", port), cli.session.CLOUD_NEEDS_EGRESS),
            (
                ("agent", "pi", "--cloud", "nowhere", "--dir", project),
                "unknown allowlist or feature: nowhere (run: bash bin/tokencrate allowlists list)",
            ),
            (
                ("ui", "pi-web", "--dir", project, "--port", port),
                "LLM_MODEL_SERVER is false, so ui pi-web has no local model",
            ),
            (("doctor", "--profile", "qwen3.8-27b-q4-mtp-2x128k"), "--profile names a local profile"),
            (
                ("agent", "pi", "--cloud", "report", "--profile", "qwen3.8-27b-q4-mtp-2x128k", "--dir", project),
                "--profile names a local profile, and LLM_MODEL_SERVER is false; omit it",
            ),
            (("agent", "pi", "--cloud", "all", "--dir", project), "--egress all and --cloud all are retired"),
        ):
            with self.subTest(arguments=arguments):
                self.expect_failure(message, *arguments, **off)
        pi_lists = self.scratch.root / "build" / "agents" / "pi"
        local = (pi_lists / "models.json").read_text()
        # A running llama service changes nothing: the session mounts its own list.
        for running in ("", "true"):
            with self.subTest(running=running):
                session = self.succeed(
                    "agent", "pi", "--cloud", "report", "--dir", project, FAKE_ENGINE_LLAMA_RUNNING=running, **off
                )
                self.assertIn("cloud_keys=OPENAI_API_KEY,0o600/0o700 ", session)
                self.assertIn("TOKENCRATE_EGRESS_REPORT", self.assert_model_list("", "models-cloud-only.json"))
        self.assertEqual(json.loads((pi_lists / "models-cloud-only.json").read_text()), {"providers": {}})
        self.assertEqual((pi_lists / "models.json").read_text(), local)
        self.assertEqual(profiles.rendered_model_ids(self.scratch.root / "build"), {"qwen3.8-27b-q4-mtp-2x128k"})
        # The containment check needs no model and no key, but a route out:
        # offline there is nothing to reach.
        self.expect_failure("an offline session reaches only the local model", "smoke", "--agent", "pi", **off)
        check = self.succeed("smoke", "--agent", "pi", "--egress", "report", **off)
        self.assertIn("cloud_keys= ", check)
        self.assertIn("TOKENCRATE_EGRESS_REPORT", self.assert_model_list("", "models-cloud-only.json"))
        # A local start mounts the local list again, with no `up` in between.
        self.succeed(
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            project,
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        self.assert_model_list("qwen3.8-27b-q4-mtp-2x128k", "models.json")
        doctor = self.scratch.run("doctor", **off)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        self.assertIn("[ok] no local model server (LLM_MODEL_SERVER=false); the GPU and port checks", doctor.stdout)
        self.assertNotIn("NVIDIA", doctor.stdout)

    def test_relative_storage_paths_resolve_from_the_repository_not_the_caller(self) -> None:
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-2x128k")
        foreign = self.scratch.tmp / "foreign-cwd"
        foreign.mkdir(exist_ok=True)
        self.succeed(
            "agent",
            "pi",
            "--profile",
            "qwen3.8-27b-q4-mtp-2x128k",
            "--dir",
            str(self.scratch.project),
            cwd=foreign,
            LLM_AGENTS_DIR="data/cli-test-agents",
            FAKE_ENGINE_LLAMA_RUNNING="true",
        )
        source, _ = binds(self.terminal_run())["/home/agent/.pi/agent/sessions"]
        self.assertTrue(source.startswith(f"{self.scratch.root}/data/cli-test-agents/pi/project-"), source)
        self.assertEqual(list(foreign.iterdir()), [])
        self.assertTrue((self.scratch.root / "data" / "cli-test-agents" / "pi").is_dir())

    def test_docker_below_28_starts_nothing_that_publishes_a_port(self) -> None:
        self.scratch.render_fixture("qwen3.8-27b-q4-mtp-2x128k")
        keys = self.scratch.tmp / "cloud-keys.env"
        keys.write_text("OPENAI_API_KEY=sk-test\n")
        keys.chmod(0o600)
        project = ("--dir", str(self.scratch.project))
        ui = ("ui", "pi-web", "--port", str(free_port()), *project)
        publish = ("agent", "pi", "--publish", str(free_port()), *project)
        local = {
            "FAKE_ENGINE_LLAMA_RUNNING": "true",
            "LLM_DEVICE": "cpu",
            "LLM_DEFAULT_PROFILE": "qwen3.8-27b-q4-mtp-2x128k",
        }
        cloud = {"LLM_MODEL_SERVER": "false", "LLM_CLOUD_KEYS_FILE": str(keys)}
        for version in ("27.5.1", ""):
            for arguments, overrides in (
                (("up",), local),
                (ui, local),
                (publish, local),
                ((*ui, "--cloud", "report"), cloud),
                ((*publish, "--cloud", "report"), cloud),
            ):
                with self.subTest(version=version, arguments=arguments):
                    self.fake.forget_calls()
                    refusal = f"28 or newer is required to publish a port (found: {version or 'unknown'}): "
                    self.expect_failure(refusal, *arguments, FAKE_DOCKER_VERSION=version, **overrides)
                    self.assertEqual(self.fake.calls("run"), [])
                    self.assertEqual(len(self.fake.calls("version")), 1)
        self.fake.forget_calls()
        for arguments, overrides in (
            (("agent", "pi", *project), local),
            (("agent", "pi", "--cloud", "report", *project), cloud),
            (("status",), local),
            (("down",), local),
        ):
            with self.subTest(arguments=arguments):
                self.succeed(*arguments, FAKE_DOCKER_VERSION="27.5.1", **overrides)
        self.assertEqual(self.fake.calls("version"), [])

    def test_status(self) -> None:
        output = self.succeed("status", FAKE_ENGINE_LLAMA_RUNNING="true")
        self.assertIn("args=ps --all --filter label=io.tokencrate.project=tokencrate\n", output)
        self.assertIn("(not reachable yet)", output)
        self.assertNotIn("older", output)
        # An older version's UI is in no list of this one.
        older = {"com.docker.compose.project": "tokencrate", "com.docker.compose.service": "agent-ui"}
        self.fake.add_container("tokencrate-ui-pi-web", older)
        self.assertIn(
            "sessions of an older TokenCrate version are running: tokencrate-ui-pi-web; ", self.succeed("status")
        )

    def test_logs_follows_the_llama_container(self) -> None:
        self.expect_failure("the model server has no container (run: bash bin/tokencrate up)", "logs")
        self.succeed("logs", FAKE_ENGINE_LLAMA_RUNNING="true")
        self.assertEqual(self.fake.calls("logs"), [["logs", "--follow", "id-tokencrate-llama"]])

    def test_display_view_refuses_without_an_agent_container_or_a_vnc_server(self) -> None:
        self.expect_failure("no agent session or UI runs in this project", "display", "view")
        self.expect_failure(
            "no running agent session or UI is named nope; running: tokencrate-ui-pi-web",
            "display",
            "view",
            "--container",
            "nope",
            FAKE_ENGINE_UI="pi-web",
        )
        self.expect_failure(
            "tokencrate-ui-pi-web has no VNC server; start the session or UI with the display feature",
            "display",
            "view",
            FAKE_ENGINE_UI="pi-web",
            FAKE_ENGINE_EXEC_STATUS="1",
        )
        self.expect_failure("--display requires a display number, such as :0", "display", "view", "--display", "x")
        self.expect_failure("usage: bin/tokencrate display view", "display")

    def test_display_view_hands_each_quiet_connection_to_an_exec_and_refuses_one_that_speaks_first(self) -> None:
        port = free_port()
        viewer = subprocess.Popen(
            [sys.executable, "-m", "tokencrate", "display", "view", "--display", ":3", "--port", str(port)],
            cwd=self.scratch.root,
            env=self.scratch.environment(FAKE_ENGINE_UI="pi-web"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(viewer.kill)
        ready = viewer.stdout.readline()
        self.assertIn(f"Showing display :3 of tokencrate-ui-pi-web to VNC viewers at 127.0.0.1:{port}", ready)
        # The fake engine's trace of the exec arrives on the connection, as
        # x11vnc's greeting does; the forwarder never is a candidate.
        with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
            received = connection.makefile().readline()
        self.assertIn("exec stdin=other ", received)
        self.assertTrue(
            received.rstrip().endswith("args=exec -i tokencrate-ui-pi-web /usr/local/bin/tokencrate-display _view 3"),
            received,
        )
        with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
            connection.sendall(b"GET / HTTP/1.1\r\n\r\n")
            # Closed unread, so the close may arrive as a reset.
            try:
                answer = connection.recv(100)
            except ConnectionResetError:
                answer = b""
        self.assertEqual(answer, b"")
        viewer.send_signal(signal.SIGTERM)
        _, errors = viewer.communicate(timeout=10)
        self.assertEqual(viewer.returncode, 128 + signal.SIGTERM)
        self.assertIn("refused a connection that spoke before the server did, as a web page does", errors)

    def test_recovery_does_not_validate_launch_pins(self) -> None:
        (self.scratch.root / "pins.env").write_text("invalid pin edit\n")
        for command in (("status",), ("logs",), ("ui", "logs", "pi-web"), ("ui", "stop"), ("down",)):
            with self.subTest(command=command):
                self.succeed(
                    *command,
                    CONTAINER_ENGINE="podman",
                    FAKE_ENGINE_LLAMA_RUNNING="true",
                    FAKE_ENGINE_UI="pi-web",
                )

    def test_a_filesystem_error_is_reported_in_the_wrapper_voice(self) -> None:
        # No function converts an OSError; the dispatcher reports every one.
        self.expect_failure("TokenCrate: filesystem operation failed", "init", LLM_WEIGHTS_DIR="/dev/null/models")

    def test_option_errors(self) -> None:
        self.expect_failure("unexpected argument for up: extra", "up", "extra")
        self.expect_failure("positive integer", "up", "--timeout", "nope")
        self.expect_failure("--timeout is only valid with up", "smoke", "--timeout", "1")
        self.expect_failure("unknown command: wait (run: bash bin/tokencrate help)", "wait")
        self.expect_failure("unknown option for up: --refresh", "up", "--refresh")
        self.expect_failure("all is available through weights fetch", "up", "--weights", "all")
        self.expect_failure(
            "unknown weights: missing (available: ", "up", "--weights", "qwen3.8-27b-ud-q4-k-xl,missing"
        )
        self.expect_failure("unsafe weights name: '../x'", "up", "--weights", "../x")
        self.expect_failure("--weights requires a comma-separated list of weights names", "up", "--weights", "")
        self.expect_failure("unsafe profile name: '--long'", "bench", "--profiles", "--long")
        # A value that is the next flag, or empty, is not a value.
        self.expect_failure("--profile requires a profile id", "smoke", "--profile", "--basic")
        self.expect_failure("--dir requires a directory", "agent", "pi", "--dir", "")
        self.expect_failure("--port requires a port from 1 to 65535", "stats", "--serve", "--port", "04210")
        self.expect_failure(
            "unknown option for weights status: --refresh", "weights", "status", "--refresh", "qwen3.8-27b-ud-q4-k-xl"
        )
        self.expect_failure(
            "--verify applies to weights status", "weights", "fetch", "--verify", "qwen3.8-27b-ud-q4-k-xl"
        )
        self.expect_failure("--profile is only valid with", "profiles", "check", "--profile", "missing")
        self.expect_failure("--basic is only valid with smoke", "bench", "--basic")
        self.expect_failure("usage: bin/tokencrate pins check", "pins", "check", "node", "extra")
        self.expect_failure("unknown pin component 'rust'", "pins", "check", "rust")
        self.expect_failure("no profile selected", "smoke", FAKE_ENGINE_LLAMA_RUNNING="true")
        self.expect_failure("draft needs hf:<owner>/<repository>:<file.gguf>", "weights", "draft", "not-a-spec")
        self.expect_failure("unknown command", "frobnicate")
        # doctor keeps the host checks and warns about a profile it cannot find.
        self.assertIn(
            "unknown profile nope, so its host requirements were not checked",
            self.succeed("doctor", "--profile", "nope", LLM_DEVICE="cpu"),
        )

    def test_models_status_reports_missing_files_without_the_engine(self) -> None:
        result = self.scratch.run(
            "weights", "status", "qwen3.8-27b-ud-q4-k-xl", PATH=self.scratch.tools, HF_TOKEN="secret-fixture"
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("Qwen3.8-27B-UD-Q4_K_XL.gguf: missing", result.stdout)


class CommandTableTests(unittest.TestCase):
    """The table is the interface: usage lines, flag sets, and refusals agree."""

    # One accepted value per flag that carries one.
    VALUES = {
        "--profile": "x",
        "--profiles": "x",
        "--weights": "x",
        "--timeout": "5",
        "--iterations": "2",
        "--features": "",
        "--ui": "x",
        "--skills": "",
        "--skill-sets": "",
        "--stack": "x",
        "--port": "4210",
        "--dir": ".",
        "--since": "7d",
        "--agent": "pi",
        "--memory": "project",
        "--container": "x",
        "--display": ":0",
        "--publish": "5000",
        "--egress": "report",
    }
    FLAGS = sorted({flag for command in cli.COMMANDS for flag in command.flags} - {"--"})

    def arguments(self, command: cli.Command, flag: str) -> list[str]:
        """The flag with a value when it takes one, after the positional
        arguments the entry needs."""
        return ["x"] * command.arguments[0] + ([flag, self.VALUES[flag]] if flag in self.VALUES else [flag])

    def test_every_usage_line_names_exactly_the_flags_its_entry_accepts(self) -> None:
        for command in cli.COMMANDS:
            with self.subTest(command=command.name):
                self.assertIn(f"  {command.usage}\n      {command.summary}\n", cli.USAGE)
                self.assertEqual(set(re.findall(r"--[a-z][a-z-]*", command.usage)), set(command.flags) - {"--"})
                self.assertEqual("[-- args]" in command.usage, "--" in command.flags)

    def test_argv_resolves_to_the_subcommand_or_mode_it_names(self) -> None:
        for argv, expected in (
            (["smoke", "--profile", "x", "--agent", "pi"], "smoke --agent"),
            (["smoke"], "smoke"),
            (["stats", "--since", "7d", "--serve"], "stats --serve"),
            (["ui", "stop"], "ui stop"),
            (["ui", "pi-web"], "ui"),
            (["pins"], "pins"),
            (["pins", "check", "node"], "pins check"),
        ):
            self.assertEqual(cli.resolve(argv)[0].name, expected, argv)
        with self.assertRaises(TokenCrateError) as refused:
            cli.resolve(["weights", "bogus"])
        self.assertEqual(str(refused.exception), "usage: bin/tokencrate weights list | fetch | status | draft")

    def test_every_flag_is_refused_by_every_entry_that_does_not_take_it(self) -> None:
        for command in cli.COMMANDS:
            for flag in self.FLAGS:
                with self.subTest(command=command.name, flag=flag):
                    if flag in command.flags:
                        options, _ = cli.parse(command, self.arguments(command, flag))
                        self.assertIn(flag, options)
                        continue
                    with self.assertRaises(TokenCrateError) as refused:
                        cli.parse(command, self.arguments(command, flag))
                    self.assertRegex(
                        str(refused.exception),
                        rf"^{re.escape(flag)} (is only valid with|applies to|is not valid with) ",
                    )

    def test_egress_needs_a_value_and_cloud_takes_one_when_one_follows(self) -> None:
        agent = cli.BY_NAME["agent"]
        for arguments, expected in (
            (["pi", "--cloud", "--dir", "x"], {"--cloud": True, "--dir": "x"}),
            (["pi", "--cloud", "--", "-p"], {"--cloud": True, "--": ["-p"]}),
            (["pi", "--cloud"], {"--cloud": True}),
            (["pi", "--cloud", "report"], {"--cloud": "report"}),
            (["pi", "--cloud", "a,b", "--egress", "c"], {"--cloud": "a,b", "--egress": "c"}),
        ):
            with self.subTest(arguments=arguments):
                options, _ = cli.parse(agent, arguments)
                self.assertEqual(options, expected)
        # Until the positional argument is there, the next word is that
        # argument, not --cloud's value.
        for command, arguments, expected, names in (
            ("agent", ["--cloud", "pi"], {"--cloud": True}, ["pi"]),
            ("agent", ["--cloud", "pi", "--egress", "report"], {"--cloud": True, "--egress": "report"}, ["pi"]),
            ("agent", ["pi", "--cloud", "anthropic"], {"--cloud": "anthropic"}, ["pi"]),
            ("ui", ["--cloud", "pi-web", "--egress", "x"], {"--cloud": True, "--egress": "x"}, ["pi-web"]),
            ("ui", ["pi-web", "--cloud", "x"], {"--cloud": "x"}, ["pi-web"]),
        ):
            with self.subTest(command=command, arguments=arguments):
                self.assertEqual(cli.parse(cli.BY_NAME[command], arguments), (expected, names))
        with self.assertRaises(TokenCrateError) as refused:
            cli.parse(agent, ["pi", "--cloud", ""])
        self.assertEqual(
            str(refused.exception),
            "--cloud requires report (every host, logged) or a comma-separated list of allowlists, features, and hosts",
        )
        self.assertEqual(cli.egress_value({"--cloud": "a,b", "--egress": "c"}), "c,a,b")
        self.assertEqual(cli.egress_value({"--cloud": True, "--egress": "c"}), "c")
        self.assertEqual(cli.egress_value({"--cloud": True}), "")
        for arguments in (["pi", "--egress"], ["pi", "--egress", "--dir", "x"], ["pi", "--egress", ""]):
            with self.subTest(arguments=arguments), self.assertRaises(TokenCrateError) as refused:
                cli.parse(agent, arguments)
            self.assertEqual(
                str(refused.exception),
                "--egress requires report (every host, logged) or a comma-separated list of allowlists, features, "
                "and hosts",
            )
        for name in ("agent", "smoke --agent", "ui"):
            self.assertEqual(cli.refusal(cli.BY_NAME[name], "--no-peers"), f"unknown option for {name}: --no-peers")

    def test_the_refusals_the_documentation_quotes_are_generated_unchanged(self) -> None:
        by_name = cli.BY_NAME
        for name, flag, expected in (
            ("bench", "--egress", "--egress is only valid with smoke --agent, agent, or ui"),
            ("bench", "--cloud", "--cloud is only valid with agent or ui"),
            ("ui", "--memory", "--memory is only valid with agent"),
            ("stats", "--profile", "--profile is only valid with doctor, smoke, agent, or ui"),
            ("stats", "--profiles", "--profiles is only valid with bench"),
            ("bench", "--serve", "--serve is only valid with stats"),
            ("bench", "--since", "--since is only valid with stats, transcripts, or allowlists learn"),
            ("up", "--verify", "--verify is only valid with weights status"),
            ("stats", "--port", "--port applies to stats --serve"),
            ("smoke", "--features", "--features applies to smoke --agent"),
            ("smoke", "--egress", "--egress applies to smoke --agent"),
            ("smoke --agent", "--basic", "--basic is not valid with --agent"),
            ("weights fetch", "--verify", "--verify applies to weights status"),
            ("up", "--bogus", "unknown option for up: --bogus"),
        ):
            self.assertEqual(cli.refusal(by_name[name], flag), expected)
        with self.assertRaises(TokenCrateError) as refused:
            cli.parse(by_name["agent"], ["pi", "--profile", "a", "--profile", "b"])
        self.assertEqual(str(refused.exception), "--profile may be given once with agent")
        # --publish repeats; each occurrence is kept for publish.parse.
        options, _ = cli.parse(by_name["agent"], ["pi", "--publish", "5000", "--publish", "8080:80,9000"])
        self.assertEqual(options["--publish"], ["5000", "8080:80,9000"])
        with self.assertRaises(TokenCrateError) as refused:
            cli.parse(by_name["stats"], ["extra"])
        self.assertEqual(str(refused.exception), "unexpected argument for stats: extra")
        with self.assertRaises(TokenCrateError) as refused:
            cli.parse(by_name["ui stop"], ["a", "b"])
        self.assertEqual(str(refused.exception), "usage: bin/tokencrate ui stop [<name>]")


class SignalTests(unittest.TestCase):
    def test_a_hang_up_or_termination_unwinds_and_an_inherited_ignore_is_left_alone(self) -> None:
        # nohup and setsid ignore SIGHUP; a backgrounded command keeps running.
        previous = {signum: signal.getsignal(signum) for signum in (signal.SIGHUP, signal.SIGTERM)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in previous.items()])
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        cli.install_signal_handlers()
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        with self.assertRaises(SystemExit) as exited:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        self.assertEqual(exited.exception.code, 128 + signal.SIGTERM)

    def test_the_first_signal_ignores_the_next_so_the_unwind_runs_to_its_end(self) -> None:
        previous = {signum: signal.getsignal(signum) for signum in (signal.SIGHUP, signal.SIGTERM)}
        self.addCleanup(lambda: [signal.signal(signum, handler) for signum, handler in previous.items()])
        for signum in previous:
            signal.signal(signum, signal.SIG_DFL)
        cli.install_signal_handlers()
        with self.assertRaises(SystemExit) as exited:
            signal.getsignal(signal.SIGHUP)(signal.SIGHUP, None)
        self.assertEqual(exited.exception.code, 128 + signal.SIGHUP)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)


if __name__ == "__main__":
    unittest.main()
