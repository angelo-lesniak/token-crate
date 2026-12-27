"""The model services: the readiness wait of `up`, with the engine and HTTP
stubbed; `init`; and what `up` and `down` do to a fake engine."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import stat
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from tests.fake_engine import FakeEngine
from tests.support import SOURCE_ROOT, Scratch
from tokencrate import TokenCrateError, env, legacy, models, runtime
from tokencrate.containers import ROLE_LABEL
from tokencrate.engine import Engine, label, recorded_engine, state_of

NAMES = ("tokencrate-llama", "tokencrate-llama-publish")


class Polled:
    """An engine whose containers have the next of `states` per question (the
    last one repeats)."""

    name = "podman"

    def __init__(self, *states: str) -> None:
        self.states = list(states)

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
            runtime.wait_until_ready(settings, engine, NAMES, timeout, sleep=self.tick, clock=lambda: self.clock)
        return "\n".join(str(call.args[0]) for call in printed.call_args_list)

    def test_an_exited_container_fails_immediately(self) -> None:
        # A router that fails on its profile file. A crash loop under a
        # restart policy is `restarting`.
        with self.assertRaisesRegex(TokenCrateError, "the container tokencrate-llama is exited before it was ready"):
            self.wait(self.settings(), Polled("exited"), {"models": listing()})
        with self.assertRaisesRegex(TokenCrateError, "the container tokencrate-llama is restarting before"):
            self.wait(self.settings(), Polled("restarting"), {"models": listing()})
        self.assertEqual(self.clock, 0)

    def test_a_removed_container_fails_immediately(self) -> None:
        # `removed` is what Engine.container_state reports for an unknown one.
        with self.assertRaisesRegex(TokenCrateError, "the container tokencrate-llama is removed before it was ready"):
            self.wait(self.settings(), Polled("running", "running", "removed"), {"models": None})
        with self.assertRaisesRegex(TokenCrateError, "the container tokencrate-llama is removed before it was ready"):
            self.wait(self.settings(), Polled("removed"), {"models": None})

    def test_a_publisher_that_exited_fails_too(self) -> None:
        with self.assertRaisesRegex(TokenCrateError, "the container tokencrate-llama-publish is exited"):
            self.wait(self.settings(), Polled("running", "exited"), {"models": None})

    def test_healthy_without_a_default_profile_returns(self) -> None:
        output = self.wait(self.settings(LLM_DEFAULT_PROFILE=""), Polled("running"), {"models": listing()})
        self.assertIn("TokenCrate is healthy at http://127.0.0.1:4208/", output)

    def test_waits_for_the_default_profile_to_be_loaded(self) -> None:
        output = self.wait(
            self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k"),
            Polled("running"),
            {"models": listing(**{"qwen3.8-27b-q4-mtp-2x128k": "loaded", "gpt-oss-20b-2x128k": "unloaded"})},
        )
        self.assertIn(
            "TokenCrate is ready at http://127.0.0.1:4208/ with profile qwen3.8-27b-q4-mtp-2x128k loaded", output
        )

    def test_times_out_while_the_profile_is_loading(self) -> None:
        # The container keeps loading after the refusal; the message says so.
        with self.assertRaisesRegex(TokenCrateError, "did not become ready within 5s. A model that still loads"):
            self.wait(
                self.settings(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k"),
                Polled("running"),
                {"models": listing(**{"qwen3.8-27b-q4-mtp-2x128k": "loading"})},
                timeout=5,
            )

    def wait_for_judge(self, states: list[str], answers: list[int], timeout=10) -> list[tuple]:
        """The judge wait with one container state and one /health exit
        status (curl -f: 22 for the 503 while loading) per poll."""
        engine = Polled(*states)
        statuses = iter(answers)
        execs: list[tuple] = []

        def command(*args, **_):
            execs.append(args)
            return mock.Mock(returncode=next(statuses))

        engine.command = command
        runtime.wait_for_judge(engine, "tokencrate-judge", timeout, sleep=self.tick, clock=lambda: self.clock)
        return execs

    def test_the_judge_wait_polls_health_in_its_container_until_it_answers(self) -> None:
        execs = self.wait_for_judge(["running"], [7, 22, 22, 0])
        self.assertEqual(len(execs), 4)
        self.assertEqual(
            execs[0], ("exec", "tokencrate-judge", "curl", "-sfo", "/dev/null", "http://127.0.0.1:8080/health")
        )
        self.assertEqual(self.clock, 6)

    def test_the_judge_wait_fails_on_a_stopped_judge_or_the_deadline(self) -> None:
        # Too little GPU memory for the judge: the server exits, and the restart
        # policy turns that into `restarting`.
        with self.assertRaisesRegex(
            TokenCrateError,
            "^the container tokencrate-judge is restarting before it was ready. "
            "Check its logs: podman logs tokencrate-judge, "
            "or set LLM_JUDGE_SERVER=false$",
        ):
            self.wait_for_judge(["running", "restarting"], [22, 22])
        with self.assertRaisesRegex(TokenCrateError, "^the container tokencrate-judge is removed before it was ready"):
            self.wait_for_judge(["removed"], [])
        with self.assertRaisesRegex(TokenCrateError, "^tokencrate-judge did not become ready within 4s. Check its"):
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
                Polled("running"),
                NAMES,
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
            self.wait(settings, Polled("running"), {"models": listing()})

    def test_a_kept_container_with_another_profile_loaded_is_reported_as_running(self) -> None:
        # `up` keeps an unchanged container; after a swap the default profile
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
        with mock.patch("builtins.print") as said:
            runtime.init_project(settings)
        self.assertIn("copy its line from .env.example into .env", said.call_args.args[0])
        env_file = self.scratch.root / ".env"
        # Comments only: every default stays in .env.example, so a line is
        # copied only to change it and nothing is frozen at its old default.
        self.assertEqual(env_file.read_text(), runtime.ENV_HEADER)
        self.assertEqual(env.parse_env_file(env_file), {})
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        # Every storage entry init owns, and pi's homes below the agents
        # directory.
        root = self.scratch.root
        for path in (
            settings.weights_dir,
            settings.agents_dir / "pi",
            settings.skills_dir,
            settings.local_skills_dir,
            root / "reports",
        ):
            self.assertTrue(path.is_dir(), path)
        env_file.chmod(0o644)
        with mock.patch("builtins.print"):
            runtime.init_project(settings)
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)

    def test_the_metrics_directory_is_private_real_and_outside_every_mounted_directory(self) -> None:
        settings = self.settings()
        path = runtime.prepare_metrics_directory(settings)
        self.assertEqual(path, Path(os.path.realpath(self.scratch.root)) / "data" / "metrics")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700)
        self.assertEqual(path.stat().st_uid, os.getuid())
        runtime.prepare_metrics_directory(settings)
        path.rmdir()
        elsewhere = self.scratch.root / "elsewhere"
        elsewhere.mkdir()
        path.symlink_to(elsewhere)
        with self.assertRaisesRegex(TokenCrateError, "not a link"):
            runtime.prepare_metrics_directory(settings)
        path.unlink()
        # A weights directory that holds data/ would mount it into llama
        # read-only and into the downloads; an agents directory, into agents.
        for key in ("LLM_WEIGHTS_DIR", "LLM_AGENTS_DIR"):
            with self.subTest(key=key), self.assertRaisesRegex(TokenCrateError, f"set {key} elsewhere"):
                runtime.prepare_metrics_directory(self.settings(**{key: str(self.scratch.root / "data")}))
            self.assertFalse(path.exists())

    def test_a_data_link_must_not_lead_the_metrics_directory_where_agents_mount_projects(self) -> None:
        data = self.scratch.root / "data"
        roots = self.scratch.tmp / "roots"
        outside = self.scratch.tmp / "outside"
        for target in (self.scratch.home / "src" / "data", roots / "data", outside):
            target.mkdir(parents=True)
        cases = (
            (self.scratch.home / "src" / "data", {}, str(self.scratch.home)),
            (roots / "data", {"LLM_PROJECT_ROOTS": f"relative:{roots}"}, str(roots)),
            # A metrics directory that holds the home directory.
            (self.scratch.tmp, {"HOME": str(self.scratch.tmp / "metrics" / "home")}, "below which agents"),
        )
        for target, overrides, named in cases:
            if "HOME" in overrides:
                Path(overrides["HOME"]).mkdir(parents=True)
            data.symlink_to(target)
            with self.subTest(target=target), self.assertRaisesRegex(TokenCrateError, named):
                runtime.prepare_metrics_directory(self.settings(**overrides))
            self.assertEqual((target / "metrics").exists(), "HOME" in overrides)
            data.unlink()
        # Outside every project root, a data link is followed.
        data.symlink_to(outside)
        path = runtime.prepare_metrics_directory(self.settings(LLM_PROJECT_ROOTS=str(roots)))
        self.assertTrue((outside / "metrics").is_dir())
        self.assertEqual(path, Path(os.path.realpath(self.scratch.root)) / "data" / "metrics")
        data.unlink()
        # A dangling link, as data or as data/metrics, is refused, not followed.
        missing = self.scratch.tmp / "missing"
        data.symlink_to(missing)
        with self.assertRaisesRegex(TokenCrateError, f"cannot create the metrics directory .*\\({data} is a link"):
            runtime.prepare_metrics_directory(self.settings(LLM_PROJECT_ROOTS=str(roots)))
        self.assertFalse(missing.exists())
        data.unlink()
        data.mkdir()
        (data / "metrics").symlink_to(missing)
        with self.assertRaisesRegex(TokenCrateError, "not a link"):
            runtime.prepare_metrics_directory(self.settings(LLM_PROJECT_ROOTS=str(roots)))
        self.assertFalse(missing.exists())
        (data / "metrics").unlink()
        data.rmdir()
        # A checkout below the home directory keeps its own data/metrics:
        # no project may contain or lie inside the checkout.
        settings = self.settings(HOME=str(self.scratch.tmp))
        self.assertTrue(runtime.prepare_metrics_directory(settings).is_dir())

    def test_status_prints_one_line_per_model(self) -> None:
        settings = self.settings()
        engine = mock.MagicMock()
        engine.container.return_value = {"State": {"Status": "running"}}
        with (
            mock.patch.object(runtime, "http_get", http({"models": listing(a="loaded", b="unloaded")})),
            mock.patch("builtins.print") as printed,
        ):
            runtime.print_containers(settings, engine)
            runtime.print_models(settings, engine)
        engine.command.assert_called_once_with("ps", "--all", "--filter", "label=io.tokencrate.project=tokencrate")
        output = "\n".join(str(call.args[0]) if call.args else "" for call in printed.call_args_list)
        self.assertIn("Models (GET /models):\n  a: loaded\n  b: unloaded", output)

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
        self.assertIs(runtime.shares_memory(self.settings(LLM_DEVICE="cpu")), False)


class StackTests(unittest.TestCase):
    """`up` and `down` on the fake engine. What a model server answers is
    WaitTests', and whether an image needs a build is tests/test_images.py's."""

    PROFILE = "qwen3.8-27b-q4-mtp-160k"

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.fake = FakeEngine(self.scratch)
        self.scratch.render_fixture(self.PROFILE)
        loadable = mock.Mock(loadable=True)
        loadable.profile.name = self.PROFILE
        self.trace: list[str] = []
        for name, stand_in in (
            ("images.build", lambda _engine, image: self.trace.append(image.name.partition(":")[2])),
            ("runtime.render", lambda *_: [loadable]),
            ("runtime.wait_until_ready", lambda *_, **__: self.trace.append("ready")),
            ("runtime.wait_for_judge", lambda *_: self.trace.append("judge ready")),
        ):
            patched = mock.patch(f"tokencrate.{name}", side_effect=stand_in)
            setattr(self, name.partition(".")[2], patched.start())
            self.addCleanup(patched.stop)

    def up(self, *, weights: bool = True, name: str = "docker", **overrides: str) -> Engine:
        values = {"LLM_DEFAULT_PROFILE": self.PROFILE, "LLM_DEVICE": "cpu", **overrides}
        engine = self.fake.engine(name, **values)
        configuration = mock.Mock(weights_catalog={runtime.JUDGE_WEIGHTS: self.judge_weights(engine, weights)})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            runtime.start_stack(engine.settings, engine, configuration, 1)
        self.output = out.getvalue()
        return engine

    def judge_weights(self, engine: Engine, present: bool) -> object:
        weights = models.catalog(SOURCE_ROOT / "config")[runtime.JUDGE_WEIGHTS]
        path = engine.settings.weights_dir / weights.main.destination
        if present:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        return weights

    def ids(self) -> dict[str, str]:
        """The start of every container, by its role."""
        return {label(item, ROLE_LABEL): str(item["Arguments"]) for item in self.fake.containers().values()}

    def started(self) -> list[str]:
        return [call[call.index("--name") + 1] for call in self.fake.calls("run")]

    def test_up_starts_the_publisher_and_the_server_and_then_keeps_them(self) -> None:
        for name in ("podman", "docker"):
            with self.subTest(engine=name):
                engine = self.up(name=name)
                self.assertEqual(self.started(), ["tokencrate-llama-publish", "tokencrate-llama"])
                self.assertEqual(self.trace[-1], "ready")
                self.assertEqual(set(self.fake.networks()), {"tokencrate_pub"} if name == "docker" else set())
                self.assertEqual(json.loads(engine.stack_record.read_text()), {"engine": name, "project": "tokencrate"})
                self.fake.forget_calls()
                self.up(name=name)
                self.assertEqual(self.started(), [])
                runtime.stop_stack(engine)
                self.assertFalse(engine.stack_record.exists())
                self.fake.forget_calls()

    def test_up_replaces_only_what_changed_or_stopped(self) -> None:
        self.up()
        self.fake.forget_calls()
        config = self.scratch.root / "build" / "models.ini"
        config.write_text(config.read_text() + "\n[another]\n")
        self.up()
        self.assertEqual(self.started(), ["tokencrate-llama"])
        self.fake.forget_calls()
        script = self.scratch.root / "services" / "agents" / "http-forward.js"
        script.write_text(script.read_text() + "\n")
        self.up()
        self.assertEqual(self.started(), ["tokencrate-llama-publish"])
        self.fake.forget_calls()
        [template] = (self.scratch.root / "config" / "chat-templates").iterdir()
        template.write_text(template.read_text() + "\n")
        self.up()
        self.assertEqual(self.started(), ["tokencrate-llama"])
        self.fake.forget_calls()
        self.fake.end("tokencrate-llama")
        self.up()
        self.assertEqual(self.started(), ["tokencrate-llama"])
        self.assertEqual({state_of(item) for item in self.fake.containers().values()}, {"running"})

    def test_an_image_rebuilt_under_its_name_replaces_the_server(self) -> None:
        self.up(FAKE_ENGINE_IMAGE="sha256:1")
        self.fake.forget_calls()
        self.up(FAKE_ENGINE_IMAGE="sha256:1")
        self.assertEqual(self.started(), [])
        self.up(FAKE_ENGINE_IMAGE="sha256:2")
        self.assertEqual(self.started(), ["tokencrate-llama"])

    def test_up_refuses_a_volume_that_is_not_its_own(self) -> None:
        self.fake.add_volume("tokencrate-model")
        with self.assertRaisesRegex(TokenCrateError, "volume tokencrate-model was not made by TokenCrate; remove it"):
            self.up()
        self.assertEqual(self.started(), [])
        self.assertEqual(set(self.fake.volumes()), {"tokencrate-model"})

    def test_a_missing_volume_is_not_left_to_the_engine_to_create(self) -> None:
        with (
            mock.patch.object(Engine, "ensure_volume"),
            self.assertRaisesRegex(TokenCrateError, "the volume tokencrate-model is gone; run: .* up$"),
        ):
            self.up()
        self.assertEqual((self.started(), self.fake.volumes()), ([], {}))

    def test_up_and_down_remove_an_older_stack(self) -> None:
        def add(service: str) -> None:
            older = {legacy.PROJECT_LABEL: "tokencrate", legacy.SERVICE_LABEL: service}
            self.fake.add_container(f"tokencrate-{service}-1", older, port=self.scratch.port)

        add("llama")
        # It holds the model port until the lock is taken.
        with mock.patch.object(Engine, "require_port") as port:
            port.side_effect = lambda *_: self.assertNotIn("tokencrate-llama-1", self.fake.containers())
            engine = self.up()
        port.assert_called_once()
        self.assertEqual(self.started(), ["tokencrate-llama-publish", "tokencrate-llama"])
        add("agent-ui")
        with self.assertRaisesRegex(TokenCrateError, "are running: tokencrate-agent-ui-1; exit a terminal session"):
            self.up()
        runtime.stop_stack(engine)
        self.assertEqual(self.fake.containers(), {})

    def test_a_start_that_fails_halfway_is_recorded(self) -> None:
        with self.assertRaisesRegex(TokenCrateError, "docker run failed"):
            self.up(FAKE_ENGINE_FAIL="--name tokencrate-llama ")
        self.assertEqual(set(self.fake.containers()), {"tokencrate-llama-publish"})
        self.assertEqual(recorded_engine(self.fake.engine().settings), "docker")

    def test_down_removes_a_paused_container_and_leaves_another_projects(self) -> None:
        engine = self.up(name="podman")
        older = {legacy.PROJECT_LABEL: "tokencrate", legacy.SERVICE_LABEL: "agent"}
        self.fake.add_container("older", older, state="paused")
        self.fake.add_role("judge", state="paused")
        self.fake.add_container("other-llama", {"io.tokencrate.project": "other"}, state="paused")
        with contextlib.redirect_stdout(io.StringIO()):
            runtime.stop_stack(engine)
        left = {name: state_of(item) for name, item in self.fake.containers().items()}
        self.assertEqual(left, {"other-llama": "paused"})

    def test_a_taken_port_is_refused_before_the_build(self) -> None:
        with socket.create_server(("127.0.0.1", int(self.scratch.port))):
            with self.assertRaisesRegex(TokenCrateError, f"cannot use host port {self.scratch.port}"):
                self.up()
        self.assertEqual(self.trace, [])

    def test_down_removes_everything_of_the_project_and_the_sessions_first(self) -> None:
        engine = self.up(LLM_JUDGE_SERVER="true")
        self.fake.add_ui("pi-web", "1")
        ours = {"io.tokencrate.project": "tokencrate"}
        self.fake.add_volume("tokencrate-ui-pi-web-in", ours)
        self.fake.add_network("tokencrate_out", ours)
        other = {"io.tokencrate.project": "other"}
        self.fake.add_container("other-llama", other)
        self.fake.add_volume("other-model", other)
        sessions = self.scratch.root / "build" / "sessions" / "tokencrate" / "ui-pi-web.private"
        others = self.scratch.root / "build" / "sessions" / "other" / "agent-1.private"
        for directory in (sessions, others):
            directory.mkdir(parents=True)
        self.fake.forget_calls()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            runtime.stop_stack(engine)
        removed = [call[-1].removeprefix("id-") for call in self.fake.calls("rm")]
        self.assertEqual(set(removed[:2]), {"tokencrate-ui-pi-web", "tokencrate-ui-forward-pi-web"})
        self.assertEqual(set(self.fake.containers()), {"other-llama"})
        self.assertEqual(set(self.fake.volumes()), {"other-model"})
        self.assertEqual(self.fake.networks(), {})
        self.assertFalse(sessions.parent.exists())
        self.assertTrue(others.is_dir())
        # What went is named; a second `down` says that nothing is left.
        printed = output.getvalue()
        self.assertTrue(printed.startswith("Removed tokencrate-ui-") and "tokencrate-llama" in printed, printed)
        with mock.patch("builtins.print") as said:
            runtime.stop_stack(engine)
        said.assert_called_once_with("No containers to remove.")

    def test_down_waits_for_the_starts_of_up_but_not_for_its_build(self) -> None:
        # A `down` during the image build, which may take long, goes first;
        # one during the starts waits for them.
        building, finish_build, starting, finish_start = (threading.Event() for _ in range(4))

        def held(step: threading.Event, release: threading.Event) -> None:
            step.set()
            if not release.wait(10):
                raise AssertionError("not released")

        ensure = Engine.ensure

        def ensure_slowly(engine: Engine, container) -> None:
            held(starting, finish_start)
            ensure(engine, container)

        engine = self.fake.engine(LLM_DEFAULT_PROFILE=self.PROFILE, LLM_DEVICE="cpu")
        self.build.side_effect = lambda *_: held(building, finish_build)
        with mock.patch.object(Engine, "ensure", ensure_slowly), ThreadPoolExecutor(max_workers=2) as pool:
            start = pool.submit(runtime.start_stack, engine.settings, engine, None, 1)
            self.assertTrue(building.wait(5))
            pool.submit(runtime.stop_stack, engine).result(timeout=5)
            finish_build.set()
            self.assertTrue(starting.wait(5))
            # The wait notice is the one observable sign that `down` is
            # blocked on the lock; releasing `up` any earlier would let
            # `down` acquire the lock without contention on a slow run.
            waiting = threading.Event()
            with mock.patch("tokencrate.engine.warn", side_effect=lambda *_: waiting.set()) as warn:
                down = pool.submit(runtime.stop_stack, engine)
                try:
                    self.assertTrue(waiting.wait(5))
                    self.assertFalse(down.done())
                finally:
                    finish_start.set()
                start.result(timeout=5)
                down.result(timeout=5)
            warn.assert_called_once_with(f"waiting for `up` (pid {os.getpid()}) to finish")
        self.assertEqual((self.fake.containers(), self.fake.volumes()), ({}, {}))
        self.assertFalse(engine.stack_record.exists())

    def test_the_judge_follows_the_model_on_an_image_of_its_own_only_on_another_device(self) -> None:
        pins = env.load_pins(self.scratch.root / "pins.env")
        cpu, vulkan = (pins[env.LLAMA_TAG_KEYS[backend]] for backend in ("cpu", "vulkan"))
        self.up()
        self.assertEqual(self.trace, [cpu, "ready"])
        self.trace.clear()
        # On the model's device the judge runs the image llama's build made,
        # and another profile the router holds gives way to the default,
        # beside which doctor checked room for the judge.
        self.up(LLM_JUDGE_SERVER="true", LLM_JUDGE_DEVICE="cpu")
        self.assertEqual(self.trace, [cpu, "ready", "judge ready"])
        self.assertEqual(self.started()[-1], "tokencrate-judge")
        self.assertIn("Judge service ready for the judge feature", self.output)
        self.trace.clear()
        with (
            mock.patch.object(runtime.services, "judge"),
            mock.patch.object(Engine, "ensure"),
            mock.patch.object(runtime.devices, "vendor_render_node", return_value="/dev/null"),
            mock.patch.object(runtime.devices, "amd_memory", return_value=None),
            mock.patch.object(runtime.devices, "amd_backend", return_value=("vulkan", "")),
        ):
            self.up(LLM_JUDGE_SERVER="true", LLM_JUDGE_DEVICE="amd", LLM_AMD_BACKEND="vulkan")
        self.assertEqual(self.trace[:2], [cpu, vulkan])

    def test_a_judge_on_the_model_servers_card_swaps_the_loaded_profile(self) -> None:
        for judge, replaced in (("nvidia", True), ("cpu", False)):
            with self.subTest(judge=judge):
                self.up(LLM_DEVICE="nvidia", LLM_JUDGE_SERVER="true", LLM_JUDGE_DEVICE=judge)
                self.assertEqual(self.wait_until_ready.call_args.kwargs, {"replace_other": replaced})

    def test_the_judge_needs_its_weights_and_a_default_profile_in_the_same_memory(self) -> None:
        for overrides, weights, message in (
            (
                {},
                False,
                f"^LLM_JUDGE_SERVER needs the weights {runtime.JUDGE_WEIGHTS} "
                rf"\(run: bash bin/tokencrate weights fetch {runtime.JUDGE_WEIGHTS}, or set LLM_JUDGE_SERVER=false\)$",
            ),
            ({"LLM_DEFAULT_PROFILE": "", "LLM_JUDGE_DEVICE": "cpu"}, True, "^LLM_JUDGE_SERVER needs LLM_DEFAULT_PROF"),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(TokenCrateError, message):
                self.up(LLM_JUDGE_SERVER="true", weights=weights, **overrides)
        self.assertEqual((self.trace, self.started()), ([], []))
        # On another device than the model's it takes nothing of its memory.
        # The stand-in weights are empty, which is named and starts nonetheless.
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.up(LLM_DEVICE="nvidia", LLM_DEFAULT_PROFILE="", LLM_JUDGE_SERVER="true", LLM_JUDGE_DEVICE="cpu")
        self.assertEqual(self.started()[-1], "tokencrate-judge")
        self.assertRegex(
            stderr.getvalue(), rf"\.gguf is not the pinned version; .* weights fetch {runtime.JUDGE_WEIGHTS} \("
        )


if __name__ == "__main__":
    unittest.main()
