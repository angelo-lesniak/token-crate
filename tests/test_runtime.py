"""The readiness wait behind `up`, `init`, and `status`, with the engine and
HTTP stubbed."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from tests.support import SOURCE_ROOT, Scratch
from tokencrate import TokenCrateError, env, models, runtime
from tokencrate import engine as engines
from tokencrate.engine import Engine


class FakeEngine:
    """One llama container whose state is the next of `states` per poll (the
    last one repeats); the lookup lists it in every state but `removed`."""

    def __init__(self, states: list[str]) -> None:
        self.states = states

    def container_ids(self, service: str, *, all_states: bool = False) -> list[str]:
        return ["llama-1"] if self.states[0] != "removed" and (all_states or self.states[0] == "running") else []

    def container_state(self, container_id: str) -> str:
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]


def http(responses: dict[str, str | None]):
    def get(url: str, timeout: float = 5) -> str | None:
        return responses.get(url.rsplit("/", 1)[1])

    return get


def listing(**states: str) -> str:
    """A GET /models body with one entry per model and its status."""
    return json.dumps({"data": [{"id": name, "status": {"value": value}} for name, value in states.items()]})


class WaitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.clock = 0.0

    def settings(self, **overrides: str) -> env.Settings:
        return env.load(self.scratch.root, self.scratch.environment(LLM_PORT="4208", **overrides))

    def tick(self, seconds: float) -> None:
        self.clock += seconds

    def wait(self, settings, engine, responses, timeout=10) -> str:
        with (
            mock.patch.object(runtime, "http_get", http(responses)),
            mock.patch("builtins.print") as printed,
        ):
            runtime.wait_until_ready(settings, engine, timeout, sleep=self.tick, clock=lambda: self.clock)
        return "\n".join(str(call.args[0]) for call in printed.call_args_list)

    def test_an_exited_container_fails_immediately(self) -> None:
        # Exited before the first poll (a router that fails on its profile
        # file): the container is found in that state, not reported as
        # "not running". A crash loop under a restart policy is `restarting`.
        with self.assertRaisesRegex(TokenCrateError, "container is exited before it was ready"):
            self.wait(self.settings(), FakeEngine(["exited"]), {"models": listing()})
        with self.assertRaisesRegex(TokenCrateError, "container is restarting before it was ready"):
            self.wait(self.settings(), FakeEngine(["restarting"]), {"models": listing()})
        self.assertEqual(self.clock, 0)

    def test_a_removed_container_fails_immediately(self) -> None:
        # `removed` is what Engine.container_state reports when inspect fails;
        # a container gone before the first poll is reported the same way.
        with self.assertRaisesRegex(TokenCrateError, "container is removed before it was ready"):
            self.wait(self.settings(), FakeEngine(["running", "removed"]), {"models": None})
        with self.assertRaisesRegex(TokenCrateError, "container is removed before it was ready"):
            self.wait(self.settings(), FakeEngine(["removed"]), {"models": None})

    def test_healthy_without_a_default_profile_returns(self) -> None:
        output = self.wait(self.settings(LLM_DEFAULT_PROFILE=""), FakeEngine(["running"]), {"models": listing()})
        self.assertIn("TokenCrate is healthy at http://127.0.0.1:4208/", output)

    def test_waits_for_the_default_profile_to_be_loaded(self) -> None:
        output = self.wait(
            self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k"),
            FakeEngine(["running"]),
            {"models": listing(**{"qwen3.8-27b-q4-mtp-2x128k": "loaded", "gpt-oss-20b-2x128k": "unloaded"})},
        )
        self.assertIn(
            "TokenCrate is ready at http://127.0.0.1:4208/ with profile qwen3.8-27b-q4-mtp-2x128k loaded", output
        )

    def test_times_out_while_the_profile_is_loading(self) -> None:
        # The container keeps loading after the refusal; the message says so.
        with self.assertRaisesRegex(TokenCrateError, "did not become ready within 5s; it keeps loading, and status"):
            self.wait(
                self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k"),
                FakeEngine(["running"]),
                {"models": listing(**{"qwen3.8-27b-q4-mtp-2x128k": "loading"})},
                timeout=5,
            )

    def wait_for_judge(self, states: list[str], answers: list[int], timeout=10) -> list[tuple]:
        """The judge wait with one container state and one /health exit
        status (curl -f: 22 for the 503 while loading) per poll."""
        engine = FakeEngine(states)
        engine.name = "podman"
        statuses = iter(answers)
        execs: list[tuple] = []

        def command(*args, **_):
            execs.append(args)
            return mock.Mock(returncode=next(statuses))

        engine.command = command
        runtime.wait_for_judge(engine, timeout, sleep=self.tick, clock=lambda: self.clock)
        return execs

    def test_the_judge_wait_polls_health_in_its_container_until_it_answers(self) -> None:
        execs = self.wait_for_judge(["running"], [7, 22, 22, 0])
        self.assertEqual(len(execs), 4)
        self.assertEqual(
            execs[0], ("exec", "llama-1", "curl", "-sf", "-o", "/dev/null", "http://127.0.0.1:8080/health")
        )
        self.assertEqual(self.clock, 6)

    def test_the_judge_wait_fails_on_a_stopped_judge_or_the_deadline(self) -> None:
        # Too little GPU memory for Kev-4B: the server exits, and the restart
        # policy turns that into `restarting`.
        with self.assertRaisesRegex(
            TokenCrateError,
            "^the judge container is restarting before it was ready. Check its logs: podman logs llama-1, "
            "or set LLM_JUDGE_SERVER=false$",
        ):
            self.wait_for_judge(["running", "restarting"], [22, 22])
        with self.assertRaisesRegex(TokenCrateError, "^the judge container is removed before it was ready"):
            self.wait_for_judge(["removed"], [])
        with self.assertRaisesRegex(TokenCrateError, "^the judge did not become ready within 4s. Check its logs"):
            self.wait_for_judge(["running"], [22] * 10, timeout=4)

    def wait_through(self, settings, bodies: list[str], post=None, *, replace_other=False) -> str:
        """Wait with one GET /models body per poll and a stubbed POST."""
        answers = iter(bodies)
        with (
            mock.patch.object(runtime, "http_get", lambda url, timeout=5: next(answers)),
            mock.patch.object(runtime, "http_post", post or mock.Mock()),
            mock.patch("builtins.print") as printed,
        ):
            runtime.wait_until_ready(
                settings,
                FakeEngine(["running"]),
                10,
                replace_other=replace_other,
                sleep=self.tick,
                clock=lambda: self.clock,
            )
        return "\n".join(str(call.args[0]) for call in printed.call_args_list)

    def test_a_profile_whose_server_exited_fails_immediately(self) -> None:
        # `loading` then `unloaded` is the router's report of a model server
        # that exited; a profile the router does not list was never rendered.
        settings = self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k")
        with self.assertRaisesRegex(TokenCrateError, "profile qwen3.8-27b-q4-mtp-2x128k is unloaded instead of loaded"):
            self.wait_through(
                settings,
                [
                    listing(**{"qwen3.8-27b-q4-mtp-2x128k": "loading"}),
                    listing(**{"qwen3.8-27b-q4-mtp-2x128k": "unloaded"}),
                ],
            )
        with self.assertRaisesRegex(
            TokenCrateError, "profile qwen3.8-27b-q4-mtp-2x128k is not listed instead of loaded"
        ):
            self.wait(settings, FakeEngine(["running"]), {"models": listing()})

    def test_a_kept_container_with_another_profile_loaded_is_reported_as_running(self) -> None:
        # Compose keeps a running container; after a swap the default profile
        # is `unloaded` while another holds the slot, and the router loads
        # the default on its first request. A sleeping profile counts as loaded.
        settings = self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k")
        output = self.wait_through(
            settings, [listing(**{"qwen3.8-27b-q4-mtp-2x128k": "unloaded", "gpt-oss-20b-2x128k": "loaded"})]
        )
        self.assertIn(
            "with profile gpt-oss-20b-2x128k loaded; profile qwen3.8-27b-q4-mtp-2x128k loads on its first request",
            output,
        )
        output = self.wait_through(settings, [listing(**{"qwen3.8-27b-q4-mtp-2x128k": "sleeping"})])
        self.assertIn("with profile qwen3.8-27b-q4-mtp-2x128k loaded", output)

    def test_with_the_judge_another_loaded_profile_gives_way_to_the_default(self) -> None:
        # Doctor judged the card against the default beside the judge, so
        # a larger profile the kept container holds would leave the judge no
        # room: the load request swaps it for the default.
        settings = self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-160k")
        post = mock.Mock(return_value="")
        states = [
            listing(**{"qwen3.8-27b-q4-mtp-160k": "unloaded", "qwen3.8-27b-q6-mtp-96k": "loaded"}),
            listing(**{"qwen3.8-27b-q4-mtp-160k": "loading", "qwen3.8-27b-q6-mtp-96k": "unloaded"}),
            listing(**{"qwen3.8-27b-q4-mtp-160k": "loaded", "qwen3.8-27b-q6-mtp-96k": "unloaded"}),
        ]
        output = self.wait_through(settings, states, post, replace_other=True)
        post.assert_called_once_with(
            "http://127.0.0.1:4208/models/load", {"model": "qwen3.8-27b-q4-mtp-160k"}, timeout=10
        )
        self.assertIn(
            "Unloading profile qwen3.8-27b-q6-mtp-96k and loading profile qwen3.8-27b-q4-mtp-160k, "
            "since doctor checked room for the judge beside the default profile only",
            output,
        )
        self.assertIn("ready at http://127.0.0.1:4208/ with profile qwen3.8-27b-q4-mtp-160k loaded", output)
        self.assertNotIn("loads on its first request", output)
        # A swap the router refuses fails before the judge starts.
        with self.assertRaisesRegex(TokenCrateError, r"refused: HTTP 500"):
            self.wait_through(settings, states[:1] * 2, mock.Mock(return_value="HTTP 500"), replace_other=True)

    def test_a_kept_container_with_nothing_loaded_is_asked_to_load_the_profile(self) -> None:
        # Nothing loaded and nothing loading: an earlier load failed, so `up`
        # asks the router once and then judges the load it started.
        settings = self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k")
        post = mock.Mock(return_value="")
        states = [listing(**{"qwen3.8-27b-q4-mtp-2x128k": value}) for value in ("unloaded", "loading", "loaded")]
        output = self.wait_through(settings, states, post)
        # The request returns once the router has started the load, after
        # unloading another profile, so it may take as long as the wait.
        post.assert_called_once_with(
            "http://127.0.0.1:4208/models/load", {"model": "qwen3.8-27b-q4-mtp-2x128k"}, timeout=10
        )
        self.assertIn("with profile qwen3.8-27b-q4-mtp-2x128k loaded", output)
        # The router answers the load request before its model server is
        # spawned, so the listing may still read unloaded for a few polls;
        # a load that never begins within that grace has failed.
        unloaded = listing(**{"qwen3.8-27b-q4-mtp-2x128k": "unloaded"})
        post = mock.Mock(return_value="")
        output = self.wait_through(settings, [unloaded] * (runtime.LOAD_GRACE_POLLS + 1) + states[1:], post)
        post.assert_called_once()
        self.assertIn("with profile qwen3.8-27b-q4-mtp-2x128k loaded", output)
        with self.assertRaisesRegex(TokenCrateError, "is unloaded instead of loaded"):
            self.wait_through(settings, [unloaded] * (runtime.LOAD_GRACE_POLLS + 2))
        # A refused load says so, on the next poll: the state alone cannot
        # tell a rejected request from one the router accepted and then failed.
        refusing = mock.Mock(return_value="HTTP 500")
        with self.assertRaisesRegex(TokenCrateError, r"refused: HTTP 500"):
            self.wait_through(settings, [unloaded, unloaded], refusing)

    def test_model_listing_is_parsed_as_json(self) -> None:
        with mock.patch.object(runtime, "http_get", http({"models": "not json"})):
            self.assertIsNone(runtime.model_states(self.settings()))
        with mock.patch.object(runtime, "http_get", http({"models": json.dumps({"data": []})})):
            self.assertEqual(runtime.model_states(self.settings()), {})
        with mock.patch.object(runtime, "http_get", http({"models": listing(a="loaded", b="unloaded")})):
            self.assertEqual(runtime.model_states(self.settings()), {"a": "loaded", "b": "unloaded"})


class InitAndListingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def settings(self, **overrides: str) -> env.Settings:
        return env.load(self.scratch.root, self.scratch.environment(LLM_PORT="4208", **overrides))

    def test_init_creates_a_private_env_from_the_example(self) -> None:
        settings = self.settings()
        with mock.patch("builtins.print"):
            runtime.init_project(settings)
        env_file = self.scratch.root / ".env"
        # Comments only: every default stays in .env.example, so a line is
        # copied only to change it and nothing is frozen at its old default.
        self.assertEqual(env_file.read_text(), runtime.ENV_HEADER)
        self.assertEqual(env.parse_env_file(env_file), {})
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        # Every storage entry init owns, and the two agent homes below the
        # agents directory.
        root = self.scratch.root
        for path in (
            settings.weights_dir,
            settings.agents_dir / "pi",
            settings.agents_dir / "omp",
            settings.skills_dir,
            settings.local_skills_dir,
            root / "reports",
            root / "data" / "dashboard" / "victoria",
            settings.agents_dir / "hindsight",
        ):
            self.assertTrue(path.is_dir(), path)
        env_file.chmod(0o644)
        with mock.patch("builtins.print"):
            runtime.init_project(settings)
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

    def test_status_prints_one_line_per_model(self) -> None:
        settings = self.settings()
        engine = mock.MagicMock()
        engine.llama_container_ids.return_value = ["llama-1"]
        with (
            mock.patch.object(runtime, "http_get", http({"models": listing(a="loaded", b="unloaded")})),
            mock.patch("builtins.print") as printed,
        ):
            runtime.print_containers(settings, engine)
            runtime.print_models(settings, engine)
        engine.command.assert_called_once_with("ps", "--all", "--filter", "label=com.docker.compose.project=tokencrate")
        output = "\n".join(str(call.args[0]) if call.args else "" for call in printed.call_args_list)
        self.assertIn("Models (GET /models):\n  a: loaded\n  b: unloaded", output)

    def test_up_removes_a_stopped_model_service_before_compose_starts_it(self) -> None:
        # podman-compose would remove it with a changed forwarder and then
        # fail to start it.
        engine = Engine("podman", self.settings())
        engine.container_ids = mock.Mock(
            side_effect=lambda service, all_states=False: ["b", "a"] if all_states else ["b"]
        )
        engine.remove_containers = mock.Mock()
        runtime.remove_stopped(engine, "llama")
        engine.remove_containers.assert_called_once_with([{"Id": "a"}])
        engine.container_ids.side_effect = lambda service, all_states=False: ["b"]
        runtime.remove_stopped(engine, "judge")
        engine.remove_containers.assert_called_with([])

    def test_shutdown_removes_terminal_legacy_and_current_ui_containers_before_networks(self) -> None:
        engine = Engine("docker", self.settings())
        names = ["llama-forward", "llama", "terminal-one-off", "agent-ui", "ui-forward", "current-ui"]
        # llama requires its forwarder (podman-compose's --requires), so it goes first.
        listed = [{"Id": name, "Dependencies": ["llama-forward"] if name == "llama" else None} for name in names]
        engine.containers = mock.Mock(return_value=listed)
        engine.command = mock.Mock(return_value=mock.Mock(returncode=0, stdout="network-id\n"))
        runtime.stop_stack(engine)
        calls = [call.args for call in engine.command.call_args_list]
        removed = [*names[1:], names[0]]
        self.assertEqual(calls[:12], [(action, name) for name in removed for action in ("stop", "rm")])
        self.assertEqual(calls[-1], ("network", "rm", "network-id"))
        engine.command.reset_mock()
        engine.containers.return_value = []
        engine.command.return_value.stdout = ""
        runtime.stop_stack(engine)
        self.assertEqual(len(engine.command.call_args_list), 1)

    def test_shutdown_waits_for_the_compose_up_but_not_for_the_build(self) -> None:
        # The lock covers the Compose `up` and the stack record; a `down`
        # during the image build goes first (the build is content-addressed
        # and may take long), one during `up` waits for it.
        settings = self.settings(LLM_DEFAULT_PROFILE="")
        engine = Engine("docker", settings)
        engine.containers = mock.Mock(return_value=[])
        engine.command = mock.Mock(return_value=mock.Mock(stdout=""))
        building, finish_build, starting, finish_start = (threading.Event() for _ in range(4))
        trace = []

        def compose(*args, **kwargs):
            trace.append(args[0])
            step, release = (building, finish_build) if args[0] == "build" else (starting, finish_start)
            step.set()
            if not release.wait(5):
                raise AssertionError(f"{args[0]} was not released")

        def stop():
            runtime.stop_stack(engine)
            trace.append("down")

        engine.compose = compose
        with (
            mock.patch.object(engine, "require_port"),
            mock.patch.object(runtime, "render", return_value=[]),
            mock.patch.object(runtime, "config_digest", return_value="digest"),
            mock.patch.object(runtime, "wait_until_ready"),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            start = pool.submit(runtime.start_stack, settings, engine, None, 1)
            self.assertTrue(building.wait(2))
            pool.submit(stop).result(timeout=3)
            finish_build.set()
            self.assertTrue(starting.wait(2))
            # The wait notice is the one observable sign that `down` is
            # blocked on the lock; releasing `up` any earlier would let
            # `down` acquire the lock without contention on a slow run.
            waiting = threading.Event()
            with mock.patch("tokencrate.engine.warn", side_effect=lambda *_: waiting.set()) as warn:
                shutdown = pool.submit(stop)
                try:
                    self.assertTrue(waiting.wait(2))
                    self.assertFalse(shutdown.done())
                finally:
                    finish_start.set()
                start.result(timeout=3)
                shutdown.result(timeout=3)
            warn.assert_called_once_with(f"waiting for `up` (pid {os.getpid()}) to finish")
        self.assertEqual(trace, ["build", "down", "up", "down"])
        self.assertFalse(engine.stack_record.exists())

    def test_up_records_the_engine_and_down_forgets_it(self) -> None:
        settings = self.settings(LLM_DEFAULT_PROFILE="")
        engine = Engine("docker", settings)
        engine.containers = mock.Mock(return_value=[])
        engine.command = mock.Mock(return_value=mock.Mock(stdout=""))
        engine.compose = mock.Mock()
        with (
            mock.patch.object(engine, "require_port"),
            mock.patch.object(runtime, "render", return_value=[]),
            mock.patch.object(runtime, "config_digest", return_value="digest"),
            mock.patch.object(runtime, "wait_until_ready"),
        ):
            runtime.start_stack(settings, engine, None, 1)
        self.assertEqual(json.loads(engine.stack_record.read_text()), {"engine": "docker", "project": "tokencrate"})
        runtime.stop_stack(engine)
        self.assertFalse(engine.stack_record.exists())

    def test_up_builds_the_judges_image_only_for_a_judge_on_another_device(self) -> None:
        # On the model's device the judge runs the image llama's build made.
        configuration = mock.Mock(weights_catalog={runtime.JUDGE_WEIGHTS: mock.Mock(files=[])})
        loadable = mock.Mock(loadable=True)
        loadable.profile.name = "x"
        llama = (("build", "llama"), {"model_overlays": True})
        both = (("build", "llama", "judge"), {"compose_profiles": ("judge",), "model_overlays": True})
        for judge, built in (
            ({"LLM_JUDGE_SERVER": "false"}, llama),
            ({"LLM_JUDGE_SERVER": "true", "LLM_JUDGE_DEVICE": "nvidia"}, llama),
            ({"LLM_JUDGE_SERVER": "true"}, both),
        ):
            with self.subTest(**judge):
                settings = self.settings(LLM_DEFAULT_PROFILE="x", **judge)
                engine = Engine("docker", settings)
                engine.compose = mock.Mock()
                with (
                    mock.patch.object(engine, "require_port"),
                    mock.patch.object(engine, "record_stack"),
                    mock.patch.object(runtime.profiles, "missing_files", return_value=[]),
                    mock.patch.object(runtime, "render", return_value=[loadable]),
                    mock.patch.object(runtime, "config_digest", return_value="digest"),
                    mock.patch.object(runtime, "wait_until_ready"),
                    mock.patch.object(runtime, "wait_for_judge"),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    runtime.start_stack(settings, engine, configuration, 1)
                args, kwargs = engine.compose.call_args_list[0]
                self.assertEqual(
                    (args, {key: value for key, value in kwargs.items() if key != "TOKENCRATE_CONFIG_SHA256"}), built
                )

    def test_the_memory_server_follows_the_model_and_needs_the_default_profile(self) -> None:
        settings = self.settings(LLM_DEFAULT_PROFILE="", LLM_MEMORY_SERVER="true")
        engine = Engine("docker", settings)
        engine.compose = mock.Mock()
        with (
            mock.patch.object(engine, "require_port"),
            self.assertRaisesRegex(TokenCrateError, "^LLM_MEMORY_SERVER needs LLM_DEFAULT_PROFILE"),
        ):
            runtime.start_stack(settings, engine, None, 1)
        engine.compose.assert_not_called()
        settings = self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_MEMORY_SERVER="true")
        engine = Engine("docker", settings)
        engine.command = mock.Mock(return_value=mock.Mock(stdout=""))
        engine.compose = mock.Mock()
        loadable = mock.Mock(loadable=True)
        loadable.profile.name = "qwen3.8-27b-q4-mtp-2x128k"
        with (
            mock.patch.object(engine, "require_port"),
            mock.patch.object(runtime, "render", return_value=[loadable]),
            mock.patch.object(runtime, "config_digest", return_value="digest"),
            mock.patch.object(runtime, "wait_until_ready"),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            runtime.start_stack(settings, engine, None, 1)
        self.assertEqual(
            engine.compose.call_args_list[-1],
            mock.call("up", "--no-build", "--detach", "hindsight", compose_profiles=("memory",)),
        )
        self.assertIn(f"{settings.agents_dir}/hindsight", out.getvalue())

    def test_the_judge_service_needs_the_default_profile_and_its_model_files_and_follows_the_model(self) -> None:
        weights = models.catalog(SOURCE_ROOT / "config")[runtime.JUDGE_WEIGHTS]
        configuration = mock.Mock(weights_catalog={runtime.JUDGE_WEIGHTS: weights})
        settings = self.settings(LLM_DEFAULT_PROFILE="", LLM_JUDGE_SERVER="true", LLM_JUDGE_DEVICE="nvidia")
        engine = Engine("docker", settings)
        engine.compose = mock.Mock()
        with (
            mock.patch.object(engine, "require_port"),
            self.assertRaisesRegex(TokenCrateError, "^LLM_JUDGE_SERVER needs LLM_DEFAULT_PROFILE"),
        ):
            runtime.start_stack(settings, engine, configuration, 1)
        engine.compose.assert_not_called()
        settings = self.settings(
            LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-160k", LLM_JUDGE_SERVER="true", LLM_JUDGE_DEVICE="nvidia"
        )
        settings.weights_dir.mkdir(parents=True, exist_ok=True)
        engine = Engine("docker", settings)
        engine.command = mock.Mock(return_value=mock.Mock(stdout=""))
        engine.compose = mock.Mock()
        with (
            mock.patch.object(engine, "require_port"),
            self.assertRaisesRegex(
                TokenCrateError,
                "^LLM_JUDGE_SERVER needs the weights kev-4b-q4-k-m "
                r"\(run: bash bin/tokencrate weights fetch kev-4b-q4-k-m, or set LLM_JUDGE_SERVER=false\)$",
            ),
        ):
            runtime.start_stack(settings, engine, configuration, 1)
        engine.compose.assert_not_called()
        main_file = settings.weights_dir / weights.main.destination
        main_file.parent.mkdir(parents=True)
        main_file.touch()
        trace: list[str] = []
        engine.compose = mock.Mock(side_effect=lambda *args, **_: trace.append(args[-1]))
        loadable = mock.Mock(loadable=True)
        loadable.profile.name = "qwen3.8-27b-q4-mtp-160k"
        with (
            mock.patch.object(engine, "require_port"),
            mock.patch.object(runtime, "render", return_value=[loadable]),
            mock.patch.object(runtime, "config_digest", return_value="digest"),
            mock.patch.object(runtime, "wait_until_ready", side_effect=lambda *_, **__: trace.append("ready")) as ready,
            mock.patch.object(runtime, "wait_for_judge", side_effect=lambda *_: trace.append("judge ready")),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            runtime.start_stack(settings, engine, configuration, 1)
        # On the model's device the judge runs the image llama's build made.
        self.assertEqual(trace, ["llama", "llama", "ready", "judge", "judge ready"])
        # Doctor checked room for the judge beside the default only, so the
        # wait swaps another loaded profile for it before the judge starts.
        self.assertEqual(ready.call_args.kwargs, {"replace_other": True})
        self.assertEqual(
            engine.compose.call_args_list[-1],
            mock.call("up", "--no-build", "--detach", "judge", compose_profiles=("judge",), model_overlays=True),
        )
        self.assertIn("Judge service ready for the judge feature", out.getvalue())
        # The judge on the CPU, its default device, takes nothing of the card:
        # an empty default is allowed, and a profile the router holds stays loaded.
        settings = self.settings(LLM_DEFAULT_PROFILE="", LLM_JUDGE_SERVER="true")
        settings.weights_dir.mkdir(parents=True, exist_ok=True)
        engine = Engine("docker", settings)
        engine.command = mock.Mock(return_value=mock.Mock(stdout=""))
        engine.compose = mock.Mock()
        with (
            mock.patch.object(engine, "require_port"),
            mock.patch.object(runtime.profiles, "missing_files", return_value=[]),
            mock.patch.object(runtime, "render", return_value=[]),
            mock.patch.object(runtime, "config_digest", return_value="digest"),
            mock.patch.object(runtime, "wait_until_ready") as ready,
            mock.patch.object(runtime, "wait_for_judge"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            runtime.start_stack(settings, engine, configuration, 1)
        self.assertEqual(ready.call_args.kwargs, {"replace_other": False})
        self.assertEqual(engine.compose.call_args_list[0].args, ("build", "llama", "judge"))

    def test_a_judge_in_the_model_servers_system_memory_needs_the_default_profile(self) -> None:
        # Both on cpu, or cpu beside an integrated AMD GPU: doctor counts the
        # judge in system memory beside the default profile only. A discrete
        # card beside cpu shares no pool.
        integrated = mock.Mock(integrated=True)
        for llama, judge, memory, shared in (
            ("cpu", "cpu", None, True),
            ("amd", "cpu", integrated, True),
            ("cpu", "amd", integrated, True),
            ("cpu", "amd", mock.Mock(integrated=False), False),
            ("cpu", "amd", None, False),
            ("nvidia", "cpu", None, False),
        ):
            with self.subTest(llama=llama, judge=judge, memory=memory):
                settings = self.settings(LLM_JUDGE_SERVER="true", LLM_DEVICE=llama, LLM_JUDGE_DEVICE=judge)
                with (
                    mock.patch.object(
                        runtime.devices, "vendor_render_node", return_value="/dev/dri/renderD128"
                    ) as node,
                    mock.patch.object(runtime.devices, "amd_memory", return_value=memory),
                ):
                    self.assertIs(runtime.shares_memory(settings), shared)
                    # Only the GPU is swapped to the default before the judge starts.
                    self.assertIs(runtime.shares_card(settings), False)
                if "amd" in (llama, judge):
                    key = "LLM_DEVICE" if llama == "amd" else "LLM_JUDGE_DEVICE"
                    self.assertEqual(node.call_args.args[:2], ("amd", f"{key}=amd"))
        settings = self.settings(LLM_DEFAULT_PROFILE="", LLM_JUDGE_SERVER="true", LLM_DEVICE="cpu")
        engine = Engine("docker", settings)
        engine.compose = mock.Mock()
        with (
            mock.patch.object(engine, "require_port"),
            self.assertRaisesRegex(TokenCrateError, "^LLM_JUDGE_SERVER needs LLM_DEFAULT_PROFILE"),
        ):
            runtime.start_stack(settings, engine, None, 1)
        engine.compose.assert_not_called()
        self.assertIs(runtime.shares_memory(self.settings(LLM_DEVICE="cpu")), False)


class StaleLlamaEntryTests(unittest.TestCase):
    """After `up`, sessions and UIs whose hosts entry holds another address
    than llama-forward's on the default network are named in a warning."""

    def test_sessions_with_the_old_address_are_named(self) -> None:
        scratch = Scratch()
        self.addCleanup(scratch.close)
        engine = Engine("podman", env.load(scratch.root, scratch.environment()))

        def container(name: str, *hosts: str, labels: dict | None = None, address: str = "") -> dict:
            networks = {"tokencrate_session-x": {"IPAddress": address}} if address else {}
            return {
                "Name": name,
                "Config": {"Labels": labels or {}},
                "HostConfig": {"ExtraHosts": list(hosts)},
                "NetworkSettings": {"Networks": networks},
            }

        def proxy(name: str, relays_to: str, address: str) -> dict:
            labels = {"com.docker.compose.service": "session-proxy", runtime.LLAMA_ADDRESS_LABEL: relays_to}
            return container(name, labels=labels, address=address)

        running = [
            container("tokencrate-llama-1"),
            container("tokencrate-agent-pi-run-1", "llama:10.89.0.5"),
            container("/tokencrate-ui-pi-web", "llama=10.89.0.5"),
            proxy("tokencrate-proxy-agent-a", "10.89.0.5", "10.90.0.2"),
            container("tokencrate-agent-pi-run-2", "llama:10.89.0.9"),
            container("tokencrate-agent-pi-run-3"),
            container("tokencrate-agent-omp-run-1", "llamas:10.89.0.5"),
            # A session on a relay holds the relay's address; an offline
            # relay names the server, so its label is empty.
            container("tokencrate-agent-b", "llama:10.90.1.2"),
            proxy("tokencrate-proxy-agent-b", "", "10.90.1.2"),
        ]
        with (
            mock.patch.object(engine, "running_llama_id", return_value="llama-1"),
            mock.patch.object(engine, "container_ids", return_value=["llama-forward-1"]) as ids,
            mock.patch.object(engine, "network_address", return_value="10.89.0.9") as address,
            mock.patch.object(engine, "containers", return_value=running),
            mock.patch.object(runtime, "warn") as warn,
        ):
            runtime.warn_about_stale_llama_entries(engine)
            ids.assert_called_once_with("llama-forward")
            address.assert_called_once_with("llama-forward-1", "default")
            (message,), _ = warn.call_args
            self.assertIn("llama is at 10.89.0.9 (llama-forward) now", message)
            self.assertIn(
                ": tokencrate-agent-pi-run-1, tokencrate-proxy-agent-a, tokencrate-ui-pi-web; end each and start it",
                message,
            )
            warn.reset_mock()
            running[1:4] = []
            runtime.warn_about_stale_llama_entries(engine)
            warn.assert_not_called()


class IsolatedNetworkTests(unittest.TestCase):
    """The per-bridge forwarding check of rootless Podman, against the fake
    engine; the Docker gateway check is covered by the CLI tests."""

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def engine(self, **overrides: str) -> Engine:
        return engines.detect(env.load(self.scratch.root, self.scratch.environment(**overrides)))

    BRIDGED = json.dumps(
        {
            "subnets": [{"subnet": "10.89.0.0/24", "gateway": "10.89.0.1"}],
            "internal": True,
            "network_interface": "podman1",
            "labels": {"com.docker.compose.project": "tokencrate"},
        }
    )

    def test_a_forwarding_bridge_is_refused_with_the_recreate_remedy(self) -> None:
        with self.assertRaisesRegex(
            TokenCrateError,
            "the agents network's bridge podman1 forwards IPv4 traffic, so a session on another network "
            "can reach it. Run: bash bin/tokencrate down, then up",
        ):
            runtime.require_isolated_networks(
                self.engine(CONTAINER_ENGINE="podman", FAKE_ENGINE_NETWORK=self.BRIDGED, FAKE_ENGINE_FORWARDING="1")
            )

    def test_without_the_model_server_the_remedies_name_no_up(self) -> None:
        # `up` is refused with LLM_MODEL_SERVER=false; the start recreates the network.
        foreign = json.dumps({"subnets": [], "internal": True})
        for network, remedy in (
            (self.BRIDGED, "Run: bash bin/tokencrate down, then start the session again"),
            (foreign, r"network rm tokencrate_agents\), then start the session again"),
        ):
            with self.subTest(remedy=remedy), self.assertRaisesRegex(TokenCrateError, remedy):
                runtime.require_isolated_networks(
                    self.engine(
                        CONTAINER_ENGINE="podman",
                        LLM_MODEL_SERVER="false",
                        FAKE_ENGINE_NETWORK=network,
                        FAKE_ENGINE_FORWARDING="1",
                    )
                )

    def test_every_internal_network_is_checked(self) -> None:
        engine = mock.MagicMock()
        engine.network_document.return_value = None
        runtime.require_isolated_networks(engine)
        asked = [call.args[0] for call in engine.network_document.call_args_list]
        self.assertEqual(sorted(asked), ["agents", "dashboard", "filtered", "memory", "model", "ui"])

    def test_a_bridge_with_forwarding_off_passes_silently(self) -> None:
        with mock.patch.object(runtime, "warn") as warn:
            runtime.require_isolated_networks(
                self.engine(CONTAINER_ENGINE="podman", FAKE_ENGINE_NETWORK=self.BRIDGED, FAKE_ENGINE_FORWARDING="0")
            )
            # No bridge exists until a container uses the network: nothing to judge.
            runtime.require_isolated_networks(
                self.engine(
                    CONTAINER_ENGINE="podman", FAKE_ENGINE_NETWORK=self.BRIDGED, FAKE_ENGINE_FORWARDING="missing"
                )
            )
            # The fake's Podman document names no interface; Docker is not asked.
            runtime.require_isolated_networks(self.engine(CONTAINER_ENGINE="podman", FAKE_ENGINE_FORWARDING="1"))
            runtime.require_isolated_networks(self.engine(CONTAINER_ENGINE="docker", FAKE_ENGINE_FORWARDING="1"))
        warn.assert_not_called()

    def test_a_flag_that_cannot_be_read_warns_and_does_not_refuse(self) -> None:
        with mock.patch.object(runtime, "warn") as warn:
            runtime.require_isolated_networks(
                self.engine(
                    CONTAINER_ENGINE="podman",
                    FAKE_ENGINE_NETWORK_AGENTS=self.BRIDGED,
                    FAKE_ENGINE_NETWORK_UI="missing",
                    FAKE_ENGINE_NETWORK_DASHBOARD="missing",
                    FAKE_ENGINE_FORWARDING="fail",
                )
            )
        warn.assert_called_once_with(
            "could not read the forwarding flag of the agents network's bridge podman1: Error: cannot join the "
            "rootless network namespace"
        )


class DashboardStartTests(unittest.TestCase):
    """The dashboard services's services are started by name, and the GPU
    exporter's profile follows the llama service's device (the CLI test
    covers the CPU path through the fake engine; the doctor refuses a GPU
    `up` there)."""

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def start(self, **devices: str) -> list[tuple]:
        calls: list[tuple] = []
        settings = env.load(self.scratch.root, self.scratch.environment(LLM_DASHBOARD="true", **devices))
        engine = type("Engine", (), {"compose": lambda self, *args, **kwargs: calls.append((args, kwargs))})()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            runtime.start_dashboard(settings, engine)
        # The samples directory is init's (the storage map), not the start's.
        self.assertFalse((self.scratch.root / "data" / "dashboard" / "victoria").exists())
        self.assertIn("Dashboard at http://127.0.0.1:4211/", out.getvalue())
        return calls

    def test_the_gpu_exporter_follows_the_llama_services_device(self) -> None:
        plain = [
            (
                ("up", "--no-build", "--detach", "llama-exporter", "victoriametrics", "grafana"),
                {"compose_profiles": ("dashboard",), "model_overlays": True},
            )
        ]
        # The exporter reads the CDI device of compose/llama-cuda.yaml.
        self.assertEqual(self.start(LLM_DEVICE="amd"), plain)
        self.assertEqual(self.start(LLM_DEVICE="cpu", LLM_JUDGE_DEVICE="nvidia", LLM_JUDGE_SERVER="true"), plain)
        self.assertEqual(
            self.start(LLM_DEVICE="cpu"),
            [
                (
                    ("up", "--no-build", "--detach", "llama-exporter", "victoriametrics", "grafana"),
                    {"compose_profiles": ("dashboard",), "model_overlays": True},
                )
            ],
        )
        self.assertEqual(
            self.start(LLM_DEVICE="nvidia"),
            [
                (
                    ("up", "--no-build", "--detach", "llama-exporter", "victoriametrics", "grafana", "gpu-exporter"),
                    {"compose_profiles": ("dashboard", "dashboard-gpu"), "model_overlays": True},
                )
            ],
        )


if __name__ == "__main__":
    unittest.main()
