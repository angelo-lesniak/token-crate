"""Project-directory rules, the keys file, the one pre-flight and its
launches, session readiness, and the per-project agent home."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import pty
import re
import shutil
import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

from tests.support import SOURCE_ROOT, Scratch, tool_path
from tokencrate import TokenCrateError, agenthome, agents, env, profiles, runtime, session
from tokencrate.features import Feature

LLAMA_ADDRESS = "10.89.0.3"


def llama_on_default_network(engine: mock.MagicMock) -> None:
    """The mocked engine's running llama container answers LLAMA_ADDRESS on
    the default network; every other container keeps the return value a
    test gives network_address."""
    engine.running_llama_id.return_value = "llama-id"
    engine.network_address.side_effect = lambda cid, network: (
        LLAMA_ADDRESS if (cid, network) == ("llama-id", "default") else mock.DEFAULT
    )


def other_addresses(engine: mock.MagicMock) -> list:
    """The network_address calls besides the one for llama's address."""
    return [call for call in engine.network_address.call_args_list if call.args[0] != "llama-id"]


class ProjectDirectoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def settings(self, **overrides: str) -> env.Settings:
        return env.load(self.scratch.root, self.scratch.environment(**overrides))

    def test_refuses_root_home_missing_and_outside_directories(self) -> None:
        settings = self.settings()
        with self.assertRaisesRegex(TokenCrateError, "refusing to mount the root filesystem"):
            session.resolve_project_directory(settings, "/")
        with self.assertRaisesRegex(TokenCrateError, "whole home directory"):
            session.resolve_project_directory(settings, str(self.scratch.home))
        with self.assertRaisesRegex(TokenCrateError, "does not exist"):
            session.resolve_project_directory(settings, str(self.scratch.home / "missing"))
        with self.assertRaisesRegex(TokenCrateError, "outside your home directory and LLM_PROJECT_ROOTS"):
            session.resolve_project_directory(settings, "/usr")
        self.assertEqual(
            session.resolve_project_directory(settings, str(self.scratch.project)), self.scratch.project.resolve()
        )

    def test_the_control_plane_is_refused_as_a_project_in_both_directions(self) -> None:
        settings = self.settings()
        cases = [
            ("the TokenCrate checkout", settings.root),
            ("the TokenCrate checkout", settings.root / "config"),
            ("the weights directory", settings.weights_dir),
            ("the weights directory", settings.weights_dir / "unsloth"),
            ("the agents directory", settings.agents_dir),
            ("the skills directory", settings.skills_dir),
            ("the private skills directory", settings.local_skills_dir),
        ]
        for label, path in cases:
            path.mkdir(parents=True, exist_ok=True)
            with self.assertRaisesRegex(TokenCrateError, f"contains or lies inside {label}"):
                session.resolve_project_directory(settings, str(path))
        # A parent of the checkout contains it (and, here, every storage directory).
        with self.assertRaisesRegex(TokenCrateError, "contains or lies inside the TokenCrate checkout"):
            session.resolve_project_directory(settings, str(self.scratch.tmp))
        # A storage directory that lies below the home is still refused.
        inside_home = self.settings(LLM_SKILLS_DIR=str(self.scratch.home / "skills"))
        (self.scratch.home / "skills" / "set").mkdir(parents=True)
        with self.assertRaisesRegex(TokenCrateError, "contains or lies inside the skills directory"):
            session.resolve_project_directory(inside_home, str(self.scratch.home / "skills" / "set"))

    def test_a_project_that_contains_the_cloud_keys_file_is_refused(self) -> None:
        # Without --cloud the keys would still be mounted, as project files.
        secrets = self.scratch.home / "work" / "secrets"
        (secrets / "sibling").mkdir(parents=True)
        (secrets / "keys.env").write_text("")
        settings = self.settings(LLM_CLOUD_KEYS_FILE=str(secrets / "keys.env"))
        for project in (secrets, secrets.parent):
            with self.assertRaisesRegex(TokenCrateError, "contains or lies inside the cloud keys file: .*keys.env"):
                session.resolve_project_directory(settings, str(project))
        # A directory next to the file does not carry it.
        self.assertEqual(session.resolve_project_directory(settings, str(secrets / "sibling")), secrets / "sibling")

    def test_unsafe_characters_are_refused(self) -> None:
        odd = self.scratch.home / "with space"
        odd.mkdir()
        with self.assertRaisesRegex(TokenCrateError, "cannot express safely"):
            session.resolve_project_directory(self.settings(), str(odd))
        # A path the filesystem holds as bytes that are not UTF-8 reaches the
        # wrapper surrogate-escaped; the home digest could not encode it.
        undecodable = self.scratch.home / b"caf\xe9".decode("utf-8", "surrogateescape")
        undecodable.mkdir()
        with self.assertRaisesRegex(TokenCrateError, r"not valid UTF-8: .*caf\\udce9"):
            session.resolve_project_directory(self.settings(), str(undecodable))

    def test_a_project_root_is_not_a_project(self) -> None:
        # A root is where projects live; one nested below another root (here
        # below the home) is still refused as a project.
        work = self.scratch.home / "work"
        (work / "app").mkdir(parents=True)
        settings = self.settings(LLM_PROJECT_ROOTS=str(work))
        with self.assertRaisesRegex(TokenCrateError, "refusing to mount an LLM_PROJECT_ROOTS entry as a project"):
            session.resolve_project_directory(settings, str(work))
        self.assertEqual(session.resolve_project_directory(settings, str(work / "app")), (work / "app").resolve())

    def test_git_metadata_must_fit_inside_the_project_mount(self) -> None:
        external = self.scratch.home / "other-repository" / ".git"
        external.mkdir(parents=True)
        (external / "HEAD").write_text("ref: refs/heads/main\n")
        marker = self.scratch.project / ".git"
        # A `.git` file is a linked worktree or a submodule; it is refused
        # without being parsed, so its bytes do not matter.
        for content in (f"gitdir: {external}\n".encode(), b"gitdir: \xff\xfe"):
            marker.write_bytes(content)
            with self.assertRaisesRegex(TokenCrateError, "Git metadata lies outside"):
                session.resolve_project_directory(self.settings(), str(self.scratch.project))
        marker.unlink()
        # A repository above the project owns the project's metadata; the
        # message names what was found.
        above = self.scratch.home / "src" / ".git"
        above.mkdir()
        with self.assertRaisesRegex(TokenCrateError, f"Git metadata lies outside the project mount \\({above}\\)"):
            session.resolve_project_directory(self.settings(), str(self.scratch.project))
        above.rmdir()
        marker.mkdir()
        (marker / "HEAD").write_text("ref: refs/heads/main\n")
        self.assertEqual(
            session.resolve_project_directory(self.settings(), str(self.scratch.project)), self.scratch.project
        )
        (marker / "commondir").write_text(str(external))
        with self.assertRaisesRegex(TokenCrateError, "Git metadata lies outside"):
            session.resolve_project_directory(self.settings(), str(self.scratch.project))
        # A `.git` link points outside the mount too; the container would
        # see a dangling link.
        shutil.rmtree(marker)
        marker.symlink_to(external)
        with self.assertRaisesRegex(TokenCrateError, "Git metadata lies outside"):
            session.resolve_project_directory(self.settings(), str(self.scratch.project))

    def test_the_git_walk_ends_at_the_home_directory_and_at_a_project_root(self) -> None:
        # A repository that manages the home (dotfiles) or a root owns no
        # project below it; the walk never looks at their `.git`.
        (self.scratch.home / ".git").mkdir()
        (self.scratch.home / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self.assertEqual(
            session.resolve_project_directory(self.settings(), str(self.scratch.project)), self.scratch.project
        )
        work = self.scratch.tmp / "work"
        (work / ".git").mkdir(parents=True)
        (work / "app").mkdir()
        settings = self.settings(LLM_PROJECT_ROOTS=str(work))
        self.assertEqual(session.resolve_project_directory(settings, str(work / "app")), work / "app")
        # A repository between the root and the project is still outside the mount.
        (work / "group").mkdir()
        (work / "group" / ".git").mkdir()
        (work / "group" / "app").mkdir()
        with self.assertRaisesRegex(TokenCrateError, "Git metadata lies outside"):
            session.resolve_project_directory(settings, str(work / "group" / "app"))

    def test_symlinks_resolve_before_the_rules_apply(self) -> None:
        outside = self.scratch.tmp / "outside"
        outside.mkdir()
        link = self.scratch.home / "link"
        os.symlink(outside, link)
        with self.assertRaisesRegex(TokenCrateError, "outside your home directory"):
            session.resolve_project_directory(self.settings(), str(link))

    def test_project_roots_must_be_absolute_and_a_root_of_slash_allows_everything(self) -> None:
        outside = self.scratch.tmp / "srv" / "app"
        outside.mkdir(parents=True)
        with self.assertRaisesRegex(TokenCrateError, "must be absolute paths: ."):
            session.resolve_project_directory(self.settings(LLM_PROJECT_ROOTS="."), str(outside))
        allowed = self.settings(LLM_PROJECT_ROOTS=f"/nonexistent:{self.scratch.tmp / 'srv'}")
        self.assertEqual(session.resolve_project_directory(allowed, str(outside)), outside.resolve())
        self.assertEqual(
            session.resolve_project_directory(self.settings(LLM_PROJECT_ROOTS="/"), str(outside)), outside.resolve()
        )

    def test_only_retained_sources_are_created_and_ui_state_is_explicit(self) -> None:
        home = self.scratch.storage / "agents" / "pi" / "project-x"
        session.prepare_mountpoints(home, "pi")
        created = {str(path.relative_to(home)) for path in home.rglob("*")}
        self.assertEqual(created, {".pi", ".pi/agent", ".pi/agent/sessions"})
        session.prepare_mountpoints(home, "pi", ".custom-ui")
        self.assertTrue((home / ".custom-ui").is_dir())
        self.assertFalse((home / ".pi-web").exists(), "only the started UI's state directory is created")
        omp_home = self.scratch.storage / "agents" / "omp" / "project-x"
        session.prepare_mountpoints(omp_home, "omp")
        for relative in agenthome.PERSISTENT_DIRECTORIES["omp"]:
            self.assertTrue((omp_home / relative).is_dir(), relative)
        # A link anywhere on the way would send the mount elsewhere.
        os.rename(home / ".pi/agent/sessions", home / "sessions-aside")
        os.symlink(self.scratch.project, home / ".pi/agent/sessions")
        with self.assertRaisesRegex(TokenCrateError, "is a symbolic link"):
            session.prepare_mountpoints(home, "pi")

    def test_retained_paths_reject_files_and_nested_links(self) -> None:
        home = self.scratch.storage / "agent-home"
        session.prepare_mountpoints(home, "pi")
        sessions = home / ".pi/agent/sessions"
        sessions.rmdir()
        sessions.write_text("not a directory")
        with self.assertRaisesRegex(TokenCrateError, "is not a directory"):
            session.prepare_mountpoints(home, "pi")
        sessions.unlink()
        sessions.parent.rmdir()
        sessions.parent.symlink_to(self.scratch.project)
        with self.assertRaisesRegex(TokenCrateError, "is a symbolic link"):
            session.prepare_mountpoints(home, "pi")
        self.assertFalse((self.scratch.project / "sessions").exists())

    def test_mount_preparation_refuses_home_and_ancestor_links_before_creating_files(self) -> None:
        outside = self.scratch.tmp / "outside-home"
        outside.mkdir()
        link = self.scratch.storage / "linked-home"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside)
        for home in (link, link / "missing" / "project"):
            with self.subTest(home=home):
                with self.assertRaisesRegex(TokenCrateError, "is a symbolic link"):
                    session.prepare_mountpoints(home, "pi")
                self.assertEqual(list(outside.iterdir()), [])

    def test_agent_home_is_one_directory_per_project_and_agent(self) -> None:
        settings = self.settings()
        home = session.agent_home_directory(settings, "pi", Path("/projects/src/project"))
        self.assertEqual(home.parent, settings.agents_dir / "pi")
        self.assertTrue(home.name.startswith("project-"))
        self.assertEqual(home, session.agent_home_directory(settings, "pi", Path("/projects/src/project")))
        self.assertNotEqual(home, session.agent_home_directory(settings, "pi", Path("/projects/other/project")))
        self.assertNotEqual(home, session.agent_home_directory(settings, "omp", Path("/projects/src/project")))


class CloudKeysFileTests(unittest.TestCase):
    """The file `agent --cloud` mounts: checked, never read, by the wrapper."""

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def settings(self, **overrides: str) -> env.Settings:
        return env.load(self.scratch.root, self.scratch.environment(**overrides))

    def test_the_file_must_exist_be_regular_and_carry_a_mountable_path(self) -> None:
        settings = self.settings()
        with self.assertRaisesRegex(TokenCrateError, "no cloud keys file at .*local/cloud-keys.env; write one"):
            session.cloud_keys_file(settings, self.scratch.project)
        settings.cloud_keys_file.parent.mkdir(parents=True, exist_ok=True)
        settings.cloud_keys_file.mkdir()
        with self.assertRaisesRegex(TokenCrateError, "not a regular file"):
            session.cloud_keys_file(settings, self.scratch.project)
        settings.cloud_keys_file.rmdir()
        settings.cloud_keys_file.write_text("OPENAI_API_KEY=sk\n")
        settings.cloud_keys_file.chmod(0o600)
        self.assertEqual(session.cloud_keys_file(settings, self.scratch.project), settings.cloud_keys_file)
        odd = self.scratch.tmp / "a:b.env"
        odd.write_text("")
        odd.chmod(0o600)
        with self.assertRaisesRegex(TokenCrateError, "contains ':' or ','"):
            session.cloud_keys_file(self.settings(LLM_CLOUD_KEYS_FILE=str(odd)), self.scratch.project)

    def test_the_file_must_be_the_callers_and_readable_by_the_caller_alone(self) -> None:
        settings = self.settings()
        path = settings.cloud_keys_file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("OPENAI_API_KEY=sk\n")
        for mode in (0o644, 0o640, 0o604, 0o660):
            path.chmod(mode)
            with self.assertRaisesRegex(
                TokenCrateError, f"^{path} must be readable by your user only; run: chmod 600 {path}$"
            ):
                session.cloud_keys_file(settings, self.scratch.project)
        for mode in (0o600, 0o400):
            path.chmod(mode)
            self.assertEqual(session.cloud_keys_file(settings, self.scratch.project), path)
        other = os.getuid() + 1
        with mock.patch("tokencrate.env.os.getuid", return_value=other):
            with self.assertRaisesRegex(TokenCrateError, f"^{path} must be owned by your user \\(uid {other}\\)"):
                session.cloud_keys_file(settings, self.scratch.project)

    def test_the_file_is_refused_inside_a_directory_a_container_reads(self) -> None:
        # Every offline session mounts the storage directories and the
        # project; the build context is the .dockerignore allowlist.
        for label, directory in (
            ("the project", self.scratch.project),
            ("the private skills directory", self.scratch.storage / "local-skills"),
            ("the agents directory", self.scratch.storage / "agents"),
            ("the shipped configuration", self.scratch.root / "config"),
            ("the private features", self.scratch.root / "local" / "features"),
            ("the private UIs", self.scratch.root / "local" / "uis"),
            ("the services directory", self.scratch.root / "services"),
            ("the rendered pi images", self.scratch.root / "build" / "agents" / "pi"),
        ):
            with self.subTest(label=label):
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / "keys.env"
                path.write_text("")
                path.chmod(0o600)
                with self.assertRaisesRegex(TokenCrateError, f"lies inside {label}"):
                    session.cloud_keys_file(self.settings(LLM_CLOUD_KEYS_FILE=str(path)), self.scratch.project)


class LaunchTests(unittest.TestCase):
    """The one pre-flight and the runs it allows, against a mocked engine;
    `prepare` is the pre-flight proper and has its own tests."""

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.settings = env.load(
            self.scratch.root, self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k")
        )
        self.engine = mock.MagicMock()
        self.engine.name = "docker"
        self.engine.command.return_value.returncode = 0
        llama_on_default_network(self.engine)
        self.prepared = mock.patch("tokencrate.session.prepare", return_value={"TOKENCRATE_PROFILE": "p"})
        self.prepared.start()
        self.addCleanup(self.prepared.stop)

    def run_arguments(self, index: int) -> tuple[str, ...]:
        return self.engine.compose.call_args_list[index].args

    def test_a_stopped_container_is_tried_again_while_the_provider_creates_it(self) -> None:
        # The Compose client dies with the wrapper's exception; the container
        # it started is stopped by name, tried again while the provider may
        # still be creating it.
        self.engine.command.side_effect = [mock.Mock(returncode=1), mock.Mock(returncode=0)]
        with mock.patch("tokencrate.session.time.sleep") as sleep:
            session.stop_container(self.engine, "tokencrate-agent-abc")
        self.assertEqual(
            [call.args for call in self.engine.command.call_args_list],
            [("stop", "--time", "5", "tokencrate-agent-abc")] * 2,
        )
        sleep.assert_called_once()

    def test_an_interrupted_session_stops_its_named_container(self) -> None:
        self.engine.compose.side_effect = [mock.Mock(), KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt), mock.patch.object(agents, "terminal_is_ours", return_value=True):
            agents.run_agent(
                self.settings,
                self.engine,
                None,
                "pi",
                profile="",
                project_dir=str(self.scratch.project),
                egress=False,
                arguments=["-p", "hi"],
            )
        build, run = self.engine.compose.call_args_list
        self.assertEqual(build.args, ("build", "agent-pi"))
        name = run.args[run.args.index("--name") + 1]
        self.assertRegex(name, r"^tokencrate-agent-[0-9a-f]{12}$")
        self.assertEqual(run.args, ("run", "--rm", "--name", name, "agent-pi", "pi", "-p", "hi"))
        self.assertEqual(
            run.kwargs,
            {
                "compose_profiles": ("agent-pi",),
                "egress": False,
                "llama_host": False,
                "memory_network": False,
                "render_node": "",
                "check": False,
                "stdin": None,
                "TOKENCRATE_PROFILE": "p",
            },
        )
        self.engine.command.assert_called_once_with("stop", "--time", "5", name, capture=True, check=False)
        # Neither the pre-flight nor the session holds the stack lock.
        self.engine.lock.assert_not_called()

    def test_the_check_creates_a_missing_agents_network_before_it_reads_the_gateway(self) -> None:
        # With no llama service (LLM_MODEL_SERVER=false) nothing else creates it.
        self.engine.network_document.return_value = None
        self.engine.network_gateway.return_value = "10.89.1.1"
        self.engine.compose.return_value.returncode = 0
        agents.agent_check(self.settings, self.engine, None, "pi", "", ui_targets="")
        _build, first, check = self.engine.compose.call_args_list
        self.assertEqual(first.args[-2:], ("agent-pi", "true"))
        self.assertIn("TOKENCRATE_AGENTS_GATEWAY=10.89.1.1", check.args)
        names = [call[0] for call in self.engine.mock_calls]
        _, created, checked = (index for index, name in enumerate(names) if name == "compose")
        self.assertLess(created, names.index("network_gateway"))
        self.assertLess(names.index("network_gateway"), checked)

    def test_a_failed_network_creation_ends_the_check(self) -> None:
        self.engine.network_document.return_value = None
        self.engine.compose.side_effect = [mock.Mock(), mock.Mock(returncode=125)]
        with self.assertRaisesRegex(TokenCrateError, r"creates the agents network failed \(status 125\)"):
            agents.agent_check(self.settings, self.engine, None, "pi", "", ui_targets="")
        self.assertEqual(self.engine.compose.call_count, 2)
        self.engine.network_gateway.assert_not_called()

    def test_the_check_names_its_container_and_removes_its_scratch_after_the_stop(self) -> None:
        order: list[str] = []
        self.engine.compose.side_effect = [mock.Mock(), KeyboardInterrupt()]
        self.engine.command.side_effect = lambda *args, **kwargs: order.append(args[0]) or mock.Mock(returncode=0)
        self.engine.network_gateway.return_value = "10.89.1.1"
        with (
            mock.patch.object(agents.shutil, "rmtree", side_effect=lambda *a, **k: order.append("rmtree")) as rmtree,
            self.assertRaises(KeyboardInterrupt),
        ):
            agents.agent_check(self.settings, self.engine, None, "pi", "", ui_targets="egress:tokencrate-ui-x:8504")
        self.assertEqual(order, ["stop", "rmtree"])
        scratch = Path(rmtree.call_args.args[0])
        self.assertTrue(str(scratch.name).startswith("tokencrate-agent-check-"))
        shutil.rmtree(scratch, ignore_errors=True)
        run = self.engine.compose.call_args_list[1]
        name = run.args[run.args.index("--name") + 1]
        self.assertRegex(name, r"^tokencrate-agent-check-[0-9a-f]{12}$")
        self.assertEqual(run.args[:4], ("run", "--rm", "--no-deps", "-T"))
        self.assertIn("TOKENCRATE_UI_TARGETS=egress:tokencrate-ui-x:8504", run.args)
        self.assertIn("TOKENCRATE_AGENTS_GATEWAY=10.89.1.1", run.args)
        self.assertEqual(run.args[-2:], ("agent-pi", "/usr/local/bin/tokencrate-agent-check"))
        self.assertEqual(run.kwargs["check"], False)
        self.engine.lock.assert_called_once_with("smoke --agent")

    def test_cloud_mounts_the_keys_on_every_run_and_implies_egress(self) -> None:
        keys = self.scratch.tmp / "keys.env"
        keys.write_text("A_API_KEY=x\n")
        keys.chmod(0o600)
        settings = env.load(
            self.scratch.root,
            self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_CLOUD_KEYS_FILE=str(keys)),
        )
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            launch = session.plan(settings, self.engine, None, "pi", "", self.scratch.project, cloud=True)
        self.assertTrue(launch.egress)
        self.assertEqual(launch.keys, keys)
        self.assertIn("internet access", stderr.getvalue())
        self.assertIn(f"keyed in {keys}", stderr.getvalue())
        launch.run(self.engine, "tokencrate-agent-000000000000", "-e", "X=1", detach=True)
        self.assertEqual(
            self.run_arguments(0),
            (
                "run",
                "--detach",
                "-T",
                "-e",
                "X=1",
                "--name",
                "tokencrate-agent-000000000000",
                "-v",
                f"{keys}:{session.KEYS_MOUNT_TARGET}:ro",
                "-e",
                "TOKENCRATE_CLOUD=1",
                "agent-pi",
            ),
        )
        self.assertEqual(self.engine.compose.call_args.kwargs["egress"], True)
        self.assertEqual(self.engine.compose.call_args.kwargs["check"], True)

    def test_a_start_with_a_route_out_gets_the_model_server_by_address(self) -> None:
        # Off the internal networks the name `llama` could resolve outside;
        # the llama overlay makes it a hosts entry with this address.
        with contextlib.redirect_stderr(io.StringIO()):
            launch = session.plan(self.settings, self.engine, None, "omp", "", self.scratch.project, egress=True)
        launch.run(self.engine, "tokencrate-agent-000000000000")
        self.engine.network_address.assert_called_once_with("llama-id", "default")
        compose = self.engine.compose.call_args.kwargs
        self.assertTrue(compose["llama_host"])
        self.assertEqual(compose["TOKENCRATE_LLAMA_ADDRESS"], LLAMA_ADDRESS)
        # Offline the name resolves on the internal networks alone.
        self.engine.network_address.reset_mock()
        launch = session.plan(self.settings, self.engine, None, "omp", "", self.scratch.project)
        launch.run(self.engine, "tokencrate-agent-000000000000")
        self.engine.network_address.assert_not_called()
        self.assertFalse(self.engine.compose.call_args.kwargs["llama_host"])
        self.assertNotIn("TOKENCRATE_LLAMA_ADDRESS", self.engine.compose.call_args.kwargs)

    def test_a_route_out_without_an_address_for_the_model_server_is_refused(self) -> None:
        for address in ("", "llama", "fe80::1"):
            with self.subTest(address=address):
                self.engine.network_address.side_effect = None
                self.engine.network_address.return_value = address
                with (
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaisesRegex(TokenCrateError, "llama container has no IPv4 address on the default"),
                ):
                    session.plan(self.settings, self.engine, None, "omp", "", self.scratch.project, egress=True)

    def test_without_a_model_server_a_route_out_asks_for_no_llama_address(self) -> None:
        settings = env.load(self.scratch.root, self.scratch.environment(LLM_MODEL_SERVER="false"))
        with contextlib.redirect_stderr(io.StringIO()):
            launch = session.plan(settings, self.engine, None, "pi", "", self.scratch.project, egress=True)
        launch.run(self.engine, "tokencrate-agent-000000000000")
        self.engine.running_llama_id.assert_not_called()
        self.assertFalse(self.engine.compose.call_args.kwargs["llama_host"])

    def test_the_terminal_is_ours_only_in_the_foreground_of_a_terminal(self) -> None:
        with mock.patch.object(sys, "stdin") as stdin, mock.patch.object(sys, "stdout") as stdout:
            stdin.isatty.return_value = stdout.isatty.return_value = True
            stdin.fileno.return_value = 0
            with mock.patch.object(os, "tcgetpgrp", return_value=os.getpgrp()):
                self.assertTrue(agents.terminal_is_ours())
            with mock.patch.object(os, "tcgetpgrp", return_value=os.getpgrp() + 1):
                self.assertFalse(agents.terminal_is_ours(), "a background job: `timeout` from a terminal")
            with mock.patch.object(os, "tcgetpgrp", side_effect=OSError(25, "Inappropriate ioctl")):
                self.assertFalse(agents.terminal_is_ours())
            stdout.isatty.return_value = False
            with mock.patch.object(os, "tcgetpgrp", return_value=os.getpgrp()):
                self.assertFalse(agents.terminal_is_ours())


class RenderNodeTests(unittest.TestCase):
    """The render node a feature asks for, found in a fake sysfs tree; a
    link to /dev/null (1:3) stands in for a device node."""

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.drm = self.scratch.tmp / "drm"
        self.dri = self.scratch.tmp / "dri"
        self.dri.mkdir()
        self.igpu = Feature("igpu", SOURCE_ROOT, "config/features/igpu", "x", render_node="amd")

    def device(self, name: str, vendor: str | None, dev: str = "1:3", node: str | None = "/dev/null") -> None:
        device = self.drm / name
        (device / "device").mkdir(parents=True)
        if vendor is not None:
            (device / "device" / "vendor").write_text(f"{vendor}\n")
        (device / "dev").write_text(f"{dev}\n")
        if node is not None:
            (self.dri / name).symlink_to(node)

    def find(self, *selected: Feature) -> str:
        return session.render_node(list(selected), self.drm, self.dri)

    def test_a_selection_without_the_key_reads_no_sysfs_and_gets_no_node(self) -> None:
        self.device("renderD128", "0x1002")
        coding = Feature("coding", SOURCE_ROOT, "config/features/coding", "x")
        with mock.patch.object(session.Path, "glob", side_effect=AssertionError("sysfs was read")):
            self.assertEqual(self.find(coding), "")
            self.assertEqual(self.find(), "")

    def test_the_amd_node_is_found_beside_other_vendors(self) -> None:
        self.device("renderD128", "0x10de")
        self.device("renderD129", "0x1002")
        self.device("renderD130", None)
        self.assertEqual(self.find(self.igpu, self.igpu), str(self.dri / "renderD129"))

    def test_no_other_vendor_is_ever_selected(self) -> None:
        # The VM's virtio-gpu, NVIDIA's card, Intel's, a node without a PCI
        # vendor (vgem): each is listed in the refusal and none is passed.
        for vendor in ("0x1af4", "0x10de", "0x8086", None):
            with self.subTest(vendor=vendor):
                shutil.rmtree(self.drm, ignore_errors=True)
                shutil.rmtree(self.dri)
                self.dri.mkdir()
                self.device("renderD128", vendor)
                with self.assertRaisesRegex(
                    TokenCrateError,
                    r"^igpu needs the render node of an AMD GPU \(PCI vendor 0x1002\), and .* lists none \(renderD128 ",
                ):
                    self.find(self.igpu)
        shutil.rmtree(self.drm)
        with self.assertRaisesRegex(TokenCrateError, r"lists none \(no render node\)"):
            self.find(self.igpu)

    def test_several_amd_nodes_are_refused(self) -> None:
        self.device("renderD128", "0x1002")
        self.device("renderD129", "0x1002")
        with self.assertRaisesRegex(TokenCrateError, r"lists several of PCI vendor 0x1002 \(renderD128, renderD129\)"):
            self.find(self.igpu)

    def test_the_node_must_be_the_device_sysfs_names(self) -> None:
        for dev, node, message in (
            ("1:5", "/dev/null", r"is not the device .* names \(1:5\)"),
            ("1:3", str(self.scratch.tmp / "plain"), "is not the device"),
            ("1:3", None, "does not exist"),
        ):
            with self.subTest(message=message):
                shutil.rmtree(self.drm, ignore_errors=True)
                shutil.rmtree(self.dri)
                self.dri.mkdir()
                (self.scratch.tmp / "plain").write_text("")
                self.device("renderD128", "0x1002", dev, node)
                with self.assertRaisesRegex(TokenCrateError, f"^igpu: .*{message}"):
                    self.find(self.igpu)

    def test_the_container_gets_no_access_the_caller_lacks(self) -> None:
        self.device("renderD128", "0x1002")
        with (
            mock.patch.object(session.os, "access", return_value=False),
            self.assertRaisesRegex(TokenCrateError, "you cannot open .*renderD128 for reading and writing"),
        ):
            self.find(self.igpu)

    def test_a_node_only_group_root_may_open_is_refused(self) -> None:
        # A group-only node is passed with its group; group 0 never is. A
        # node open to everyone needs no group, whatever its group is.
        self.device("renderD128", "0x1002")
        node, real = self.dri / "renderD128", os.stat
        for mode, gid, refused in ((0o660, 0, True), (0o660, 987, False), (0o666, 0, False)):
            info = os.stat_result((stat.S_IFCHR | mode, 0, 0, 1, 0, gid, 0, 0, 0, 0), {"st_rdev": os.makedev(1, 3)})

            def fake(path, *args, info=info, **kwargs):
                return info if Path(path) == node else real(path, *args, **kwargs)

            with (
                self.subTest(mode=oct(mode), gid=gid),
                mock.patch.object(session.os, "stat", side_effect=fake),
                mock.patch.object(session.os, "access", return_value=True),
            ):
                if refused:
                    with self.assertRaisesRegex(TokenCrateError, "is open to group root only"):
                        self.find(self.igpu)
                else:
                    self.assertEqual(self.find(self.igpu), str(node))

    def test_a_device_number_sysfs_does_not_give_is_refused(self) -> None:
        self.device("renderD128", "0x1002", dev="none")
        with self.assertRaisesRegex(TokenCrateError, r"^igpu: .*renderD128/dev names no device number"):
            self.find(self.igpu)
        (self.drm / "renderD128" / "dev").unlink()
        with self.assertRaisesRegex(TokenCrateError, r"^igpu: .*renderD128/dev names no device number"):
            self.find(self.igpu)

    def test_the_plan_refuses_before_the_pre_flight_and_runs_with_the_node(self) -> None:
        settings = env.load(
            self.scratch.root, self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k")
        )
        engine = mock.MagicMock()
        engine.command.return_value.returncode = 0
        with mock.patch("tokencrate.session.prepare", return_value={}) as prepare:
            refused = TokenCrateError("igpu needs a render node")
            with (
                mock.patch("tokencrate.session.render_node", side_effect=refused),
                self.assertRaises(TokenCrateError),
            ):
                session.plan(settings, engine, None, "pi", "", self.scratch.project, feature_names="igpu")
            prepare.assert_not_called()
            with (
                mock.patch("tokencrate.session.render_node", return_value="/dev/dri/renderD128") as found,
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                launch = session.plan(settings, engine, None, "pi", "", self.scratch.project, feature_names="igpu")
            self.assertEqual([entry.name for entry in found.call_args.args[0]], ["display", "igpu"])
            self.assertIn("GPU render node: /dev/dri/renderD128, passed to the agent container.", stdout.getvalue())
            launch.run(engine, "tokencrate-agent-000000000000")
            self.assertEqual(engine.compose.call_args.kwargs["render_node"], "/dev/dri/renderD128")
            # The build needs no device.
            launch.build(engine)
            self.assertNotIn("render_node", engine.compose.call_args.kwargs)
            # A model service on the same GPU is a warning, not a refusal.
            self.assertNotIn("shares the AMD GPU", stderr.getvalue())
            settings = env.load(
                self.scratch.root,
                self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_DEVICE="amd"),
            )
            with (
                mock.patch("tokencrate.session.render_node", return_value="/dev/dri/renderD128"),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                session.plan(settings, engine, None, "pi", "", self.scratch.project, feature_names="igpu")
            self.assertIn(
                "TokenCrate: igpu shares the AMD GPU with a model service on amd: rendering and the model slow each "
                "other, and the model's memory (GTT on an integrated GPU) leaves less for rendering.\n",
                stderr.getvalue(),
            )
            # oh-my-pi has no features, so it never asks.
            with mock.patch("tokencrate.session.render_node", return_value="") as found:
                launch = session.plan(settings, engine, None, "omp", "", self.scratch.project)
            found.assert_called_once_with([])
            self.assertEqual(launch.render_node, "")


class JudgeAddressTests(unittest.TestCase):
    """A start with a route out reaches the judge by its address on the
    default network, never by name, and only while the judge runs; against
    a mocked engine, with the pre-flight proper mocked as in LaunchTests."""

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.engine = mock.MagicMock()
        self.engine.container_ids.return_value = ["judge-id"]
        self.engine.network_address.return_value = "10.89.0.4"
        llama_on_default_network(self.engine)
        prepared = mock.patch("tokencrate.session.prepare", return_value={})
        prepared.start()
        self.addCleanup(prepared.stop)

    def judge_arguments(self, *, server: str = "true", features: str = "judge", agent: str = "pi", **options) -> list:
        settings = env.load(
            self.scratch.root,
            self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_JUDGE_SERVER=server),
        )
        with contextlib.redirect_stderr(io.StringIO()):
            launch = session.plan(
                settings,
                self.engine,
                None,
                agent,
                "",
                self.scratch.project,
                feature_names=features if agent == "pi" else None,
                **options,
            )
        launch.run(self.engine, "tokencrate-agent-000000000000")
        args = self.engine.compose.call_args.args
        return [args[index + 1] for index, value in enumerate(args) if value == "-e" and "JUDGE" in args[index + 1]]

    def test_an_egress_start_gets_the_judge_address_on_the_default_network(self) -> None:
        self.assertEqual(self.judge_arguments(egress=True), ["TOKENCRATE_JUDGE_URL=http://10.89.0.4:8080"])
        self.engine.container_ids.assert_called_once_with("judge")
        self.assertEqual(other_addresses(self.engine), [mock.call("judge-id", "default")])
        # A browser UI with the judge feature and a route out is planned the same way.
        ui = mock.Mock(ui=mock.Mock(state=".ui-state"), render_node="")
        ui.name = "pi-web"
        self.assertEqual(self.judge_arguments(egress=True, ui=ui), ["TOKENCRATE_JUDGE_URL=http://10.89.0.4:8080"])

    def test_an_offline_start_keeps_the_name_and_asks_the_engine_nothing(self) -> None:
        self.assertEqual(self.judge_arguments(), [])
        self.engine.container_ids.assert_not_called()

    def test_without_a_running_judge_the_overlay_leaves_the_url_empty(self) -> None:
        for change, expected_engine_call in (
            ({"server": "false"}, False),
            ({"features": "coding"}, False),
            ({"agent": "omp"}, False),
            ({}, True),
        ):
            with self.subTest(change=change):
                self.engine.reset_mock()
                if expected_engine_call:
                    self.engine.container_ids.return_value = []
                self.assertEqual(self.judge_arguments(egress=True, **change), [])
                self.assertEqual(self.engine.container_ids.called, expected_engine_call)

    def test_only_an_ipv4_address_becomes_a_url(self) -> None:
        for address in ("", "judge", "judge.lan", "fe80::1", "10.89.0.4:8080", "10.89.0.256"):
            with self.subTest(address=address):
                self.engine.network_address.return_value = address
                self.assertEqual(self.judge_arguments(egress=True), [])
        self.engine.container_ids.return_value = ["one", "two"]
        self.engine.network_address.return_value = "10.89.0.4"
        self.assertEqual(self.judge_arguments(egress=True), [], "two running judges give no single address")


class MemorySessionTests(unittest.TestCase):
    """`agent pi --memory`: the store's bind, the memory server's bank and
    approval for an offline session, and the refusals, against a mocked
    engine (the pre-flight proper is mocked as in LaunchTests)."""

    PROFILE = "qwen3.8-27b-q4-mtp-2x128k"

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.engine = mock.MagicMock()
        self.engine.command.return_value.returncode = 0
        llama_on_default_network(self.engine)
        prepared = mock.patch("tokencrate.session.prepare", return_value={})
        prepared.start()
        self.addCleanup(prepared.stop)

    def plan(self, scope: str, features: str = "memory,hindsight", *, server: str = "true", **options):
        settings = env.load(
            self.scratch.root,
            self.scratch.environment(
                LLM_DEFAULT_PROFILE=self.PROFILE, LLM_MEMORY_SERVER=server, **options.pop("env", {})
            ),
        )
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            launch = session.plan(
                settings,
                self.engine,
                None,
                "pi",
                "",
                self.scratch.project,
                feature_names=features,
                memory=scope,
                **options,
            )
        launch.run(self.engine, "tokencrate-agent-000000000000")
        return settings, launch, self.engine.compose.call_args.args, stderr.getvalue()

    def test_project_memory_binds_the_homes_store_and_approves_the_project_for_the_server(self) -> None:
        settings, launch, run, stderr = self.plan("project")
        store = launch.home / agenthome.MEMORY_DIRECTORY
        self.assertTrue(store.is_dir())
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)
        bank = f"tokencrate::{launch.home.name}"
        self.assertEqual(
            run[run.index("--name") + 2 : run.index("agent-pi")],
            (
                "-v",
                f"{store}:/home/agent/.pi/agent/memory",
                "-e",
                f"HINDSIGHT_BANK_ID={bank}",
                "-e",
                f"HINDSIGHT_OPT_IN_PATHS={self.scratch.project}",
            ),
        )
        self.assertEqual(stderr, "")

    def test_global_memory_is_one_store_and_one_bank_for_every_project(self) -> None:
        settings, _launch, run, _stderr = self.plan("global")
        store = settings.agents_dir / "pi" / agenthome.GLOBAL_MEMORY
        self.assertIn(f"{store}:/home/agent/.pi/agent/memory", run)
        self.assertIn("HINDSIGHT_BANK_ID=tokencrate::global", run)
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)

    def test_without_a_reachable_server_only_the_store_is_bound(self) -> None:
        for server, options, ids, address, why in (
            ("false", {}, [], "", "LLM_MEMORY_SERVER is false"),
            ("false", {"egress": True}, ["server-id"], "10.89.3.2", "LLM_MEMORY_SERVER is false"),
            ("true", {"egress": True}, [], "10.89.3.2", session.NO_MEMORY_SERVER),
            ("true", {"egress": True}, ["one", "two"], "10.89.3.2", session.NO_MEMORY_SERVER),
            ("true", {"egress": True}, ["server-id"], "", session.NO_MEMORY_SERVER),
            ("true", {"egress": True}, ["server-id"], "hindsight", session.NO_MEMORY_SERVER),
        ):
            with self.subTest(why=why, ids=ids, address=address):
                self.engine.container_ids.return_value = ids
                self.engine.network_address.return_value = address
                _settings, launch, run, stderr = self.plan("project", server=server, **options)
                self.assertIn(f"{launch.home / agenthome.MEMORY_DIRECTORY}:/home/agent/.pi/agent/memory", run)
                self.assertFalse(any(argument.startswith("HINDSIGHT_") for argument in run))
                self.assertFalse(self.engine.compose.call_args.kwargs["memory_network"])
                self.assertIn(f"the hindsight feature stays inert in this session: {why}.", stderr)
        # pi-memory alone needs no server and gets no hindsight variable.
        _settings, _launch, run, stderr = self.plan("project", "memory")
        self.assertFalse(any(argument.startswith("HINDSIGHT_") for argument in run))
        self.assertEqual(stderr, "")

    def test_a_session_with_a_route_out_gets_the_server_by_address_and_a_warning(self) -> None:
        keys = self.scratch.tmp / "keys.env"
        keys.write_text("A_API_KEY=x\n")
        keys.chmod(0o600)
        self.engine.container_ids.return_value = ["server-id"]
        self.engine.network_address.return_value = "10.89.3.2"
        for options in (
            {"egress": True},
            {"cloud": True, "env": {"LLM_CLOUD_KEYS_FILE": str(keys)}},
        ):
            with self.subTest(options=options):
                self.engine.network_address.reset_mock()
                cloud = "cloud" in options
                _settings, launch, run, stderr = self.plan("project", **options)
                self.assertEqual(other_addresses(self.engine), [mock.call("server-id", "memory")])
                compose = self.engine.compose.call_args.kwargs
                self.assertTrue(compose["egress"])
                self.assertTrue(compose["memory_network"])
                self.assertEqual(compose["TOKENCRATE_MEMORY_ADDRESS"], "10.89.3.2")
                self.assertIn(f"HINDSIGHT_BANK_ID=tokencrate::{launch.home.name}", run)
                self.assertIn(f"HINDSIGHT_OPT_IN_PATHS={self.scratch.project}", run)
                self.assertIn("every project's Hindsight bank", stderr)
                self.assertNotIn("stays inert", stderr)
                self.assertEqual("go to the cloud model" in stderr, cloud, stderr)

    def test_an_offline_session_reaches_the_server_by_name_and_joins_no_other_network(self) -> None:
        _settings, _launch, run, stderr = self.plan("project")
        self.engine.network_address.assert_not_called()
        self.assertFalse(self.engine.compose.call_args.kwargs["memory_network"])
        self.assertIn(f"HINDSIGHT_OPT_IN_PATHS={self.scratch.project}", run)
        self.assertEqual(stderr, "")

    def test_only_a_session_that_asked_for_memory_joins_the_memory_network(self) -> None:
        self.engine.container_ids.return_value = ["server-id"]
        self.engine.network_address.return_value = "10.89.3.2"
        for scope, features in (("", "hindsight"), ("project", "memory")):
            with self.subTest(scope=scope, features=features):
                self.plan(scope, features, egress=True)
                self.assertFalse(self.engine.compose.call_args.kwargs["memory_network"])

    def test_a_cloud_session_is_told_where_the_store_goes(self) -> None:
        keys = self.scratch.tmp / "keys.env"
        keys.write_text("A_API_KEY=x\n")
        keys.chmod(0o600)
        _settings, _launch, run, stderr = self.plan(
            "global", "memory", cloud=True, env={"LLM_CLOUD_KEYS_FILE": str(keys)}
        )
        self.assertIn("what the global memory puts in a prompt, notes and recalled memories, go to the cloud", stderr)
        self.assertFalse(any(argument.startswith("HINDSIGHT_") for argument in run))

    def test_a_session_with_a_route_out_is_warned_about_the_global_store(self) -> None:
        warning = "the global memory store holds every project's notes, and this session has a route out"
        for memory, egress, expected in (("global", True, True), ("global", False, False), ("project", True, False)):
            with self.subTest(memory=memory, egress=egress):
                _settings, _launch, _run, stderr = self.plan(memory, "memory", egress=egress)
                self.assertEqual(warning in stderr, expected, stderr)

    def test_refusals_come_before_the_pre_flight(self) -> None:
        settings = env.load(
            self.scratch.root, self.scratch.environment(LLM_DEFAULT_PROFILE=self.PROFILE, LLM_MEMORY_SERVER="true")
        )
        project = self.scratch.project
        with self.assertRaisesRegex(TokenCrateError, "^--memory needs the memory or hindsight feature"):
            session.plan(settings, self.engine, None, "pi", "", project, feature_names="coding", memory="project")
        # The server extracts with the default profile; another one would
        # swap the model at every extraction. Without the server the
        # profile is free.
        for egress in (False, True):
            with (
                self.subTest(egress=egress),
                self.assertRaisesRegex(
                    TokenCrateError, "^the memory server extracts memories with LLM_DEFAULT_PROFILE"
                ),
            ):
                session.plan(
                    settings,
                    self.engine,
                    None,
                    "pi",
                    "ci-small",
                    project,
                    feature_names="hindsight",
                    memory="project",
                    egress=egress,
                )
        session.prepare.assert_not_called()
        with contextlib.redirect_stderr(io.StringIO()):
            session.plan(
                settings, self.engine, None, "pi", "ci-small", project, feature_names="memory", memory="project"
            )
        # A linked store is refused like a linked home.
        store = session.agent_home_directory(settings, "pi", project) / agenthome.MEMORY_DIRECTORY
        store.rmdir()
        store.symlink_to(self.scratch.tmp)
        with self.assertRaisesRegex(TokenCrateError, "is a symbolic link"):
            session.plan(settings, self.engine, None, "pi", "", project, feature_names="memory", memory="project")

    def test_the_cli_takes_a_scope_and_refuses_memory_for_omp(self) -> None:
        project = str(self.scratch.project)
        refused = self.scratch.run("agent", "omp", "--dir", project, "--memory", "project")
        self.assertEqual(refused.returncode, 1)
        self.assertIn(session.MEMORY_IS_PI_ONLY, refused.stderr)
        refused = self.scratch.run("agent", "pi", "--dir", project, "--memory", "everything")
        self.assertIn("--memory requires project or global", refused.stderr)


class CloudSessionTests(unittest.TestCase):
    """What a user observes from bin/tokencrate, through the fake engine,
    which prints the credential variables it sees and the keys file's path
    (from the `-v` of the `run`)."""

    PROFILE = "qwen3.8-27b-q4-mtp-2x128k"

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.scratch.render_fixture(self.PROFILE)
        self.project = str(self.scratch.project)
        self.keys = self.scratch.tmp / "cloud-keys.env"
        self.keys.write_text("ANTHROPIC_API_KEY=sk-ant-test\n")
        self.keys.chmod(0o600)
        self.running = {"FAKE_ENGINE_LLAMA_RUNNING": "true", "LLM_CLOUD_KEYS_FILE": str(self.keys)}

    def run_cli(self, *arguments: str, **overrides: str):
        return self.scratch.run(*arguments, **{**self.running, **overrides})

    def expect_failure(self, expected: str, *arguments: str, **overrides: str) -> None:
        result = self.run_cli(*arguments, **overrides)
        self.assertNotEqual(result.returncode, 0, f"unexpectedly succeeded: {arguments}\n{result.stdout}")
        self.assertIn(expected, result.stdout + result.stderr)

    def succeed(self, *arguments: str, **overrides: str) -> str:
        result = self.run_cli(*arguments, **overrides)
        self.assertEqual(result.returncode, 0, f"{arguments} failed:\n{result.stdout}{result.stderr}")
        return result.stdout + result.stderr

    def agent(self, *flags: str) -> tuple[str, ...]:
        return ("agent", "pi", "--profile", self.PROFILE, "--dir", self.project, *flags)

    def test_without_cloud_a_session_stays_local_whatever_is_configured(self) -> None:
        for flags, overlay in (((), False), (("--egress",), True)):
            with self.subTest(flags=flags):
                output = self.succeed(*self.agent(*flags))
                self.assertIn("env_keys= key_file= ", output)
                self.assertEqual("compose.agent-egress.yaml" in output, overlay)
                self.assertNotIn("TOKENCRATE_CLOUD", output)
                self.assertNotIn("offers the cloud provider", output)

    def test_cloud_mounts_the_keys_file_read_only_names_the_container_and_implies_egress(self) -> None:
        output = self.succeed(*self.agent("--cloud"))
        self.assertIn("compose.agent-egress.yaml", output)
        self.assertIn(f"this session offers the cloud providers keyed in {self.keys}", output)
        self.assertIn("every process in the session can read the keys", output)
        # Only the `run` mounts the file, with its own `-v`; the build before
        # it sees none, and no key is ever in the engine's environment.
        self.assertIn(f"env_keys= key_file={self.keys} ", output)
        self.assertRegex(
            output,
            rf"run --rm -T --name tokencrate-agent-[0-9a-f]{{12}} -v {self.keys}:{session.KEYS_MOUNT_TARGET}:ro "
            "-e TOKENCRATE_CLOUD=1 agent-pi pi",
        )
        self.assertNotIn("sk-ant-test", output)

    def test_the_terminal_is_attached_only_when_the_session_runs_in_one(self) -> None:
        # Under a pipe (a script, cron, CI) Compose gets -T and attaches no
        # terminal, which would otherwise stop a background job on SIGTTOU;
        # a session started from a terminal keeps it.
        piped = self.succeed(*self.agent(), "--", "-p", "hi")
        session_run = r"run --rm {} --name tokencrate-agent-[0-9a-f]{{12}} agent-pi pi -p hi"
        self.assertRegex(piped, r"compose stdin=(?!tty).*" + session_run.format("-T"))
        on_terminal = self.on_a_terminal()
        self.assertRegex(on_terminal, r"compose stdin=tty .*" + session_run.format("").replace("  ", " "))

    def test_a_terminal_the_wrapper_may_not_read_is_kept_from_the_engine(self) -> None:
        # `timeout` moves itself and the wrapper into a new process group
        # (unless it is already a group leader, which a shell's job or an
        # exec makes it; hence the `sh -c` with a second command, so the
        # shell forks): the terminal's foreground group is another one, so
        # Compose gets -T and the engine gets /dev/null on stdin instead of
        # the terminal it would read from and stop the job with SIGTTIN.
        tool_path(Path(self.scratch.tools), "sh", "timeout")
        on_terminal = self.on_a_terminal("sh", "-c", 'timeout 60 "$@"; exit $?', "sh")
        self.assertRegex(
            on_terminal, r"compose stdin=devnull .*run --rm -T --name tokencrate-agent-[0-9a-f]{12} agent-pi pi -p hi"
        )

    def on_a_terminal(self, *prefix: str) -> str:
        """Run `agent pi -- -p hi` on a pseudo-terminal, optionally behind a
        command such as `timeout`, and return what the terminal showed."""
        pid, fd = pty.fork()
        if pid == 0:  # pragma: no cover - the child execs or dies
            try:
                os.chdir(self.scratch.root)
                command = [*prefix, sys.executable, "-m", "tokencrate", *self.agent(), "--", "-p", "hi"]
                os.execvpe(command[0], command, self.scratch.environment(**self.running))
            finally:
                os._exit(127)
        chunks = []
        while True:
            try:
                data = os.read(fd, 65536)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
        os.close(fd)
        _, status = os.waitpid(pid, 0)
        on_terminal = b"".join(chunks).decode(errors="replace")
        self.assertEqual(os.waitstatus_to_exitcode(status), 0, on_terminal)
        return on_terminal

    def test_cloud_refuses_before_the_session_without_a_usable_file(self) -> None:
        self.keys.unlink()
        self.expect_failure("no cloud keys file at", *self.agent("--cloud"))
        self.expect_failure("no cloud keys file at", "ui", "pi-web", "--dir", self.project, "--cloud")
        self.expect_failure("--cloud is only valid with agent or ui", "bench", "--cloud")
        self.expect_failure("--egress is only valid with smoke --agent, agent, or ui", "bench", "--egress")
        # oh-my-pi reads provider settings from the project's .env files;
        # refused before the file is looked at.
        refused = self.run_cli("agent", "omp", "--profile", self.PROFILE, "--dir", self.project, "--cloud")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--cloud applies to pi only", refused.stderr)

    def test_a_cloud_ui_mounts_the_keys_file_into_the_ui_container_alone(self) -> None:
        # The same run arguments as a terminal session, on the UI container's
        # `run` and under the overlay; the forwarder's `run` gets neither.
        common = {"FAKE_ENGINE_UI": "pi-web", "FAKE_ENGINE_UI_PORT": str(self.scratch.ui_port)}
        port = str(self.scratch.ui_port)
        with self.scratch.ui_listener():
            output = self.succeed(
                "ui", "pi-web", "--profile", self.PROFILE, "--dir", self.project, "--port", port, "--cloud", **common
            )
        self.assertIn(f"this session offers the cloud providers keyed in {self.keys}", output)
        ui_run, forward_run = (line for line in output.splitlines() if " run --detach " in line)
        self.assertIn("--file compose.agent-egress.yaml --file compose.agent-llama.yaml --profile ui", ui_run)
        self.assertRegex(
            ui_run,
            r"run --detach --no-deps -T --name tokencrate-ui-pi-web "
            + re.escape(f"-v {self.keys}:{session.KEYS_MOUNT_TARGET}:ro -e TOKENCRATE_CLOUD=1 agent-ui"),
        )
        self.assertIn(f"key_file={self.keys} ", ui_run)
        self.assertIn("key_file= ", forward_run)
        self.assertNotIn("TOKENCRATE_CLOUD", forward_run)
        self.assertNotIn("compose.agent-egress.yaml", forward_run)
        self.assertNotIn("sk-ant-test", output)

    def test_the_containment_check_carries_no_key(self) -> None:
        for flags in ((), ("--egress",)):
            with self.subTest(flags=flags):
                check = self.succeed("smoke", "--agent", "pi", "--profile", self.PROFILE, *flags)
                self.assertEqual("compose.agent-egress.yaml" in check, bool(flags))
                self.assertIn("env_keys= key_file= ", check)
                self.assertNotIn("TOKENCRATE_CLOUD", check)
        self.expect_failure("--egress applies to smoke --agent", "smoke", "--egress", "--profile", self.PROFILE)


class SessionReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def test_a_failed_build_cannot_advertise_a_new_profile_to_an_old_router(self) -> None:
        settings = env.load(self.scratch.root, self.scratch.environment(LLM_DEFAULT_PROFILE="ci-small"))
        for kind in ("weights", "profiles"):
            shutil.copy(SOURCE_ROOT / "tests/fixtures" / kind / "ci-small.toml", settings.config_dir / kind)
        configuration = profiles.load(settings.config_dir, 999999)
        for entry in configuration.weights_catalog["ci-small"].files:
            path = settings.weights_dir / entry.destination
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        engine = mock.MagicMock()
        engine.name = "podman"
        engine.running_llama_id.return_value = "old-router"
        engine.network_document.return_value = None
        with contextlib.redirect_stdout(io.StringIO()):
            runtime.render(settings, configuration)
        engine.command.return_value.stdout = runtime.config_digest(settings)
        session.require_session_ready(settings, engine, configuration, "ci-small")
        added = dataclasses.replace(next(p for p in configuration.profiles if p.name == "ci-small"), name="ci-added")
        configuration = dataclasses.replace(configuration, profiles=configuration.profiles + (added,))
        shutil.copy(settings.config_dir / "profiles/ci-small.toml", settings.config_dir / "profiles/ci-added.toml")
        engine.compose.side_effect = TokenCrateError("injected build failure")
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(TokenCrateError, "injected build failure"),
        ):
            runtime.start_stack(settings, engine, configuration, 1)
        self.assertIn("ci-added", profiles.rendered_model_ids(settings.build_dir))
        with self.assertRaisesRegex(TokenCrateError, "running llama configuration differs"):
            session.require_session_ready(settings, engine, configuration, "ci-added")
        engine.command.return_value.stdout = runtime.config_digest(settings)
        session.require_session_ready(settings, engine, configuration, "ci-added")


if __name__ == "__main__":
    unittest.main()
