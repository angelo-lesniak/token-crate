#!/usr/bin/env python3
"""End-to-end check of TokenCrate with real containers and the fixture models.

The setup copies the fixture weights and profiles into config/, fetches
the shipped skill sources, and runs `up` (which waits for the default
profile). The checks run the smoke and bench probes (which swap the loaded
model between the two fixture profiles), the agent check and a prompt for
each agent (pi for every shipped toolchain selection), the thinking-level
check, and the home lifecycle of both agents and pi-web on the
images the run builds. `down`, the removal of the fixture copies, reports,
and scratch homes follow; the model files and images stay for the next
run. It needs a container engine and network access (the pinned images,
0.4 GB of model files on the first run, github.com for the skill sources) and
takes several minutes. With LLM_DEVICE=cpu (the default here) the models
run on the CPU image; LLM_DEVICE=nvidia or amd uses that device's path.
Requires PyYAML.

Usage: python3 tests/integration.py [-k pattern]   (the unittest options;
CONTAINER_ENGINE selects the engine, PROMPT_TIMEOUT bounds every agent
prompt in seconds). The module name keeps it out of the `test_*`
discovery of the static gate.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.support import HOME_IN_CONTAINER, home_tmpfs_directories  # noqa: E402
from tokencrate import agenthome, env, session, uis  # noqa: E402
from tokencrate import engine as engines  # noqa: E402

FIXTURES = ROOT / "tests/fixtures"
WEIGHTS = ("ci-tiny", "ci-small")
PROFILES = ("ci-tiny", "ci-small", "ci-think")
SKILL_SOURCES = ("anthropic", "playwright", "pocock", "skill-crate", "superpowers")
# Shipped skill sets the agent checks load.
SKILL_SETS = ("core", "poc")
# Shipped skills in no skill set, which the agent checks load too.
SKILLS = ("anthropic/frontend-design", "anthropic/mcp-builder", "superpowers/verification-before-completion")
# Every shipped feature selection: the agent check and a prompt run for each.
SELECTIONS = (
    "coding",
    "coding,metrics",
    "coding,debug,dotnet,web,browser",
    "coding,debug,odin",
    "coding,guard,judge,todo,mcp,search",
    "roles,memory,hindsight,metrics",
)
# The two CI jobs that own the selections: a job builds each of its
# selections' images once, for the agent check and the pi prompt. The
# split balances the jobs by their build and CPU prompt times; `coding`
# and `coding,metrics` share a job, where the second prompt reuses the
# first one's prompt cache.
SELECTION_JOBS = {
    "features-a": ("coding", "coding,metrics", "coding,debug,dotnet,web,browser", "roles,memory,hindsight,metrics"),
    "features-b": ("coding,debug,odin", "coding,guard,judge,todo,mcp,search"),
}
# A prompt the agent never answers has nothing to wake it: a lost model
# response leaves the process in its event loop with no request open, and
# the agent has no timeout of its own. The bound is generous because the
# fixture models run on the CPU. oh-my-pi's cold prompt on ci-small takes
# over ten minutes there, so only the concurrent clients test prompts it,
# with its own bound.
PROMPT_TIMEOUT = float(os.environ.get("PROMPT_TIMEOUT", "600"))
HOME = HOME_IN_CONTAINER
README_TEXT = "# Integration project\n\nA scratch project for the agent checks.\n"


def tokencrate(*arguments: str, capture: bool = False, check: bool = True, timeout: float | None = None):
    """Run the shim from the checkout with a closed stdin. A captured run
    echoes its output afterwards, so the log holds every command."""
    result = subprocess.run(
        ["bash", "bin/tokencrate", *arguments],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        text=True,
        check=check,
        timeout=timeout,
    )
    if capture:
        print(result.stdout, end="", flush=True)
    return result


class IntegrationTests(unittest.TestCase):
    settings: env.Settings
    engine: engines.Engine
    scratch: Path
    project: Path
    reports: list[str] = []

    @classmethod
    def setUpClass(cls) -> None:
        for kind, names in (("weights", WEIGHTS), ("profiles", PROFILES)):
            for name in names:
                if (ROOT / "config" / kind / f"{name}.toml").exists():
                    raise RuntimeError(f"config/{kind}/{name}.toml already exists; remove it first")
        cls.scratch = Path(tempfile.mkdtemp(prefix="tokencrate-integration-"))
        cls.addClassCleanup(cls.cleanup)
        cls.project = cls.scratch / "project"
        cls.project.mkdir()
        (cls.scratch / "skills").mkdir()
        (cls.project / "README.md").write_text(README_TEXT, encoding="utf-8")
        # The environment set here wins over .env for every wrapper command.
        os.environ.setdefault("LLM_DEVICE", "cpu")
        os.environ.update(
            LLM_DEFAULT_PROFILE="ci-small",
            LLM_SKILL_SETS=",".join(SKILL_SETS),
            LLM_SKILLS=",".join(SKILLS),
            LLM_SKILLS_DIR=str(cls.scratch / "skills"),
            LLM_PROJECT_ROOTS=os.path.realpath(tempfile.gettempdir()),
        )
        os.environ.pop("HF_TOKEN", None)
        if not (ROOT / ".env").is_file():
            tokencrate("init")
        cls.settings = env.load(ROOT)
        cls.engine = engines.detect(cls.settings)
        print(f"engine {cls.engine.name}, LLM_DEVICE={os.environ['LLM_DEVICE']}", flush=True)
        for kind, names in (("weights", WEIGHTS), ("profiles", PROFILES)):
            for name in names:
                shutil.copy(FIXTURES / kind / f"{name}.toml", ROOT / "config" / kind / f"{name}.toml")
        tokencrate("skills", "fetch", *SKILL_SOURCES)
        tokencrate("skills", "status", *SKILL_SOURCES)
        cls.addClassCleanup(tokencrate, "down", capture=True, check=False)
        tokencrate("up", "--weights", "ci-small,ci-tiny")
        if "  ci-small: loaded" not in tokencrate("status", capture=True).stdout.splitlines():
            raise AssertionError("up did not leave the default profile loaded")

    @classmethod
    def cleanup(cls) -> None:
        for kind, names in (("weights", WEIGHTS), ("profiles", PROFILES)):
            for name in names:
                (ROOT / "config" / kind / f"{name}.toml").unlink(missing_ok=True)
        for report in cls.reports:
            Path(report).unlink(missing_ok=True)
        if hasattr(cls, "settings"):
            for agent in agenthome.AGENTS:
                shutil.rmtree(session.agent_home_directory(cls.settings, agent, cls.project), ignore_errors=True)
        shutil.rmtree(cls.scratch, ignore_errors=True)

    # --- Helpers ---------------------------------------------------------

    def expect_status(self, line: str) -> None:
        """`status` prints one line per rendered profile with the router's state."""
        self.assertIn(f"  {line}", tokencrate("status", capture=True).stdout.splitlines(), f"status lacks '{line}'")

    def probe(self, *arguments: str) -> str:
        output = tokencrate(*arguments, capture=True).stdout
        self.reports.extend(re.findall(r"^Saved [a-z]+ (?:report|samples) to (.+)$", output, re.MULTILINE))
        return output

    def prompt(self, what: str, *arguments: str) -> subprocess.CompletedProcess:
        """A batch prompt through `agent`; its stdin is closed, so the agent
        cannot wait for a terminal."""
        try:
            return tokencrate("agent", *arguments, capture=True, check=False, timeout=PROMPT_TIMEOUT)
        except subprocess.TimeoutExpired as error:
            self.report_stall(error)
            self.fail(f"{what} did not answer within {PROMPT_TIMEOUT:g}s (PROMPT_TIMEOUT)")

    def report_stall(self, error: subprocess.TimeoutExpired) -> None:
        """What a prompt that ran out of time leaves to read: its output so
        far (the event stream says which request or tool it waits on), the
        processes of each agent container still running (a subagent child
        is one), and the model server's last log lines (whether a request is
        still being processed)."""
        output = error.output or b""
        print(output.decode("utf-8", "replace") if isinstance(output, bytes) else output, flush=True)
        for service in ("agent-pi", "agent-omp"):
            found = self.engine.command(
                "ps", "-q", "--filter", f"label={engines.SERVICE_LABEL}={service}", capture=True, check=False
            )
            for container in found.stdout.split():
                processes = self.engine.command(
                    "exec", container, "ps", "-eo", "pid,ppid,etime,args", capture=True, check=False
                )
                print(f"--- processes in {service} {container}\n{processes.stdout}{processes.stderr}", flush=True)
        for llama in self.engine.llama_container_ids():
            logs = self.engine.command("logs", "--tail", "60", llama, capture=True, check=False)
            print(f"--- last lines of the model server's log\n{logs.stdout}{logs.stderr}", flush=True)

    def assert_project_untouched(self) -> None:
        self.assertEqual([p.name for p in self.project.rglob("*") if p.is_file()], ["README.md"])
        self.assertEqual((self.project / "README.md").read_bytes(), README_TEXT.encode("utf-8"))

    # --- Checks ------------------------------------------------------------

    def test_concurrent_clients(self) -> None:
        from tests.concurrent_clients import run

        # Fresh state is part of this test: retained UI settings must not
        # silently select a different effective model.
        project = self.scratch / "concurrent-project"
        project.mkdir()
        try:
            run(ROOT, project)
        finally:
            for directory in (project, project.with_name(project.name + "-peer")):
                for agent in agenthome.AGENTS:
                    shutil.rmtree(session.agent_home_directory(self.settings, agent, directory), ignore_errors=True)

    def test_probes_swap_the_loaded_model(self) -> None:
        self.probe("smoke", "--profile", "ci-small")
        self.expect_status("ci-small: loaded")
        self.expect_status("ci-tiny: unloaded")
        self.probe("smoke", "--basic", "--profile", "ci-tiny")
        self.expect_status("ci-tiny: loaded")
        self.expect_status("ci-small: unloaded")
        output = self.probe("bench", "--profiles", "ci-small", "--iterations", "2")
        self.assertRegex(
            output, r"(?m)^\| ci-small \| short \| [0-9]{2,} \|", "bench did not measure a multi-token prompt"
        )

    def test_agent_checks_pass(self) -> None:
        for selection in selections():
            with self.subTest(agent="pi", features=selection):
                tokencrate("smoke", "--agent", "pi", "--features", selection)

    def test_omp_check_passes(self) -> None:
        tokencrate("smoke", "--agent", "omp")

    def test_pi_runs_each_selection(self) -> None:
        for selection in selections():
            with self.subTest(features=selection):
                result = self.prompt(
                    f"pi ({selection})",
                    "pi",
                    "--features",
                    selection,
                    "--dir",
                    str(self.project),
                    "--",
                    "--mode",
                    "json",
                    "-p",
                    "Read README.md in the current directory and reply with its first heading, nothing else.",
                )
                self.assertEqual(result.returncode, 0)
                answers = []
                for line in result.stdout.splitlines():
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "message_end":
                        continue
                    message = event.get("message", {})
                    if message.get("role") == "assistant" and message.get("stopReason") in ("stop", "length"):
                        answers.extend(
                            part.get("text", "").strip()
                            for part in message.get("content", [])
                            if part.get("type") == "text"
                        )
                self.assertTrue(any(answers), "pi produced no completed assistant answer")
                # An extension that fails to load is reported before the answer.
                self.assertNotRegex(result.stdout, r"(?i)failed to load|error loading")
        self.assert_project_untouched()

    def test_thinking_level_reaches_the_template(self) -> None:
        """The ci-think server writes every formatted prompt below /tmp/prompts
        in the llama container; the prompt that carries the marker must render
        the low-effort sentence and not the profile's default (medium), which
        is what a request without a usable level would render. The toy model
        never closes its think block, so the agent's exit status is not checked."""
        llama = self.engine.running_llama_id()
        for agent in agenthome.AGENTS:
            with self.subTest(agent=agent):
                marker = f"TOKENCRATE-THINK-{agent}-{os.getpid()}"
                self.prompt(
                    f"{agent} --thinking low",
                    agent,
                    "--profile",
                    "ci-think",
                    "--dir",
                    str(self.project),
                    "--",
                    "--thinking",
                    "low",
                    "-p",
                    marker,
                )
                found = self.engine.command(
                    "exec", llama, "grep", "-rlF", marker, "/tmp/prompts", capture=True, check=False
                )
                prompts = found.stdout.split()
                self.assertTrue(prompts, f"no prompt carrying {marker} reached the ci-think server")
                for prompt in prompts:
                    text = self.engine.command("exec", llama, "cat", prompt, capture=True).stdout
                    self.assertIn("Reasoning effort is set to low", text, prompt)
                    self.assertNotIn("Reasoning effort is set to medium", text, prompt)
        self.assert_project_untouched()

    def test_home_lifecycle_pi(self) -> None:
        self.home_lifecycle("pi")

    def test_home_lifecycle_omp(self) -> None:
        self.home_lifecycle("omp")

    def test_home_lifecycle_pi_web(self) -> None:
        self.home_lifecycle("pi", ui="pi-web")

    def home_lifecycle(self, agent: str, ui: str | None = None) -> None:
        """The agent home without a model: the production service rendered
        through the wrapper's Compose invocation (its tmpfs, hardening, user
        mapping, and retained mounts), run from the image the run builds with
        networking disabled in a disposable Compose project with scratch
        retained directories. A terminal container runs `sleep`; a UI
        container runs its launcher and daemon."""
        settings, engine = self.settings, self.engine
        scratch = Path(tempfile.mkdtemp(prefix=f"home-lifecycle-{ui or agent}-", dir=self.scratch))
        home, project = scratch / "home", scratch / "project"
        project.mkdir()
        entry = uis.ui_entry(settings, ui) if ui else None
        selected = (
            [*(s for s in session.selected_features(settings, None) if s.name != entry.name), entry] if ui else None
        )
        state = entry.ui.state if entry else None
        session.prepare_mountpoints(home, agent, state)
        # Host files outside the retained directories stay on disk and never enter the home.
        (home / "host-unlisted").write_text("host data")
        (home / f".{agent}/agent/host-marker").write_text("host data")
        retained = session.persistent_directories(agent, state)
        extra = session.session_variables(project, home, "ci-small")
        if ui:
            extra.update(
                session.render_image(settings, selected),
                TOKENCRATE_UI_COMMAND=entry.ui.command,
                TOKENCRATE_UI_PORT=str(entry.ui.port),
                TOKENCRATE_UI_STATE=state,
            )
            service_name, compose_profiles, port = "agent-ui", ("ui",), entry.ui.port
        else:
            if agent == "pi":
                extra.update(session.render_image(settings, session.selected_features(settings, None)))
            service_name, compose_profiles, port = f"agent-{agent}", (f"agent-{agent}",), None
        engine.compose("build", service_name, compose_profiles=compose_profiles, **extra)
        rendered = engine.compose("config", compose_profiles=compose_profiles, capture=True, **extra)
        service = yaml.safe_load(rendered.stdout)["services"][service_name]
        for key in ("build", "profiles", "networks", "depends_on"):
            service.pop(key, None)
        service.update(pull_policy="never", network_mode="none", stop_grace_period="2s")
        service["command"] = [extra["TOKENCRATE_UI_COMMAND"]] if ui else ["sleep", "600"]
        for mount in service["volumes"]:
            if mount.get("type") == "bind":
                mount["source"] = str((ROOT / mount["source"]).resolve())
        # Terminal and UI containers share transcript storage, never live settings.
        peer = copy.deepcopy(service)
        peer["command"] = ["sleep", "600"]
        peer["volumes"] = [m for m in peer["volumes"] if not (state and m["target"] == f"{HOME}/{state}")]
        compose_file = scratch / "compose.json"
        compose_file.write_text(json.dumps({"services": {"first": service, "peer": peer}}))
        name = scratch.name

        def run(*words: str, **kwargs) -> str:
            result = subprocess.run(
                [engine.name, *words], check=True, text=True, stdout=subprocess.PIPE, env=engine.env, **kwargs
            )
            return result.stdout.strip()

        def compose(*words: str) -> str:
            return run("compose", "--project-name", name, "--file", str(compose_file), *words)

        def container(service: str) -> str:
            return run(
                "ps",
                "-q",
                "--filter",
                f"label={engines.PROJECT_LABEL}={name}",
                "--filter",
                f"label={engines.SERVICE_LABEL}={service}",
            )

        def execute(cid: str, script: str) -> str:
            # Every script here is a file check or a daemon query: a daemon
            # that accepts and never answers must not hang the run.
            return run("exec", cid, "bash", "-ec", script, timeout=30)

        def fixture(cid: str) -> None:
            runtime = ["bun", "run", "-"] if agent == "omp" else ["node", "--input-type=module"]
            print(
                run(
                    "exec",
                    "-i",
                    cid,
                    *runtime,
                    input=(FIXTURES / "home-lifecycle/sessions.mjs").read_text(),
                    timeout=90,
                ),
                flush=True,
            )

        def ready(cid: str) -> None:
            """The entrypoint has written the model list and the UI answers.
            A UI daemon listens on the container's address on its network,
            not on loopback, so the probe tries each address of the
            container's own name."""
            script = f"test -f {HOME}/.{agent}/agent/models.{'json' if agent == 'pi' else 'yml'}"
            if ui:
                # Loopback first: a container without a network (this
                # fixture) resolves nothing, and an unbounded lookup would
                # spend the deadline on resolver timeouts.
                script += (
                    f' && (curl -sf --max-time 5 -o /dev/null "http://127.0.0.1:{port}/" && exit 0;'
                    ' for address in $(timeout 3 getent ahostsv4 "$(cat /etc/hostname)" 2>/dev/null'
                    " | awk '{print $1}' | sort -u); do"
                    f' curl -sf --max-time 5 -o /dev/null "http://$address:{port}/" && exit 0; done; exit 1)'
                )
            deadline = time.monotonic() + 65
            quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "timeout": 30}
            while subprocess.call([engine.name, "exec", cid, "sh", "-c", script], env=engine.env, **quiet) != 0:
                self.assertLess(time.monotonic(), deadline, "the entrypoint or the UI did not become ready")
                time.sleep(0.5)

        def absent(cid: str, *paths: str) -> None:
            execute(cid, "; ".join(f"test ! -e {HOME}/{path}" for path in paths))

        def settings_json(cid: str) -> str:
            return execute(cid, f"cat {HOME}/.pi/agent/settings.json")

        def check(cid: str) -> None:
            ready(cid)
            absent(cid, "host-unlisted", f".{agent}/agent/host-marker", "planted")
            execute(cid, f"test -L {HOME}/.agents/skills")
            for relative in home_tmpfs_directories(agent):
                target = str(Path(HOME) / relative)
                self.assertEqual(
                    execute(cid, f"stat -c '%u:%g:%a' {target}"), f"{os.getuid()}:{os.getgid()}:750", target
                )
                execute(cid, f"touch {target}/owned-check; rm {target}/owned-check")
            fixture(cid)
            for relative in retained:
                execute(cid, f"test -w {HOME}/{relative}")

        try:
            compose("up", "--no-build", "--detach", "first")
            first = container("first")
            check(first)
            print(execute(first, f"du -sk {HOME}"), flush=True)
            execute(first, f"touch {HOME}/planted; mkdir -p {HOME}/.cache; touch {HOME}/.cache/unlisted")
            if agent == "pi":
                execute(
                    first,
                    f"node -e \"const fs=require('fs'),p='{HOME}/.pi/agent/settings.json',"
                    "s=JSON.parse(fs.readFileSync(p));s.lifecycleMarker=true;"
                    'fs.writeFileSync(p,JSON.stringify(s));"',
                )
            for relative in retained:
                execute(first, f"echo retained > {HOME}/{relative}/lifecycle-marker")
            compose("up", "--no-build", "--detach", "peer")
            other = container("peer")
            # The peer runs no UI launcher, so it only needs the generated config.
            execute(other, f"for i in {{1..100}}; do test -f {HOME}/.{agent}/agent/models.* && break; sleep .1; done")
            absent(other, "planted", ".pi-web/lifecycle-marker")
            fixture(other)
            if agent == "pi":
                self.assertNotIn("lifecycleMarker", settings_json(other))
                self.assertIn("lifecycleMarker", settings_json(first))
            run("stop", "--time", "2", other)
            for action in ("restart", "recreate"):
                if action == "restart":
                    run("stop", "--time", "2", first)
                    run("start", first)
                else:
                    compose("up", "--no-build", "--detach", "--force-recreate", "first")
                    first = container("first")
                check(first)
                absent(first, ".cache/unlisted")
                if agent == "pi":
                    self.assertNotIn("lifecycleMarker", settings_json(first))
                for relative in retained:
                    self.assertEqual(
                        execute(first, f"cat {HOME}/{relative}/lifecycle-marker"), "retained", (action, relative)
                    )
            self.assertEqual((home / "host-unlisted").read_text(), "host data")
        except BaseException:
            print(compose("logs", "--no-color"), flush=True)
            raise
        finally:
            compose("down", "--timeout", "2")


# CI runs the suite as parallel jobs, each with its own stack. Every test
# names its job here, so a new test cannot drop out of CI unnoticed.
CI_JOBS = {
    "test_agent_checks_pass": ("features-a", "features-b"),
    "test_omp_check_passes": ("clients",),
    "test_concurrent_clients": ("clients",),
    "test_home_lifecycle_pi": ("clients",),
    "test_home_lifecycle_omp": ("clients",),
    "test_home_lifecycle_pi_web": ("clients",),
    "test_pi_runs_each_selection": ("features-a", "features-b"),
    "test_probes_swap_the_loaded_model": ("probes",),
    "test_thinking_level_reaches_the_template": ("probes",),
}


def selections() -> tuple[str, ...]:
    """The selections of this CI job (TOKENCRATE_CI_JOB), or all of them."""
    return SELECTION_JOBS.get(os.environ.get("TOKENCRATE_CI_JOB", ""), SELECTIONS)


def load_tests(loader: unittest.TestLoader, tests: unittest.TestSuite, pattern: str | None) -> unittest.TestSuite:
    """With TOKENCRATE_CI_JOB set, only that job's tests run."""
    every = set(unittest.TestLoader().getTestCaseNames(IntegrationTests))
    if every != CI_JOBS.keys():
        raise RuntimeError(f"CI_JOBS does not match the tests: {sorted(every ^ CI_JOBS.keys())}")
    if sorted(selection for owned in SELECTION_JOBS.values() for selection in owned) != sorted(SELECTIONS):
        raise RuntimeError("SELECTION_JOBS must hold every selection once")
    job = os.environ.get("TOKENCRATE_CI_JOB")
    if not job:
        return tests
    if not any(job in jobs for jobs in CI_JOBS.values()):
        raise RuntimeError(f"TOKENCRATE_CI_JOB={job} names no job in CI_JOBS")
    selected = [name for name in loader.getTestCaseNames(IntegrationTests) if job in CI_JOBS[name]]
    return unittest.TestSuite(IntegrationTests(name) for name in selected)


if __name__ == "__main__":
    # A Ctrl-C ends the suite after the current test, so the class cleanups
    # (`down`, the fixture copies) still run.
    unittest.main(verbosity=2, catchbreak=True)
