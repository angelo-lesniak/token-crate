"""Project-directory rules, the keys file, the one pre-flight and its
launches, session readiness, and the per-project agent home."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import pty
import re
import shutil
import signal
import stat
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.support import SOURCE_ROOT, Scratch, tool_path
from tokencrate import TokenCrateError, agenthome, agents, env, keyfiles, profiles, publish, runtime, session
from tokencrate.features import Feature

LLAMA_ADDRESS = "10.89.0.3"
# The session of a proxied start, as `Launch.session` yields it.
PROXY = session.SessionProxy("tokencrate-proxy-agent-x", "tokencrate_session-agent-x", "10.90.0.2", "10.90.0.1")
# What `session.prepare` returns for a start, where a test mocks it.
PREPARED = {"TOKENCRATE_PROFILE": "p", "TOKENCRATE_FEATURES_TAG": "0123456789ab"}


def built_names(building: mock.Mock) -> list[str]:
    """The images a mocked `images.build` was asked for, without their tags."""
    return [call.args[1].name.removeprefix("tokencrate/").partition(":")[0] for call in building.call_args_list]


def llama_on_default_network(engine: mock.MagicMock) -> None:
    """The mocked engine's running llama container answers LLAMA_ADDRESS on
    the default network, at its forwarder's address (llama-forward), and an
    address of its own on `agents`, where an offline session's relay sits;
    every other service and container keeps the return value a test gives
    container_ids and network_address."""
    engine.running_llama_id.return_value = "llama-id"
    engine.container_ids.side_effect = lambda service, **_: (
        [f"{service}-id"] if service in ("llama", "llama-forward") else mock.DEFAULT
    )
    found = {("llama-forward-id", "default"): LLAMA_ADDRESS, ("llama-id", "agents"): "10.89.1.3"}
    engine.network_address.side_effect = lambda cid, network: found.get((cid, network), mock.DEFAULT)


def other_addresses(engine: mock.MagicMock) -> list:
    """The network_address calls besides the one for llama's address."""
    return [call for call in engine.network_address.call_args_list if call.args[0] != "llama-forward-id"]


def judge_lookups(engine: mock.MagicMock) -> list:
    """The container_ids calls for the judge and its forwarder."""
    return [call for call in engine.container_ids.call_args_list if call.args[0].startswith("judge")]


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


class CloudKeysFileTests(unittest.TestCase):
    """The key files a session's copies come from: their checks."""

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

    def test_a_file_that_group_or_others_may_open_is_refused(self) -> None:
        # B-010: read or write by group or others; one line naming chmod 600.
        # The start's copies read the file and check the mode they opened.
        settings = self.settings()
        project = self.scratch.project

        def cloud(settings: env.Settings, project: Path) -> Path:
            keys = session.cloud_keys_file(settings, project)
            session.session_copies(settings, project, session.allowlists.resolve(settings.root, "openai"), keys)
            return keys

        def git(settings: env.Settings, project: Path) -> Path | None:
            session.session_copies(settings, project, session.allowlists.resolve(settings.root, "github"))
            return session.git_tokens_file(settings, project)

        for path, check, label in (
            (settings.cloud_keys_file, cloud, "the cloud keys file"),
            (settings.git_tokens_file, git, "the Git tokens file"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("OPENAI_API_KEY=sk\n" if "cloud" in label else "GIT_TOKEN_GITHUB_COM=dummy\n")
            for mode in (0o644, 0o640, 0o604, 0o620, 0o602, 0o660, 0o610):
                with self.subTest(label=label, mode=oct(mode)):
                    path.chmod(mode)
                    message = f"{label} {path} is open to group or others (mode {mode:04o}); run: chmod 600 {path}"
                    with self.assertRaises(TokenCrateError) as caught:
                        check(settings, project)
                    self.assertEqual(str(caught.exception), message)
            for mode in (0o600, 0o400, 0o700):
                with self.subTest(label=label, mode=oct(mode)):
                    path.chmod(mode)
                    self.assertEqual(check(settings, project), path)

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

    def test_the_git_tokens_file_has_the_same_checks_and_may_be_missing(self) -> None:
        settings = self.settings()
        self.assertIsNone(session.git_tokens_file(settings, self.scratch.project))
        path = settings.git_tokens_file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.mkdir()
        with self.assertRaisesRegex(TokenCrateError, "the Git tokens file is not a regular file"):
            session.git_tokens_file(settings, self.scratch.project)
        path.rmdir()
        path.write_text("GIT_TOKEN_GITHUB_COM=dummy\n")
        path.chmod(0o600)
        self.assertEqual(session.git_tokens_file(settings, self.scratch.project), path)
        odd = self.scratch.tmp / "a,b.env"
        odd.write_text("")
        odd.chmod(0o600)
        with self.assertRaisesRegex(TokenCrateError, "the Git tokens file path contains ':' or ','"):
            session.git_tokens_file(self.settings(LLM_GIT_TOKENS_FILE=str(odd)), self.scratch.project)
        for label, directory in (
            ("the project", self.scratch.project),
            ("the agents directory", self.scratch.storage / "agents"),
            ("the services directory", self.scratch.root / "services"),
        ):
            with self.subTest(label=label):
                directory.mkdir(parents=True, exist_ok=True)
                inside = directory / "git-tokens.env"
                inside.write_text("")
                inside.chmod(0o600)
                with self.assertRaisesRegex(TokenCrateError, f"the Git tokens file lies inside {label}"):
                    session.git_tokens_file(self.settings(LLM_GIT_TOKENS_FILE=str(inside)), self.scratch.project)
                inside.unlink()
        # A project that contains the file is refused, as for the keys file.
        secrets = self.scratch.home / "work" / "secrets"
        secrets.mkdir(parents=True)
        (secrets / "git-tokens.env").write_text("")
        with self.assertRaisesRegex(TokenCrateError, "contains or lies inside the Git tokens file"):
            session.resolve_project_directory(
                self.settings(LLM_GIT_TOKENS_FILE=str(secrets / "git-tokens.env")), str(secrets)
            )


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
        self.engine.settings = self.settings
        self.engine.command.return_value.returncode = 0
        llama_on_default_network(self.engine)
        self.prepared = mock.patch("tokencrate.session.prepare", return_value=dict(PREPARED))
        self.prepared.start()
        self.addCleanup(self.prepared.stop)
        # Whether an image needs a build is tests/test_images.py's.
        building = mock.patch("tokencrate.images.build")
        self.building = building.start()
        self.addCleanup(building.stop)
        # The sweep before each start has tests of its own (tests/test_stale.py),
        # and so do the model services' findings (SessionProxyTests).
        for patched in (mock.patch("tokencrate.stale.sweep"), mock.patch("tokencrate.agents.model_findings")):
            patched.start()
            self.addCleanup(patched.stop)

    def run_arguments(self, index: int) -> tuple[str, ...]:
        return self.engine.compose.call_args_list[index].args

    def in_session(self):
        """The session network and proxy of every terminal start, which
        SessionProxyTests take apart, as `Launch.session` yields them."""
        return mock.patch.object(session.Launch, "session", return_value=contextlib.nullcontext(PROXY))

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
        self.engine.compose.side_effect = KeyboardInterrupt()
        with (
            self.assertRaises(KeyboardInterrupt),
            mock.patch.object(agents, "terminal_is_ours", return_value=True),
            self.in_session(),
        ):
            agents.run_agent(
                self.settings,
                self.engine,
                None,
                "pi",
                profile="",
                project_dir=str(self.scratch.project),
                egress="",
                arguments=["-p", "hi"],
            )
        [run] = self.engine.compose.call_args_list
        self.assertEqual(built_names(self.building), ["agent-pi", "session-proxy"])
        name = run.args[run.args.index("--name") + 1]
        self.assertRegex(name, r"^tokencrate-agent-[0-9a-f]{12}$")
        self.assertEqual(run.args, ("run", "--rm", "--name", name, "agent-pi", "pi", "-p", "hi"))
        # Offline too, the session sits on its own network beside its relay.
        self.assertEqual(
            run.kwargs,
            {
                "compose_profiles": ("agent-pi",),
                "overlays": ("agent-session", "agent-llama"),
                "render_node": "",
                "check": False,
                "stdin": None,
                **PREPARED,
                "TOKENCRATE_SESSION_NETWORK": PROXY.network_name,
                "TOKENCRATE_LLAMA_ADDRESS": PROXY.address,
            },
        )
        self.engine.command.assert_called_once_with("stop", "--time", "5", name, capture=True, check=False)
        # Neither the pre-flight nor the session holds the stack lock.
        self.engine.lock.assert_not_called()

    def test_a_session_with_a_forward_proxy_prints_its_egress_on_stderr_when_it_ends(self) -> None:
        project = session.resolve_project_directory(self.settings, str(self.scratch.project))
        log = self.settings.agents_dir / "egress" / agenthome.agent_home_name(project) / "agent-000000000000.jsonl"
        log.parent.mkdir(parents=True)

        def request(host: str, result: str) -> str:
            fields = {"time": "1796766298.465", "method": "CONNECT", "host": host, "port": "443"}
            fields.update(status="200", result=result, sent="1500", received="2500")
            return json.dumps(fields) + "\n"

        # A start of the same name appends: its earlier lines are not this session's.
        log.write_text(request("earlier.example", "TCP_TUNNEL"), encoding="utf-8")

        def compose(*args: str, **_kwargs: object) -> mock.Mock:
            if args[0] == "run":
                with log.open("a", encoding="utf-8") as handle:
                    handle.write(request("example.com", "TCP_TUNNEL") + request("localtest.me", "TCP_DENIED"))
            return mock.Mock(returncode=3)

        self.engine.compose.side_effect = compose
        with (
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            mock.patch.object(agents.secrets, "token_hex", return_value="000000000000"),
            mock.patch.object(agents, "terminal_is_ours", return_value=False),
            self.in_session(),
        ):
            status = agents.run_agent(
                self.settings,
                self.engine,
                None,
                "pi",
                profile="",
                project_dir=str(self.scratch.project),
                egress="report",
                arguments=["--mode", "rpc"],
            )
        # The agent's status, and its stdout untouched.
        self.assertEqual((status, stdout.getvalue()), (3, ""))
        text = stderr.getvalue()
        self.assertIn(
            "TokenCrate: this session's egress through its proxy, 3.0 kB sent and 5.0 kB received:\n"
            "  reached 1 host:\n    example.com  4.0 kB\n"
            f"  refused 1 host, 1 request:\n    localtest.me  1 request\n  log: {log}\n",
            text,
        )
        self.assertNotIn("earlier.example", text)
        # A log that went away is one line naming it, and the status stays.
        log.unlink()
        with (
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            mock.patch.object(agents.secrets, "token_hex", return_value="000000000000"),
            mock.patch.object(agents, "terminal_is_ours", return_value=False),
            mock.patch.object(agents, "log_size", return_value=0),
            mock.patch.object(session.Launch, "session", return_value=contextlib.nullcontext(PROXY)),
        ):
            self.engine.compose.side_effect = lambda *args, **_: mock.Mock(returncode=0)
            status = agents.run_agent(
                self.settings,
                self.engine,
                None,
                "pi",
                profile="",
                project_dir=str(self.scratch.project),
                egress="report",
                arguments=[],
            )
        self.assertEqual(status, 0)
        self.assertEqual(
            stderr.getvalue().splitlines()[-1], f"TokenCrate: this session's proxy log could not be read: {log}"
        )

    def test_a_replaced_log_is_read_whole_and_a_second_interrupt_keeps_the_status(self) -> None:
        log = self.settings.agents_dir / "egress" / agenthome.agent_home_name(self.scratch.project) / "agent-x.jsonl"
        log.parent.mkdir(parents=True)
        line = {"time": "1796766298.465", "method": "CONNECT", "host": "example.com", "port": "443"}
        line.update(status="200", result="TCP_TUNNEL", sent="10", received="20")
        log.write_text(json.dumps(line) + "\n", encoding="utf-8")
        # Shorter than where the session started: replaced, so read whole.
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            agents.egress_summary(self.settings, log, log.stat().st_size + 100)
        self.assertIn("reached 1 host:\n    example.com", stderr.getvalue())
        with (
            mock.patch.object(agents.egresslog, "session_lines", side_effect=KeyboardInterrupt),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            agents.egress_summary(self.settings, log, 0)

    def test_only_a_start_with_a_forward_proxy_has_a_proxy_log(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            offline = session.plan(self.settings, self.engine, None, "pi", "", self.scratch.project)
            report = session.plan(self.settings, self.engine, None, "pi", "", self.scratch.project, egress="report")
        self.assertIsNone(offline.log("tokencrate-agent-000000000000"))
        self.assertEqual(report.log("tokencrate-agent-000000000000"), report.logs / "agent-000000000000.jsonl")

    def test_a_session_whose_proxy_did_not_start_prints_no_egress(self) -> None:
        failed = mock.MagicMock()
        failed.__enter__.side_effect = TokenCrateError("the session proxy did not listen")
        with (
            contextlib.redirect_stderr(io.StringIO()) as stderr,
            mock.patch.object(session.Launch, "session", return_value=failed),
            self.assertRaisesRegex(TokenCrateError, "did not listen"),
        ):
            agents.run_agent(
                self.settings,
                self.engine,
                None,
                "pi",
                profile="",
                project_dir=str(self.scratch.project),
                egress="report",
                arguments=[],
            )
        self.assertNotIn("egress", stderr.getvalue())

    def test_the_check_names_its_container_and_removes_its_scratch_after_the_stop(self) -> None:
        order: list[str] = []
        self.engine.compose.side_effect = KeyboardInterrupt()
        self.engine.command.side_effect = lambda *args, **kwargs: order.append(args[0]) or mock.Mock(returncode=0)
        with (
            mock.patch.object(agents.shutil, "rmtree", side_effect=lambda *a, **k: order.append("rmtree")) as rmtree,
            self.assertRaises(KeyboardInterrupt),
            self.in_session(),
        ):
            agents.agent_check(self.settings, self.engine, None, "pi", "", ui_targets="tokencrate-ui-x:8504")
        # The scratch project, then a session proxy's log of it.
        self.assertEqual(order, ["stop", "rmtree", "rmtree"])
        scratch = Path(rmtree.call_args_list[0].args[0])
        self.assertTrue(str(scratch.name).startswith("tokencrate-agent-check-"))
        self.assertEqual(rmtree.call_args_list[1].args[0].parent, self.settings.agents_dir / "egress")
        shutil.rmtree(scratch, ignore_errors=True)
        [run] = self.engine.compose.call_args_list
        name = run.args[run.args.index("--name") + 1]
        self.assertRegex(name, r"^tokencrate-agent-check-[0-9a-f]{12}$")
        self.assertEqual(run.args[:4], ("run", "--rm", "--no-deps", "-T"))
        self.assertIn("TOKENCRATE_UI_TARGETS=tokencrate-ui-x:8504", run.args)
        self.assertIn(f"TOKENCRATE_AGENTS_GATEWAY={PROXY.gateway}", run.args)
        self.assertEqual(run.args[-2:], ("agent-pi", "/usr/local/bin/tokencrate-agent-check"))
        self.assertEqual(run.kwargs["check"], False)
        self.engine.lock.assert_called_once_with("smoke --agent")

    def test_cloud_mounts_the_keys_on_every_run(self) -> None:
        keys = self.scratch.tmp / "keys.env"
        keys.write_text("A_API_KEY=x\n")
        keys.chmod(0o600)
        settings = env.load(
            self.scratch.root,
            self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_CLOUD_KEYS_FILE=str(keys)),
        )
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            launch = session.plan(
                settings, self.engine, None, "pi", "", self.scratch.project, egress="report", cloud=True
            )
        self.assertEqual(launch.access, "report")
        self.assertEqual(launch.keys, keys)
        self.assertEqual([(copy.filename, copy.names) for copy in launch.copies], [("cloud-keys", ("A_API_KEY",))])
        self.assertIn(f"this session gets every line of {keys}", stderr.getvalue())
        launch.run(self.engine, "tokencrate-agent-000000000000", "-e", "X=1", detach=True, proxy=PROXY)
        private = keyfiles.private_directory(
            session.session_names(settings.build_dir, "tokencrate-agent-000000000000").directory
        )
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
                "-e",
                "TOKENCRATE_CLOUD=1",
                "-e",
                "TOKENCRATE_EGRESS_REPORT=1",
                "-v",
                f"{private}/cloud-keys:{session.KEYS_MOUNT_TARGET}:ro",
                "agent-pi",
            ),
        )
        self.assertEqual(
            self.engine.compose.call_args.kwargs["overlays"],
            ("agent-session", "agent-filtered", "agent-llama"),
        )
        self.assertEqual(self.engine.compose.call_args.kwargs["check"], True)

    def test_all_is_retired_for_every_start(self) -> None:
        for egress in ("all", "all,pypi", "report,all"):
            with self.subTest(egress=egress), self.assertRaisesRegex(TokenCrateError, "report is the widest mode"):
                session.plan(self.settings, self.engine, None, "pi", "", self.scratch.project, egress=egress)

    def test_a_route_out_without_an_address_for_the_model_server_is_refused(self) -> None:
        for address in ("", "llama", "fe80::1"):
            with self.subTest(address=address):
                self.engine.network_address.side_effect = None
                self.engine.network_address.return_value = address
                with (
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaisesRegex(TokenCrateError, "llama service has no IPv4 address on the default"),
                ):
                    session.plan(self.settings, self.engine, None, "pi", "", self.scratch.project, egress="report")

    def test_without_a_model_server_a_relay_asks_for_no_llama_address(self) -> None:
        settings = env.load(self.scratch.root, self.scratch.environment(LLM_MODEL_SERVER="false"))
        with contextlib.redirect_stderr(io.StringIO()):
            launch = session.plan(settings, self.engine, None, "pi", "", self.scratch.project, egress="report")
        launch.run(self.engine, "tokencrate-agent-000000000000", proxy=PROXY)
        self.engine.running_llama_id.assert_not_called()
        self.assertEqual(launch.relays, ())
        self.assertEqual(self.engine.compose.call_args.kwargs["overlays"], ("agent-session", "agent-filtered"))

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
        llama_on_default_network(engine)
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
            launch.run(engine, "tokencrate-agent-000000000000", proxy=PROXY)
            self.assertEqual(engine.compose.call_args.kwargs["render_node"], "/dev/dri/renderD128")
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
            # No feature selected, so nothing asks.
            with mock.patch("tokencrate.session.render_node", return_value="") as found:
                launch = session.plan(settings, engine, None, "pi", "", self.scratch.project, feature_names="")
            found.assert_called_once_with([])
            self.assertEqual(launch.render_node, "")


class JudgeAddressTests(unittest.TestCase):
    """A terminal start with a session proxy has the judge relayed at its
    forwarder's address on the default network, never by name, and only
    while the judge runs; against a mocked engine, with the pre-flight
    proper mocked as in LaunchTests. The judge and its forwarder share one
    mocked ID."""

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

    def judge_relays(self, *, server: str = "true", features: str = "judge", **options) -> list:
        settings = env.load(
            self.scratch.root,
            self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_JUDGE_SERVER=server),
        )
        options.setdefault("egress", "report")
        with contextlib.redirect_stderr(io.StringIO()):
            launch = session.plan(
                settings, self.engine, None, "pi", "", self.scratch.project, feature_names=features, **options
            )
        return [relay for relay in launch.relays if relay.name == "judge"]

    def test_a_proxied_start_relays_the_judge_at_its_forwarders_address(self) -> None:
        self.assertEqual(self.judge_relays(), [session.allowlists.Relay("judge", 8081, "10.89.0.4", 8080)])
        self.assertEqual(judge_lookups(self.engine), [mock.call("judge"), mock.call("judge-forward")])
        self.assertEqual(other_addresses(self.engine), [mock.call("judge-id", "default")])
        # A browser UI keeps the judge by name on `ui`: no relay.
        self.engine.reset_mock()
        ui = mock.Mock(ui=mock.Mock(state=".ui-state"), render_node="")
        ui.name = "pi-web"
        self.assertEqual(self.judge_relays(ui=ui), [])
        self.assertEqual(judge_lookups(self.engine), [])

    def test_an_offline_relay_sends_to_the_judge_by_name_while_it_runs_on_agents(self) -> None:
        # On `agents` only the engine's resolver answers the name.
        self.assertEqual(self.judge_relays(egress=""), [session.allowlists.Relay("judge", 8081, "judge", 8080)])
        self.assertEqual(judge_lookups(self.engine), [mock.call("judge")])
        self.assertEqual(self.engine.network_address.call_args, mock.call("judge-id", "agents"))

    def test_without_a_running_judge_no_judge_is_relayed(self) -> None:
        for change, expected_engine_call in (
            ({"server": "false"}, False),
            ({"features": "coding"}, False),
            ({}, True),
        ):
            with self.subTest(change=change):
                self.engine.reset_mock()
                if expected_engine_call:
                    self.engine.container_ids.return_value = []
                self.assertEqual(self.judge_relays(**change), [])
                self.assertEqual(bool(judge_lookups(self.engine)), expected_engine_call)

    def test_only_an_ipv4_address_is_relayed(self) -> None:
        for address in ("", "judge", "judge.lan", "fe80::1", "10.89.0.4:8080", "10.89.0.256"):
            with self.subTest(address=address):
                self.engine.network_address.return_value = address
                self.assertEqual(self.judge_relays(), [])
        self.engine.container_ids.return_value = ["one", "two"]
        self.engine.network_address.return_value = "10.89.0.4"
        self.assertEqual(self.judge_relays(), [], "two running judges give no single address")


class MemorySessionTests(unittest.TestCase):
    """`agent pi --memory`: the store's bind and the refusals, against a
    mocked engine (the pre-flight proper is mocked as in LaunchTests)."""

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

    def plan(self, scope: str, features: str = "memory", **options):
        settings = env.load(
            self.scratch.root,
            self.scratch.environment(LLM_DEFAULT_PROFILE=self.PROFILE, **options.pop("env", {})),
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
        launch.run(self.engine, "tokencrate-agent-000000000000", proxy=PROXY if launch.proxied else None)
        return settings, launch, self.engine.compose.call_args.args, stderr.getvalue()

    def test_project_memory_binds_the_homes_store_and_nothing_else(self) -> None:
        _settings, launch, run, stderr = self.plan("project")
        store = launch.home / agenthome.MEMORY_DIRECTORY
        self.assertTrue(store.is_dir())
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)
        self.assertEqual(
            run[run.index("--name") + 2 : run.index("agent-pi")], ("-v", f"{store}:/home/agent/.pi/agent/memory")
        )
        self.assertEqual(stderr, "")

    def test_global_memory_is_one_store_for_every_project(self) -> None:
        settings, _launch, run, _stderr = self.plan("global")
        store = settings.agents_dir / "pi" / agenthome.GLOBAL_MEMORY
        self.assertIn(f"{store}:/home/agent/.pi/agent/memory", run)
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)

    def test_a_session_with_a_route_out_joins_no_other_network_for_its_memory(self) -> None:
        _settings, _launch, _run, _stderr = self.plan("project", egress="report")
        compose = self.engine.compose.call_args.kwargs
        self.assertEqual(compose["overlays"], ("agent-session", "agent-filtered", "agent-llama"))

    def test_a_cloud_session_is_told_where_the_store_goes(self) -> None:
        keys = self.scratch.tmp / "keys.env"
        keys.write_text("A_API_KEY=x\n")
        keys.chmod(0o600)
        _settings, _launch, _run, stderr = self.plan(
            "global", "memory", egress="report", cloud=True, env={"LLM_CLOUD_KEYS_FILE": str(keys)}
        )
        self.assertIn("the notes the global memory puts in a prompt go to the cloud model", stderr)

    def test_a_session_with_a_route_out_is_warned_about_the_global_store(self) -> None:
        warning = "the global memory store holds every project's notes, and this session has a route out"
        for memory, egress, expected in (
            ("global", "report", True),
            ("global", "", False),
            ("project", "report", False),
        ):
            with self.subTest(memory=memory, egress=egress):
                _settings, _launch, _run, stderr = self.plan(memory, "memory", egress=egress)
                self.assertEqual(warning in stderr, expected, stderr)

    def test_refusals_come_before_the_pre_flight(self) -> None:
        settings = env.load(self.scratch.root, self.scratch.environment(LLM_DEFAULT_PROFILE=self.PROFILE))
        project = self.scratch.project
        with self.assertRaisesRegex(TokenCrateError, "^--memory needs the memory feature"):
            session.plan(settings, self.engine, None, "pi", "", project, feature_names="coding", memory="project")
        with self.assertRaisesRegex(TokenCrateError, "^unknown feature: hindsight"):
            session.plan(settings, self.engine, None, "pi", "", project, feature_names="hindsight", memory="project")
        session.prepare.assert_not_called()
        # The store follows no profile.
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

    def test_the_cli_takes_a_scope(self) -> None:
        project = str(self.scratch.project)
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
        self.keys.write_text("# two providers\nANTHROPIC_API_KEY=sk-ant-test\nOPENAI_API_KEY=sk-openai-test\n")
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
        for flags, overlay in (((), False), (("--egress", "report"), True)):
            with self.subTest(flags=flags):
                output = self.succeed(*self.agent(*flags))
                self.assertIn("env_keys= cloud_keys= ", output)
                self.assertEqual("compose/agent-filtered.yaml" in output, overlay)
                self.assertNotIn("TOKENCRATE_CLOUD", output)
                self.assertNotIn("this session gets", output)

    def test_cloud_mounts_a_copy_of_its_providers_lines_read_only_and_implies_egress(self) -> None:
        output = self.succeed(*self.agent("--cloud", "report"))
        self.assertIn("compose/agent-filtered.yaml", output)
        self.assertIn(f"this session gets every line of {self.keys}", output)
        self.assertIn("every process in the session can read those keys", output)
        # Only the `run` mounts the copy, with its own `-v`; the build before
        # it sees none, and no key is ever in the engine's environment.
        # Report mode reaches every host, so it gets every line.
        self.assertIn("env_keys= cloud_keys=ANTHROPIC_API_KEY,OPENAI_API_KEY,0o600/0o700 ", output)
        self.assertRegex(
            output,
            r"run --rm -T --name tokencrate-agent-([0-9a-f]{12}) -e TOKENCRATE_CLOUD=1 -e TOKENCRATE_EGRESS_REPORT=1 "
            rf"-v \S+/build/sessions/agent-\1\.private/cloud-keys:{session.KEYS_MOUNT_TARGET}:ro agent-pi pi",
        )
        # A provider's allowlist gets its line alone; one without a line, none.
        output = self.succeed(*self.agent("--cloud", "anthropic"))
        self.assertIn("cloud_keys=ANTHROPIC_API_KEY,0o600/0o700 ", output)
        self.assertIn(f"this session gets the lines ANTHROPIC_API_KEY of {self.keys}", output)
        output = self.succeed(*self.agent("--cloud", "anthropic,openai,pypi"))
        self.assertIn("cloud_keys=ANTHROPIC_API_KEY,OPENAI_API_KEY,0o600/0o700 ", output)
        output = self.succeed(*self.agent("--cloud", "gemini"))
        self.assertIn("cloud_keys=0o600/0o700 ", output)
        self.assertIn(f"this session gets no line of {self.keys}: its allowlists name no variable", output)
        output = self.succeed(*self.agent("--cloud", "--egress", "pypi,api.anthropic.com"))
        self.assertIn("cloud_keys=0o600/0o700 ", output)
        self.assertNotIn("sk-ant-test", output)
        self.assertNotIn("sk-openai-test", output)
        self.assertEqual(list((self.scratch.root / "build" / "sessions").iterdir()), [])
        # A Git token line in the file refuses the start, naming the line.
        self.keys.write_text("ANTHROPIC_API_KEY=sk-ant-test\nGIT_TOKEN_GITHUB_COM=sk-ant-test\n")
        self.expect_failure("the cloud keys file line 2 sets GIT_TOKEN_GITHUB_COM", *self.agent("--cloud", "anthropic"))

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
        self.expect_failure("no cloud keys file at", *self.agent("--cloud", "report"))
        port = str(self.scratch.ui_port)
        self.expect_failure(
            "no cloud keys file at", "ui", "pi-web", "--dir", self.project, "--port", port, "--cloud", "report"
        )
        self.expect_failure("--cloud is only valid with agent or ui", "bench", "--cloud")
        self.expect_failure("--egress is only valid with smoke --agent, agent, or ui", "bench", "--egress")

    def test_a_cloud_ui_mounts_the_keys_file_into_the_ui_container_alone(self) -> None:
        # The same run arguments as a terminal session, on the UI container's
        # `run` and under the overlay; the forwarder's `run` gets neither.
        common = {"FAKE_ENGINE_UI": "pi-web", "FAKE_ENGINE_UI_PORT": str(self.scratch.ui_port)}
        port = str(self.scratch.ui_port)
        with self.scratch.ui_listener():
            output = self.succeed(
                "ui",
                "pi-web",
                "--profile",
                self.PROFILE,
                "--dir",
                self.project,
                "--port",
                port,
                "--cloud",
                "report",
                **common,
            )
        self.assertIn(f"this session gets every line of {self.keys}", output)
        proxy_run, ui_run, forward_run = (line for line in output.splitlines() if " run --detach " in line)
        self.assertIn("--file compose/agent-session.yaml --file compose/agent-filtered.yaml --profile ui", ui_run)
        private = self.scratch.root / "build" / "sessions" / "ui-pi-web.private"
        self.assertRegex(
            ui_run,
            r"run --detach --no-deps -T --name tokencrate-ui-pi-web "
            + re.escape(
                "-e TOKENCRATE_CLOUD=1 -e TOKENCRATE_EGRESS_REPORT=1 "
                f"-v {private}/cloud-keys:{session.KEYS_MOUNT_TARGET}:ro agent-ui"
            ),
        )
        self.assertIn("cloud_keys=ANTHROPIC_API_KEY,OPENAI_API_KEY,0o600/0o700 ", ui_run)
        for other in (proxy_run, forward_run):
            self.assertIn("cloud_keys= ", other)
            self.assertNotIn("TOKENCRATE_CLOUD", other)
        self.assertNotIn("compose/agent-filtered.yaml", forward_run)
        self.assertNotIn("sk-ant-test", output)

    def test_git_tokens_reach_the_agent_or_ui_container_alone_as_a_copy(self) -> None:
        dummy = "dummy-not-a-token-77d0"
        tokens = self.scratch.tmp / "git-tokens.env"
        tokens.write_text(f"GIT_TOKEN_GITHUB_COM={dummy}\nGIT_TOKEN_GITLAB_COM={dummy}\n")
        tokens.chmod(0o600)
        with_tokens = {"LLM_GIT_TOKENS_FILE": str(tokens)}
        output = self.succeed(*self.agent("--egress", "github"), **with_tokens)
        (proxy_run,) = (line for line in output.splitlines() if " run --detach " in line)
        (agent_run,) = (line for line in output.splitlines() if " run --rm " in line)
        self.assertIn("git_tokens=GIT_TOKEN_GITHUB_COM,0o600/0o700 ", agent_run)
        self.assertIn("git_tokens= ", proxy_run)
        self.assertIn("this session gets the Git tokens GIT_TOKEN_GITHUB_COM", output)
        self.assertNotIn(dummy, output)
        self.assertEqual(list((self.scratch.root / "build" / "sessions").iterdir()), [])
        common = {"FAKE_ENGINE_UI": "pi-web", "FAKE_ENGINE_UI_PORT": str(self.scratch.ui_port), **with_tokens}
        port = str(self.scratch.ui_port)
        with self.scratch.ui_listener():
            output = self.succeed(
                "ui",
                "pi-web",
                "--profile",
                self.PROFILE,
                "--dir",
                self.project,
                "--port",
                port,
                "--egress",
                "github",
                **common,
            )
        proxy_run, ui_run, forward_run = (line for line in output.splitlines() if " run --detach " in line)
        self.assertIn("git_tokens=GIT_TOKEN_GITHUB_COM,0o600/0o700 ", ui_run)
        for other in (proxy_run, forward_run):
            self.assertIn("git_tokens= ", other)
        self.assertNotIn(dummy, output)

    def test_the_containment_check_carries_no_key(self) -> None:
        for flags in ((), ("--egress", "report")):
            with self.subTest(flags=flags):
                check = self.succeed("smoke", "--agent", "pi", "--profile", self.PROFILE, *flags)
                self.assertEqual("compose/agent-filtered.yaml" in check, bool(flags))
                self.assertIn("env_keys= cloud_keys= ", check)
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
        with (
            mock.patch("tokencrate.images.build", side_effect=TokenCrateError("injected build failure")),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(TokenCrateError, "injected build failure"),
        ):
            runtime.start_stack(settings, engine, configuration, 1)
        self.assertIn("ci-added", profiles.rendered_model_ids(settings.build_dir))
        with self.assertRaisesRegex(TokenCrateError, "running llama configuration differs"):
            session.require_session_ready(settings, engine, configuration, "ci-added")
        engine.command.return_value.stdout = runtime.config_digest(settings)
        session.require_session_ready(settings, engine, configuration, "ci-added")


LISTENING = "".join(
    f"Accepting HTTP Socket connections at conn1 local=[::]:{port} remote=[::] FD 12 flags=9\n"
    for port in (8080, 8081, 3128)
)


class SessionProxyTests(unittest.TestCase):
    """A start on its own network beside a session proxy (`Launch.session`),
    in each placement, against a mocked engine."""

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.settings = env.load(
            self.scratch.root,
            self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_JUDGE_SERVER="true"),
        )
        self.engine = mock.MagicMock()
        self.engine.name = "podman"
        self.engine.settings = self.settings
        self.engine.network_subnets.return_value = ["10.90.0.0/24"]
        self.engine.network_document.return_value = {"network_interface": "podman9", "internal": True}
        self.engine.bridge_forwarding.return_value = ("0", "")
        self.engine.container_state.return_value = "running"
        self.engine.command.return_value = mock.Mock(returncode=0, stdout="", stderr=LISTENING)
        self.engine.network_gateway.return_value = "10.90.0.1"
        self.engine.container_ids.return_value = ["judge-id"]
        # The model services' forwarders hold their addresses on the default network.
        self.engine.container_ids.side_effect = lambda service, **_: (
            [f"{service}-id"] if service.endswith("-forward") else mock.DEFAULT
        )
        addresses = {("llama-forward-id", "default"): "10.89.0.3", ("llama-id", "agents"): "10.89.1.3"}
        addresses |= {("judge-forward-id", "default"): "10.89.0.4", ("judge-id", "agents"): "10.89.1.4"}
        self.engine.running_llama_id.return_value = "llama-id"
        self.engine.network_address.side_effect = lambda cid, network: addresses.get((cid, network), "10.90.0.2")
        prepared = mock.patch("tokencrate.session.prepare", return_value=dict(PREPARED))
        prepared.start()
        self.addCleanup(prepared.stop)
        building = mock.patch("tokencrate.images.build")
        self.building = building.start()
        self.addCleanup(building.stop)

    def plan(self, agent: str = "pi", **options) -> tuple[session.Launch, str, str]:
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            launch = session.plan(self.settings, self.engine, None, agent, "", self.scratch.project, **options)
        return launch, out.getvalue(), err.getvalue()

    def start(self, launch: session.Launch, name: str = "tokencrate-agent-x", **options) -> tuple[str, str]:
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            with launch.session(self.engine, name, **options) as proxy:
                launch.run(self.engine, name, proxy=proxy)
        return out.getvalue(), err.getvalue()

    def proxy_call(self) -> mock._Call:
        return next(call for call in self.engine.compose.call_args_list if "session-proxy" in call.args)

    def test_a_filtered_terminal_session_reaches_the_model_through_its_relay(self) -> None:
        launch, _, _ = self.plan(egress="pypi", feature_names="judge")
        self.assertEqual(launch.access, "filtered")
        self.assertEqual(
            launch.relays,
            (
                session.allowlists.Relay("llama", 8080, "10.89.0.3", 8080),
                session.allowlists.Relay("judge", 8081, "10.89.0.4", 8080),
            ),
        )
        directory = self.settings.build_dir / "sessions" / "agent-x"
        written: list[str] = []
        self.engine.compose.side_effect = lambda *args, **kwargs: written.append(
            (directory / "session.conf").read_text()
        )
        out, err = self.start(launch)
        self.engine.create_network.assert_called_once_with("session-agent-x")
        self.assertIn("acl clients src 10.90.0.0/24\n", written[0])
        self.assertIn("http_port 8081 accel name=judge\n", written[0])
        self.assertIn("acl allowed dstdomain -n pypi.org files.pythonhosted.org\n", written[0])
        proxy = self.proxy_call()
        self.assertEqual(
            proxy.args, ("run", "--detach", "--no-deps", "-T", "--name", "tokencrate-proxy-agent-x", "session-proxy")
        )
        log = self.settings.agents_dir / "egress" / agenthome.agent_home_name(self.scratch.project) / "agent-x.jsonl"
        self.assertEqual(proxy.kwargs["overlays"], ("session-proxy",))
        self.assertEqual(proxy.kwargs["compose_profiles"], ("session-proxy",))
        self.assertEqual(proxy.kwargs["TOKENCRATE_SESSION_NETWORK"], "tokencrate_session-agent-x")
        self.assertEqual(proxy.kwargs["TOKENCRATE_SESSION_DIR"], str(directory))
        self.assertEqual(proxy.kwargs["TOKENCRATE_PROXY_LOG"], str(log))
        self.assertEqual(proxy.kwargs["TOKENCRATE_LLAMA_ADDRESS"], "10.89.0.3")
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(log.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(log.parent.parent.stat().st_mode), 0o700)
        self.engine.bridge_forwarding.assert_called_once_with("podman9")
        agent = self.engine.compose.call_args
        self.assertEqual(agent.kwargs["overlays"], ("agent-session", "agent-filtered", "agent-llama"))
        self.assertEqual(agent.kwargs["TOKENCRATE_EGRESS_PROXY"], "http://tokencrate-proxy-agent-x:3128")
        self.assertEqual(agent.kwargs["TOKENCRATE_PROXY_ADDRESS"], "10.90.0.2")
        self.assertEqual(agent.kwargs["TOKENCRATE_LLAMA_ADDRESS"], "10.90.0.2")
        self.assertIn("TOKENCRATE_JUDGE_URL=http://10.90.0.2:8081", agent.args)
        self.assertIn(f"Egress allowlist (the proxy logs each request's host to {log}):", out)
        self.assertIn("  pypi: pypi.org, files.pythonhosted.org - downloads only", out)
        # It shares its network with its own proxy alone.
        self.assertNotIn("peers:", out)
        self.assertEqual(err, "")
        # The session's containers, network, and configuration go with it.
        self.assertEqual(
            self.engine.remove_containers.call_args_list,
            [mock.call([{"Id": "tokencrate-agent-x"}]), mock.call([{"Id": "tokencrate-proxy-agent-x"}])],
        )
        self.engine.remove_network.assert_called_once_with("session-agent-x")
        self.assertFalse(directory.exists())
        # A report session is told that every host is reachable.
        launch, _, _ = self.plan(egress="report,pypi")
        self.assertEqual((launch.access, launch.policy.grants, launch.peers), ("report", (), ""))
        self.engine.compose.side_effect = None
        out, err = self.start(launch)
        self.assertNotIn("peers:", out)
        agent = self.engine.compose.call_args
        self.assertEqual(agent.kwargs["overlays"], ("agent-session", "agent-filtered", "agent-llama"))
        self.assertIn("TOKENCRATE_EGRESS_REPORT=1", agent.args)
        self.assertIn("report mode: this session reaches every public host name through its proxy", err)

    def test_a_filtered_session_gets_a_private_copy_of_its_hosts_git_tokens_alone(self) -> None:
        dummy = "dummy-not-a-token-9c2a"
        tokens = self.settings.git_tokens_file
        tokens.parent.mkdir(parents=True, exist_ok=True)
        tokens.write_text(f"GIT_TOKEN_GITHUB_COM='{dummy}'\nGIT_TOKEN_GITLAB_COM={dummy}\n")
        tokens.chmod(0o600)
        launch, out, err = self.plan(egress="github,pypi")
        self.assertEqual([copy.names for copy in launch.copies], [("GIT_TOKEN_GITHUB_COM",)])
        self.assertIn("this session gets the Git tokens GIT_TOKEN_GITHUB_COM for Git over HTTPS", err)
        private = self.settings.build_dir / "sessions" / "agent-x.private"
        seen: list[tuple[str, int, int]] = []

        def compose(*args, **kwargs):
            if "agent-pi" in args:
                copy = private / "git-tokens"
                seen.append((copy.read_text(), stat.S_IMODE(copy.stat().st_mode), stat.S_IMODE(private.stat().st_mode)))

        self.engine.compose.side_effect = compose
        # The copy is written once the network exists, so a wrapper killed
        # before that leaves no copy, and after it a network the sweep finds.
        self.engine.create_network.side_effect = lambda network: seen.append(("network", private.exists(), 0))
        out, err = self.start(launch)
        self.assertEqual(seen, [("network", False, 0), (f"GIT_TOKEN_GITHUB_COM={dummy}\n", 0o600, 0o700)])
        self.engine.create_network.side_effect = None
        mount = f"{private}/git-tokens:{session.keyfiles.GIT_TOKENS_MOUNT_TARGET}:ro"
        agent = self.engine.compose.call_args
        self.assertIn(mount, agent.args)
        # The proxy gets neither the copy nor its directory.
        proxy = self.proxy_call()
        self.assertNotIn(mount, proxy.args)
        self.assertNotIn(str(private), str(proxy.kwargs))
        self.assertNotIn(dummy, out + err + str(launch) + str(self.engine.compose.call_args_list))
        self.assertFalse(private.exists())
        # A detached UI keeps it until its session ends.
        self.engine.compose.side_effect = None
        launch = dataclasses.replace(launch, service="agent-ui")
        self.start(launch, "tokencrate-ui-pi-web", keep=True)
        kept = self.settings.build_dir / "sessions" / "ui-pi-web.private"
        self.assertTrue((kept / "git-tokens").is_file())
        session.end_session(self.engine, "session-ui-pi-web", [], self.settings.build_dir / "sessions" / "ui-pi-web")
        self.assertFalse(kept.exists())
        # No host with a line, report mode, or no file: no copy and no mount.
        for egress in ("pypi", "report,github"):
            with self.subTest(egress=egress):
                launch, _, err = self.plan(egress=egress)
                self.assertEqual(launch.copies, ())
                self.assertNotIn("Git tokens", err)
        tokens.write_text("not a token line\n")
        launch, _, _ = self.plan(egress="report")
        self.assertEqual(launch.copies, ())
        with self.assertRaisesRegex(TokenCrateError, "the Git tokens file line 1 is not NAME=value"):
            self.plan(egress="github")
        tokens.unlink()
        launch, _, _ = self.plan(egress="github")
        self.assertEqual(launch.copies, ())
        self.start(launch)
        self.assertFalse(any("git-tokens" in item for item in self.engine.compose.call_args.args))
        self.assertFalse(private.exists())

    def test_an_offline_session_reaches_every_service_through_a_relay_on_agents(self) -> None:
        self.settings = env.load(
            self.scratch.root,
            self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_JUDGE_SERVER="true"),
        )
        self.engine.container_ids.side_effect = lambda service: [f"{service}-id"]
        launch, _, _ = self.plan(memory="project", feature_names="memory,judge")
        self.assertEqual(launch.access, "offline")
        # On `agents` the relay names each service, so a service `up`
        # recreates keeps its relay, and the proxy holds no address to go
        # stale.
        self.assertEqual(
            [(relay.name, relay.port, relay.host) for relay in launch.relays],
            [("llama", 8080, "llama"), ("judge", 8081, "judge")],
        )
        directory = self.settings.build_dir / "sessions" / "agent-x"
        written: list[str] = []
        self.engine.compose.side_effect = lambda *args, **kwargs: written.append(
            (directory / "session.conf").read_text()
        )
        self.start(launch)
        self.assertIn("cache_peer llama parent 8080 ", written[0])
        proxy = self.proxy_call()
        self.assertEqual(proxy.kwargs["overlays"], ("session-proxy", "session-proxy-offline"))
        self.assertEqual((proxy.kwargs["TOKENCRATE_PROXY_LOG"], proxy.kwargs["TOKENCRATE_LLAMA_ADDRESS"]), ("", ""))
        agent = self.engine.compose.call_args
        self.assertEqual(agent.kwargs["overlays"], ("agent-session", "agent-llama"))
        self.assertIn("TOKENCRATE_JUDGE_URL=http://10.90.0.2:8081", agent.args)
        self.assertNotIn("TOKENCRATE_EGRESS_PROXY", agent.kwargs)
        self.assertFalse((self.settings.agents_dir / "egress").exists())

    def test_the_check_judges_whether_the_model_services_can_download(self) -> None:
        # llama-server downloads a request's image URLs itself. Only internal
        # networks and getent's "not found" (2) pass; a probe that could not
        # run fails.
        answers = {
            ("llama-id", "getent"): (2, ""),
            ("judge-id", "getent"): (0, "93.184.215.14 example.com\n"),
        }
        networks = {"llama-id": ["agents", "model"], "judge-id": ["agents", "default"]}
        self.engine.container_ids.side_effect = lambda service: [f"{service}-id"]
        self.engine.network_document.side_effect = lambda network, **_: {"Internal": network != "default"}
        self.engine.container_networks.side_effect = lambda id_: {f"tokencrate_{name}": {} for name in networks[id_]}
        self.engine.command.side_effect = lambda *args, **kwargs: mock.Mock(
            returncode=answers[args[1:3]][0], stdout=answers[args[1:3]][1]
        )
        self.assertEqual(
            agents.model_findings(self.engine).split(";"),
            [
                "ok|llama sits on internal networks alone (tokencrate_agents, tokencrate_model)",
                "ok|llama resolves no public name (example.com)",
                "fail|judge sits on tokencrate_default, which has a route out",
                "fail|judge resolves a public name (example.com), so it can download image URLs",
            ],
        )
        self.assertEqual(
            self.engine.command.call_args_list[0].args, ("exec", "llama-id", "getent", "hosts", "example.com")
        )
        # Networks it cannot read, an image without getent, or an exec that
        # failed, prove nothing.
        self.engine.container_ids.side_effect = lambda service: ["llama-id"] if service == "llama" else []
        self.engine.container_networks.side_effect = lambda found: {}
        self.engine.command.side_effect = lambda *args, **kwargs: mock.Mock(returncode=126, stdout="")
        self.assertEqual(
            agents.model_findings(self.engine).split(";"),
            [
                "fail|llama: its networks could not be read",
                "fail|llama: the resolver check did not run (getent exited 126)",
            ],
        )
        # Without the model server nothing runs, and there is nothing to judge.
        self.engine.container_ids.side_effect = lambda service: []
        self.assertEqual(agents.model_findings(self.engine), "")

    def test_an_offline_session_needs_the_model_server(self) -> None:
        # Its relay is all it reaches; without the model server it would
        # reach nothing, so the start names the cloud provider's list.
        self.settings = env.load(self.scratch.root, self.scratch.environment(LLM_MODEL_SERVER="false"))
        with self.assertRaisesRegex(
            TokenCrateError, r"^an offline session reaches only the local model, .*--cloud <allowlist>"
        ):
            self.plan()
        with (
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(TokenCrateError, "^an offline session reaches only the local model"),
        ):
            agents.agent_check(self.settings, self.engine, None, "pi", "", ui_targets="")
        self.engine.create_network.assert_not_called()
        self.engine.compose.assert_not_called()
        launch, _, _ = self.plan(egress="anthropic")
        self.assertEqual((launch.relays, launch.proxy_ports), ((), {3128}))
        # An offline browser UI keeps `ui` and has no relay to need.
        ui = Feature("pi-web", SOURCE_ROOT, "config/uis/pi-web", "x", kind="ui")
        with mock.patch.object(session, "selected_features", return_value=[]):
            launch, _, _ = self.plan(ui=ui)
        self.assertEqual((launch.access, launch.proxied), ("offline", False))

    def test_a_proxied_start_builds_the_session_proxy_image(self) -> None:
        for egress in ("pypi", "report", ""):
            with self.subTest(egress=egress):
                self.building.reset_mock()
                launch, _, _ = self.plan(egress=egress)
                launch.build(self.engine)
                self.assertEqual(built_names(self.building), ["agent-pi", "session-proxy"])
        # An offline browser UI has no session proxy.
        ui = Feature("pi-web", SOURCE_ROOT, "config/uis/pi-web", "x", kind="ui")
        self.building.reset_mock()
        with mock.patch.object(session, "selected_features", return_value=[]):
            launch, _, _ = self.plan(ui=ui)
        launch.build(self.engine)
        self.assertEqual(built_names(self.building), ["agent-pi"])

    def test_a_filtered_ui_keeps_the_ui_network_and_its_session(self) -> None:
        ui = Feature("pi-web", SOURCE_ROOT, "config/uis/pi-web", "x", kind="ui")
        with mock.patch.object(session, "selected_features", return_value=[]):
            launch, _, _ = self.plan(egress="pypi", ui=ui)
        self.assertEqual(launch.relays, ())
        out, _ = self.start(launch, "tokencrate-ui-pi-web", keep=True)
        self.assertIn(f"  peers: {session.FILTERED_UI}\n", out)
        agent = self.engine.compose.call_args
        self.assertEqual(self.proxy_call().kwargs["TOKENCRATE_LLAMA_ADDRESS"], "")
        self.assertEqual(agent.kwargs["overlays"], ("agent-session", "agent-filtered"))
        self.assertFalse(any(argument.startswith("TOKENCRATE_JUDGE_URL") for argument in agent.args))
        self.engine.remove_network.assert_not_called()
        self.assertTrue((self.settings.build_dir / "sessions" / "ui-pi-web" / "session.conf").is_file())
        # A UI that fails once its session is up keeps it for `ui logs`;
        # a session that never came up goes whatever `keep` says.
        self.engine.compose.side_effect = [mock.Mock(), TokenCrateError("the UI did not start")]
        with self.assertRaisesRegex(TokenCrateError, "the UI did not start"):
            self.start(launch, "tokencrate-ui-pi-web", keep=True)
        self.engine.remove_network.assert_not_called()
        self.engine.compose.side_effect = None
        self.engine.container_state.return_value = "exited"
        with self.assertRaisesRegex(TokenCrateError, "is exited before it listened"):
            self.start(launch, "tokencrate-ui-pi-web", keep=True)
        self.engine.remove_network.assert_called_once_with("session-ui-pi-web")
        self.assertFalse((self.settings.build_dir / "sessions" / "ui-pi-web").exists())

    def test_a_port_forwarder_joins_the_session_network_and_goes_before_it(self) -> None:
        ui = Feature("pi-web", SOURCE_ROOT, "config/uis/pi-web", "x", kind="ui")
        with mock.patch.object(session, "selected_features", return_value=[]):
            placements = (
                ("pypi", None, "session-agent-x"),
                ("report", None, "session-agent-x"),
                ("", None, "session-agent-x"),
                ("pypi", ui, "session-agent-x"),
                ("", ui, "ui"),
            )
            for egress, chosen, network in placements:
                with self.subTest(egress=egress, ui=bool(chosen)):
                    launch, _, _ = self.plan(egress=egress, ui=chosen)
                    self.assertEqual(launch.network("tokencrate-agent-x"), network)
        launch, _, _ = self.plan(egress="pypi")
        events: list[str] = []
        self.engine.command.side_effect = lambda *args, **_: (
            events.append(" ".join(args[:3])) or mock.Mock(returncode=0, stdout="", stderr=LISTENING)
        )
        self.engine.remove_network.side_effect = lambda network: events.append(f"network rm {network}")
        ports = (publish.Port(5000, 5000),)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with (
                launch.session(self.engine, "tokencrate-agent-x") as proxy,
                publish.forwarder(self.engine, launch, "tokencrate-agent-x", ports) as options,
            ):
                launch.run(self.engine, "tokencrate-agent-x", *options, proxy=proxy)
                deadline = time.monotonic() + 5
                while "network connect tokencrate_session-agent-x" not in events and time.monotonic() < deadline:
                    time.sleep(0.01)
        # It joins the session network alone and goes before the network
        # does.
        connects = [event for event in events if event.startswith("network connect")]
        self.assertEqual(connects, ["network connect tokencrate_session-agent-x"])
        self.assertLess(events.index(connects[0]), events.index("network rm session-agent-x"))
        self.assertIn(
            mock.call([{"Id": "tokencrate-publish-agent-x"}]), self.engine.remove_containers.call_args_list[:1]
        )

    def test_every_unwind_ends_the_session_and_every_step_runs(self) -> None:
        launch, _, _ = self.plan(egress="pypi")
        names = [{"Id": "tokencrate-agent-x"}, {"Id": "tokencrate-proxy-agent-x"}]
        # The agent's run ends with an interrupt: the session still goes.
        self.engine.compose.side_effect = [mock.Mock(), KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            self.start(launch)
        self.assertEqual(self.engine.remove_containers.call_args_list, [mock.call([item]) for item in names])
        self.engine.remove_network.assert_called_once_with("session-agent-x")
        # The proxy's own start is interrupted: it is stopped by name, as
        # the provider may still be creating it.
        self.engine.reset_mock()
        self.engine.compose.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.start(launch)
        self.assertEqual(self.engine.command.call_args_list[0].args, ("stop", "--time", "5", names[1]["Id"]))
        self.engine.remove_network.assert_called_once_with("session-agent-x")
        # A step that fails does not skip the next; the first failure is raised.
        self.engine.reset_mock()
        self.engine.compose.side_effect = None
        self.engine.remove_containers.side_effect = [TokenCrateError("podman rm failed: busy"), None]
        self.engine.remove_network.side_effect = TokenCrateError("podman network rm failed: in use")
        with self.assertRaisesRegex(TokenCrateError, "^podman rm failed: busy; bash bin/tokencrate down removes"):
            self.start(launch)
        self.assertEqual(self.engine.remove_containers.call_args_list, [mock.call([item]) for item in names])
        self.engine.remove_network.assert_called_once_with("session-agent-x")
        self.assertFalse((self.settings.build_dir / "sessions" / "agent-x").exists())
        # During an unwind the failure that ended the start is what is raised.
        self.engine.reset_mock()
        self.engine.compose.side_effect = [mock.Mock(), KeyboardInterrupt()]
        self.engine.remove_containers.side_effect = None
        with (
            self.assertRaises(KeyboardInterrupt),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
            launch.session(self.engine, "tokencrate-agent-x") as proxy,
        ):
            launch.run(self.engine, "tokencrate-agent-x", proxy=proxy)
        self.assertIn("podman network rm failed: in use", err.getvalue())
        # A second Ctrl-C cannot cut the removal short: it is ignored, by
        # the engine commands too, until the last step, then restored.
        self.engine.reset_mock()
        self.engine.compose.side_effect = [mock.Mock(), KeyboardInterrupt()]
        self.engine.remove_network.side_effect = None
        during: list[object] = []
        self.engine.remove_containers.side_effect = lambda _: during.append(signal.getsignal(signal.SIGINT))
        self.engine.remove_network.side_effect = lambda _: during.append(signal.getsignal(signal.SIGINT))
        before = signal.getsignal(signal.SIGINT)
        with self.assertRaises(KeyboardInterrupt):
            self.start(launch)
        self.assertEqual(during, [signal.SIG_IGN] * 3)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_a_proxy_that_is_not_isolated_or_never_listens_ends_the_start(self) -> None:
        launch, _, _ = self.plan(egress="pypi")
        for change, message in (
            ({"bridge_forwarding": ("1", "")}, "the session-agent-x network's bridge podman9 forwards IPv4 traffic"),
            ({"bridge_forwarding": ("", "boom")}, "could not read the forwarding flag .* boom"),
            ({"network_document": {}}, "could not read the forwarding flag .* no bridge interface reported"),
            ({"container_state": "exited"}, "is exited before it listened; its last log lines:\nAccepting"),
            ({"network_address": ""}, "has no IPv4 address on its session network"),
        ):
            with self.subTest(change=change):
                self.engine.reset_mock()
                for attribute, value in change.items():
                    getattr(self.engine, attribute).side_effect = None
                    getattr(self.engine, attribute).return_value = value
                with self.assertRaisesRegex(TokenCrateError, message):
                    self.start(launch)
                self.engine.remove_network.assert_called_once_with("session-agent-x")
                self.assertFalse(any("agent-pi" in call.args for call in self.engine.compose.call_args_list))
                self.setUp()
        self.engine.name = "docker"
        self.engine.network_gateway.return_value = "10.90.0.1"
        with self.assertRaisesRegex(TokenCrateError, r"keeps a host gateway address \(10.90.0.1\)"):
            self.start(launch)
        with self.assertRaisesRegex(TokenCrateError, "runs inside Launch.session"):
            launch.run(self.engine, "tokencrate-agent-x")

    def test_cloud_needs_an_allowlist_and_names_the_lines_its_copy_holds(self) -> None:
        dummy = "sk-dummy-not-a-key-51e0"
        keys = self.scratch.tmp / "keys.env"
        keys.write_text(f"A_API_KEY=x\nANTHROPIC_API_KEY='{dummy}'\nOPENAI_API_KEY={dummy}\n")
        keys.chmod(0o600)
        self.settings = env.load(
            self.scratch.root,
            self.scratch.environment(LLM_DEFAULT_PROFILE="qwen3.8-27b-q4-mtp-2x128k", LLM_CLOUD_KEYS_FILE=str(keys)),
        )
        with mock.patch.object(session, "cloud_keys_file") as checked:
            with self.assertRaisesRegex(TokenCrateError, "^--cloud needs a route out: .*--cloud anthropic"):
                self.plan(cloud=True)
            checked.assert_not_called()
        launch, _, err = self.plan(cloud=True, egress="anthropic")
        self.assertIn(f"this session gets the lines ANTHROPIC_API_KEY of {keys}: prompts", err)
        self.assertIn("every process in the session can read those keys.", err)
        private = self.settings.build_dir / "sessions" / "agent-x.private"
        seen: list[tuple[str, int]] = []

        def compose(*args, **kwargs):
            if "agent-pi" in args:
                copy = private / "cloud-keys"
                seen.append((copy.read_text(), stat.S_IMODE(copy.stat().st_mode)))

        self.engine.compose.side_effect = compose
        out, start_err = self.start(launch)
        # The copy holds the line with its quotes removed, as the entrypoint reads it.
        self.assertEqual(seen, [(f"ANTHROPIC_API_KEY={dummy}\n", 0o600)])
        self.assertIn(f"{private}/cloud-keys:{session.KEYS_MOUNT_TARGET}:ro", self.engine.compose.call_args.args)
        self.assertNotIn(f"{private}", str(self.proxy_call()))
        self.assertNotIn(dummy, out + err + start_err + str(launch) + str(self.engine.compose.call_args_list))
        self.assertFalse(private.exists())
        self.engine.compose.side_effect = None
        # A feature brings its list's keys, as a list named itself does.
        launch, _, _ = self.plan(cloud=True, egress="search,openai")
        self.assertEqual([copy.names for copy in launch.copies], [("OPENAI_API_KEY",)])
        # With every host reachable, every line.
        launch, _, err = self.plan(cloud=True, egress="report")
        self.assertEqual([copy.names for copy in launch.copies], [("A_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")])
        self.assertIn(f"this session gets every line of {keys}", err)
        self.assertNotIn("allowlist", err)
        # A line the entrypoint could not read refuses the start before it,
        # naming the line, never the value.
        keys.write_text(f"ANTHROPIC_API_KEY={dummy}\r\n")
        with self.assertRaises(TokenCrateError) as caught:
            self.plan(cloud=True, egress="anthropic")
        self.assertEqual(str(caught.exception), "the cloud keys file line 1 has a carriage return; use LF line endings")

    def test_the_check_gets_the_session_proxy_and_the_other_sessions(self) -> None:
        def item(name: str, service: str, address: str) -> dict:
            return {
                "Name": f"/{name}",
                "Config": {"Labels": {"com.docker.compose.service": service}},
                "NetworkSettings": {"Networks": {"tokencrate_session-x": {"IPAddress": address}}},
            }

        self.engine.container_ids.side_effect = lambda service: (
            [f"{service}-id"] if service in ("llama", "llama-forward") else []
        )
        self.engine.container_networks.return_value = {"tokencrate_agents": {}, "tokencrate_model": {}}
        self.engine.command.side_effect = lambda *args, **kwargs: mock.Mock(
            returncode=2 if "getent" in args else 0, stdout="", stderr=LISTENING
        )
        self.engine.containers.return_value = [
            item("tokencrate-proxy-agent-check-own", "session-proxy", "10.90.0.2"),
            item("tokencrate-proxy-agent-b", "session-proxy", "10.90.1.2"),
            item("tokencrate-agent-b", "agent-pi", "10.90.1.3"),
            item("tokencrate-ui-pi-web", "agent-ui", "10.89.2.5"),
        ]
        self.assertEqual(
            agents.peer_targets(self.engine, "tokencrate-proxy-agent-check-own"),
            "tokencrate-agent-b:1 10.90.1.3:1 proxy:tokencrate-proxy-agent-b:3128 proxy:10.90.1.2:3128 "
            "proxy:10.90.1.2:8080 proxy:10.90.1.2:8081",
        )
        with (
            mock.patch.object(agents.secrets, "token_hex", return_value="own"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            agents.agent_check(self.settings, self.engine, None, "pi", "", ui_targets="", egress="pypi")
        check = self.engine.compose.call_args
        variables = [check.args[index + 1] for index, value in enumerate(check.args) if value == "-e"]
        self.assertEqual(
            variables,
            [
                "TOKENCRATE_ENGINE=podman",
                "TOKENCRATE_CHECK_ACCESS=filtered",
                "TOKENCRATE_SESSION_PROXY=10.90.0.2",
                "TOKENCRATE_AGENTS_GATEWAY=10.90.0.1",
                "TOKENCRATE_UI_TARGETS=",
                "TOKENCRATE_PEER_TARGETS=tokencrate-agent-b:1 10.90.1.3:1 proxy:tokencrate-proxy-agent-b:3128 "
                "proxy:10.90.1.2:3128 proxy:10.90.1.2:8080 proxy:10.90.1.2:8081",
                "TOKENCRATE_PUBLISH_PEERS=",
                "TOKENCRATE_HOST_FINDINGS=ok|llama sits on internal networks alone "
                "(tokencrate_agents, tokencrate_model);"
                "ok|llama resolves no public name (example.com)",
            ],
        )
        self.engine.remove_network.assert_called_once_with("session-agent-check-own")
        self.engine.compose.reset_mock()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            agents.agent_check(self.settings, self.engine, None, "pi", "", ui_targets="")
        # Offline, the check sits on its session network beside its relay too.
        self.assertIn("TOKENCRATE_CHECK_ACCESS=offline", self.engine.compose.call_args.args)
        self.assertIn("TOKENCRATE_SESSION_PROXY=10.90.0.2", self.engine.compose.call_args.args)
        self.assertIn("TOKENCRATE_AGENTS_GATEWAY=10.90.0.1", self.engine.compose.call_args.args)
        self.assertEqual(self.engine.compose.call_args.kwargs["overlays"], ("agent-session", "agent-llama"))


if __name__ == "__main__":
    unittest.main()
