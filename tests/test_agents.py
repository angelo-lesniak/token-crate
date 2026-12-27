"""Project-directory rules, the keys file, the one pre-flight and the
sessions it starts, session readiness, and the per-project agent home."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import io
import json
import os
import pty
import shutil
import signal
import stat
import subprocess
import sys
import time
import unittest
from collections.abc import Sequence
from pathlib import Path
from unittest import mock

from tests.fake_engine import FakeEngine, binds, environment
from tests.support import SOURCE_ROOT, Scratch, free_port, tool_path
from tokencrate import (
    TokenCrateError,
    agenthome,
    agents,
    env,
    features,
    images,
    keyfiles,
    profiles,
    publish,
    runtime,
    services,
    session,
)
from tokencrate.containers import CONFIG_LABEL
from tokencrate.features import Feature

OLDER_LLAMA = {"com.docker.compose.project": "tokencrate", "com.docker.compose.service": "llama"}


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

    def test_a_path_that_cannot_be_printed_is_refused(self) -> None:
        # `--mount` is quoted, so no other character has a meaning there.
        odd = self.scratch.home / "with space, comma: and é"
        odd.mkdir()
        self.assertEqual(session.resolve_project_directory(self.settings(), str(odd)), odd.resolve())
        for name, shown in ((b"caf\xe9".decode("utf-8", "surrogateescape"), r"caf\\udce9"), ("a\nb", r"a\\nb")):
            with self.subTest(shown=shown):
                (self.scratch.home / name).mkdir()
                with self.assertRaisesRegex(TokenCrateError, f"cannot be printed: .*{shown}"):
                    session.resolve_project_directory(self.settings(), str(self.scratch.home / name))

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

    def test_the_file_must_exist_and_be_regular(self) -> None:
        settings = self.settings()
        with self.assertRaisesRegex(TokenCrateError, "no cloud keys file at .*local/cloud-keys.env; copy the template"):
            session.cloud_keys_file(settings, self.scratch.project)
        settings.cloud_keys_file.parent.mkdir(parents=True, exist_ok=True)
        settings.cloud_keys_file.mkdir()
        with self.assertRaisesRegex(TokenCrateError, "not a regular file"):
            session.cloud_keys_file(settings, self.scratch.project)
        settings.cloud_keys_file.rmdir()
        settings.cloud_keys_file.write_text("OPENAI_API_KEY=sk\n")
        settings.cloud_keys_file.chmod(0o600)
        self.assertEqual(session.cloud_keys_file(settings, self.scratch.project), settings.cloud_keys_file)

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


class SessionTestCase(unittest.TestCase):
    """A session planned and driven in this process, on a fake engine with a
    running model server."""

    PROFILE = "qwen3.8-27b-q4-mtp-2x128k"
    NAME = "tokencrate-agent-x"

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.scratch.render_fixture(self.PROFILE)
        self.fake = FakeEngine(self.scratch)
        self.configure()
        # Whether an image needs a build is tests/test_images.py's.
        building = mock.patch("tokencrate.images.build")
        self.building = building.start()
        self.addCleanup(building.stop)

    def configure(self, **overrides: str) -> None:
        values = {"LLM_DEFAULT_PROFILE": self.PROFILE, "FAKE_ENGINE_LLAMA_RUNNING": "true", **overrides}
        self.engine = self.fake.engine(**values)
        self.settings = self.engine.settings
        self.configuration = profiles.load(self.settings.config_dir, 999999)
        self.sessions = self.settings.sessions_dir

    def plan(self, **options) -> tuple[session.Launch, str, str]:
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            launch = session.plan(
                self.settings, self.engine, self.configuration, self.NAME, "", self.scratch.project, **options
            )
        return launch, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def quiet(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            yield out, err

    def write_keys(self, text: str, name: str = "keys.env") -> Path:
        path = self.scratch.tmp / name
        path.write_text(text)
        path.chmod(0o600)
        return path

    def assert_ended(self) -> None:
        """Nothing of a session is left; the model's server is untouched."""
        self.assertEqual(set(self.fake.containers()), {"tokencrate-llama", "tokencrate-llama-publish"})
        self.assertEqual(set(self.fake.volumes()), {"tokencrate-model"})
        self.assertEqual(list(self.sessions.iterdir()) if self.sessions.exists() else [], [])


class PlanTests(SessionTestCase):
    def test_all_is_retired_for_every_start(self) -> None:
        for egress in ("all", "all,pypi", "report,all"):
            with self.subTest(egress=egress), self.assertRaisesRegex(TokenCrateError, "report is the widest mode"):
                self.plan(egress=egress)

    def test_only_a_start_with_a_route_out_has_a_proxy_log(self) -> None:
        launch, _, _ = self.plan()
        self.assertEqual((launch.session.access, launch.session.log), ("offline", None))
        launch, _, _ = self.plan(egress="report")
        home = agenthome.agent_home_name(self.scratch.project)
        self.assertEqual(launch.session.log, self.settings.agents_dir / "egress" / home / "agent-x.jsonl")

    def test_the_judge_belongs_to_a_session_that_asks_for_it_while_it_runs(self) -> None:
        def judge(server: str = "true", features: str = "judge", **options) -> bool:
            self.configure(LLM_JUDGE_SERVER=server)
            return self.plan(feature_names=features, **options)[0].session.judge

        self.assertFalse(judge(), "no judge container")
        self.fake.add_role("judge")
        self.assertTrue(judge())
        self.assertTrue(judge(egress="pypi"))
        self.assertFalse(judge(server="false"))
        self.assertFalse(judge(features="coding"))
        self.fake.end("tokencrate-judge")
        self.assertFalse(judge(), "a judge container that ended")

    def test_an_offline_session_needs_the_model_server(self) -> None:
        # Without it a terminal session would reach nothing, so the refusal
        # names the cloud provider's list.
        self.configure(LLM_MODEL_SERVER="false")
        refusal = "^an offline session reaches only the local model, .*--cloud <allowlist>"
        with self.assertRaisesRegex(TokenCrateError, refusal):
            self.plan()
        with self.quiet(), self.assertRaisesRegex(TokenCrateError, refusal):
            agents.agent_check(self.settings, self.engine, self.configuration, "")
        self.assertEqual(self.fake.calls("run"), [])
        launch, _, _ = self.plan(egress="anthropic")
        self.assertEqual((launch.session.profile, launch.session.access), ("", "filtered"))

    def test_a_start_builds_the_images_it_runs(self) -> None:
        ui = features.load_ui(self.settings.root, "pi-web")
        node = images.node(self.settings)
        for options, built, pulled in (
            ({}, ["agent-pi"], False),
            ({"egress": "pypi"}, ["agent-pi", "session-proxy"], False),
            ({"egress": "report"}, ["agent-pi", "session-proxy"], False),
            ({"ports": (publish.Port(5000, 5000),)}, ["agent-pi"], True),
            ({"ui": ui}, ["agent-pi"], True),
        ):
            with self.subTest(options=options):
                self.building.reset_mock()
                launch, _, _ = self.plan(**options)
                with mock.patch.object(self.engine, "pull") as pull:
                    launch.build(self.engine)
                names = [call.args[1].name for call in self.building.call_args_list]
                self.assertEqual([name.removeprefix("tokencrate/").partition(":")[0] for name in names], built)
                self.assertEqual(pull.call_args_list, [mock.call(node)] if pulled else [])

    def test_cloud_needs_an_allowlist_and_names_the_lines_its_copy_holds(self) -> None:
        dummy = "sk-dummy-not-a-key-51e0"
        keys = self.write_keys(f"A_API_KEY=x\nANTHROPIC_API_KEY='{dummy}'\nOPENAI_API_KEY={dummy}\n")
        self.configure(LLM_CLOUD_KEYS_FILE=str(keys))
        with mock.patch.object(session, "cloud_keys_file") as checked:
            with self.assertRaisesRegex(TokenCrateError, "^--cloud needs a route out: .*--cloud anthropic"):
                self.plan(cloud=True)
            checked.assert_not_called()

        def names(egress: str) -> list[tuple[str, ...]]:
            return [copy.names for copy in self.plan(cloud=True, egress=egress)[0].session.copies]

        launch, out, err = self.plan(cloud=True, egress="anthropic")
        self.assertEqual([copy.names for copy in launch.session.copies], [("ANTHROPIC_API_KEY",)])
        self.assertIn(f"this session gets the lines ANTHROPIC_API_KEY of {keys}: prompts", err)
        self.assertIn("every process in the session can read those keys.", err)
        self.assertNotIn(dummy, out + err + str(launch))
        # A feature brings its list's keys, as a list named itself does.
        self.assertEqual(names("search,openai"), [("OPENAI_API_KEY",)])
        # With every host reachable, every line.
        self.assertEqual(names("report"), [("A_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")])
        _, _, err = self.plan(cloud=True, egress="report")
        self.assertIn(f"this session gets every line of {keys}", err)
        self.assertNotIn("allowlist", err)
        # A line the entrypoint could not read refuses the start before it,
        # naming the line, never the value.
        keys.write_text(f"ANTHROPIC_API_KEY={dummy}\r\n")
        with self.assertRaises(TokenCrateError) as caught:
            self.plan(cloud=True, egress="anthropic")
        self.assertEqual(str(caught.exception), "the cloud keys file line 1 has a carriage return; use LF line endings")

    def test_a_start_gets_the_git_tokens_of_the_hosts_it_reaches(self) -> None:
        tokens = self.settings.git_tokens_file
        tokens.parent.mkdir(parents=True, exist_ok=True)
        tokens.write_text("GIT_TOKEN_GITHUB_COM=dummy\nGIT_TOKEN_GITLAB_COM=dummy\n")
        tokens.chmod(0o600)
        launch, _, err = self.plan(egress="github,pypi")
        self.assertEqual([copy.names for copy in launch.session.copies], [("GIT_TOKEN_GITHUB_COM",)])
        self.assertIn("this session gets the Git tokens GIT_TOKEN_GITHUB_COM for Git over HTTPS", err)
        # No host with a line, or report mode: no copy.
        for egress in ("pypi", "report,github"):
            with self.subTest(egress=egress):
                launch, _, err = self.plan(egress=egress)
                self.assertEqual(launch.session.copies, ())
                self.assertNotIn("Git tokens", err)
        # A start that gets no token does not read the file.
        tokens.write_text("not a token line\n")
        self.assertEqual(self.plan(egress="report")[0].session.copies, ())
        with self.assertRaisesRegex(TokenCrateError, "the Git tokens file line 1 is not NAME=value"):
            self.plan(egress="github")
        tokens.unlink()
        self.assertEqual(self.plan(egress="github")[0].session.copies, ())


class HelperTests(SessionTestCase):
    """What a start creates beside the session's container, and that all of
    it goes with the session, however it ends."""

    def test_a_filtered_session_has_its_proxy_and_ports_while_it_runs(self) -> None:
        dummy = "dummy-not-a-token-9c2a"
        keys = self.write_keys(f"ANTHROPIC_API_KEY='{dummy}'\nOPENAI_API_KEY=other\n")
        self.configure(LLM_CLOUD_KEYS_FILE=str(keys))
        launch, _, _ = self.plan(egress="anthropic,pypi", cloud=True, ports=(publish.Port(5001, 5000),))
        directory, private = self.sessions / "agent-x", self.sessions / "agent-x.private"
        log = launch.session.log
        with self.quiet() as (out, _), launch.helpers(self.engine):
            self.assertEqual(
                {name for name in self.fake.containers() if "agent-x" in name},
                {"tokencrate-proxy-agent-x", "tokencrate-publish-agent-x"},
            )
            self.assertLessEqual(
                {"tokencrate-agent-x-proxy", "tokencrate-agent-x-in"},
                set(self.fake.volumes()),
            )
            self.assertIn("pypi.org files.pythonhosted.org", (directory / "session.conf").read_text())
            # The copy holds the line with its quotes removed, as the
            # entrypoint reads it, and nobody else may open it.
            copy = private / "cloud-keys"
            self.assertEqual(copy.read_text(), f"ANTHROPIC_API_KEY={dummy}\n")
            for path, mode in ((copy, 0o600), (private, 0o700), (log, 0o600), (log.parent, 0o700)):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, path)
            self.assertEqual(stat.S_IMODE(log.parent.parent.stat().st_mode), 0o700)
        self.assertIn(f"Egress allowlist (the proxy logs each request's host to {log}):", out.getvalue())
        self.assertIn("  pypi: pypi.org, files.pythonhosted.org - downloads only", out.getvalue())
        self.assertNotIn(dummy, out.getvalue() + str(self.fake.calls()))
        self.assert_ended()
        self.assertTrue(log.is_file(), "the log outlives its session")

    def test_a_report_session_is_told_that_every_host_is_reachable(self) -> None:
        launch, _, _ = self.plan(egress="report,pypi")
        self.assertEqual((launch.session.access, launch.policy.grants), ("report", ()))
        with self.quiet() as (_, err), launch.helpers(self.engine):
            pass
        self.assertIn("report mode: this session reaches every public host name through its proxy", err.getvalue())

    def test_a_plain_offline_session_creates_nothing_and_takes_no_lock(self) -> None:
        launch, _, _ = self.plan()
        self.fake.forget_calls()
        with mock.patch.object(self.engine, "lock") as lock, launch.helpers(self.engine):
            self.assertEqual(self.fake.calls(), [])
        lock.assert_not_called()
        self.assert_ended()

    def test_a_volume_marks_the_session_before_a_key_is_copied(self) -> None:
        # A wrapper killed before the volume leaves no copy, and one killed
        # after it a volume that the sweep finds.
        keys = self.write_keys("ANTHROPIC_API_KEY=x\n")
        self.configure(LLM_CLOUD_KEYS_FILE=str(keys))
        launch, _, _ = self.plan(egress="anthropic", cloud=True)
        private = self.sessions / "agent-x.private"
        seen = []

        def ensure(volume) -> None:
            seen.append((volume.name, private.exists()))
            raise KeyboardInterrupt

        with (
            mock.patch.object(self.engine, "ensure_volume", side_effect=ensure),
            self.assertRaises(KeyboardInterrupt),
            launch.helpers(self.engine),
        ):
            self.fail("the block ran")
        self.assertEqual(seen, [("tokencrate-agent-x-proxy", False)])

    def test_a_helper_that_does_not_start_ends_the_session(self) -> None:
        for change, message in (
            ({"FAKE_ENGINE_FAIL": "run .*--name tokencrate-proxy-"}, "docker run failed: .*the test makes this call"),
            (
                {"FAKE_ENGINE_STATE": "exited", "FAKE_ENGINE_LOGS": "no such file"},
                "the container tokencrate-proxy-agent-x is exited before it was ready. .*:\nno such file",
            ),
        ):
            with self.subTest(change=change):
                launch, _, _ = self.plan(egress="pypi")
                self.settings.environ.update(change)
                with (
                    self.quiet(),
                    self.assertRaisesRegex(TokenCrateError, message),
                    launch.helpers(self.engine),
                ):
                    self.fail("the block ran")
                for name in change:
                    del self.settings.environ[name]
                self.assert_ended()

    def test_a_helper_that_ended_during_the_session_is_reported(self) -> None:
        launch, _, _ = self.plan(egress="pypi")
        with self.quiet() as (_, err), launch.helpers(self.engine):
            pass
        self.assertEqual(err.getvalue(), "")
        self.settings.environ["FAKE_ENGINE_LOGS"] = "TokenCrate proxy: ready\nSquid is gone"
        with self.quiet() as (_, err), launch.helpers(self.engine):
            self.fake.end("tokencrate-proxy-agent-x")
        self.assertIn("tokencrate-proxy-agent-x ended while the session ran: ", err.getvalue())
        self.assertIn("Squid is gone", err.getvalue())
        self.assert_ended()

    def test_the_agent_goes_before_its_proxy(self) -> None:
        # The proxy then logs the tunnels the agent still had open.
        launch, _, _ = self.plan(egress="pypi", ports=(publish.Port(5001, 5000),))
        with self.quiet(), self.engine.lock():
            launch.start_helpers(self.engine)
        labels = {f"io.tokencrate.{key}": value for key, value in (("project", "tokencrate"), ("role", "agent"))}
        self.fake.add_container(self.NAME, {**labels, "io.tokencrate.session": "agent-x"})
        self.fake.forget_calls()
        session.end_session(self.engine, "agent-x")
        removed = [call[-1] for call in self.fake.calls("rm")]
        self.assertEqual(removed[0], f"id-{self.NAME}")
        self.assertEqual(set(removed[1:]), {"id-tokencrate-proxy-agent-x", "id-tokencrate-publish-agent-x"})
        self.assert_ended()

    def test_every_step_of_the_end_runs_and_the_first_failure_is_raised(self) -> None:
        launch, _, _ = self.plan(egress="pypi", ports=(publish.Port(5001, 5000),))

        def run(block) -> None:
            with self.quiet() as (_, err), launch.helpers(self.engine):
                self.settings.environ["FAKE_ENGINE_FAIL"] = "^stop .*(proxy|publish)-agent-x"
                block()
            self.fail(err.getvalue())

        with self.assertRaisesRegex(TokenCrateError, "^docker stop failed: .*; the next agent, ui, or up removes what"):
            run(lambda: None)
        self.assertFalse((self.sessions / "agent-x").exists())
        self.assertEqual(len([call for call in self.fake.calls("volume", "rm")]), 1)
        del self.settings.environ["FAKE_ENGINE_FAIL"]
        session.end_session(self.engine, "agent-x")
        self.assert_ended()
        # During an unwind, the failure that ended the session is raised.
        with self.assertRaises(KeyboardInterrupt):
            run(mock.Mock(side_effect=KeyboardInterrupt))

    def test_an_end_that_fails_says_why_and_what_removes_the_rest(self) -> None:
        # An engine that was killed says nothing.
        killed = subprocess.CompletedProcess([], -9, "", "")
        for name, remover in (
            ("agent-x", "the next agent, ui, or up removes what is left"),
            ("ui-pi-web", "bash bin/tokencrate ui stop pi-web removes what is left"),
        ):
            with (
                self.subTest(session=name),
                mock.patch("tokencrate.engine._run", return_value=killed),
                self.assertRaisesRegex(TokenCrateError, f"^docker container failed: exit status -9; {remover}$"),
            ):
                session.end_session(self.engine, name)

    def test_the_helpers_start_under_the_stack_lock(self) -> None:
        # A `down` or a sweep would otherwise take them for leftovers.
        launch, _, _ = self.plan(egress="pypi")
        start, held = self.engine.start, []

        def watched(container) -> None:
            with open(self.engine.lock_file) as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    held.append(container.role)
            start(container)

        with self.quiet(), mock.patch.object(self.engine, "start", watched), launch.helpers(self.engine):
            pass
        self.assertEqual(held, ["proxy"])

    def test_the_session_waits_until_its_proxy_listens(self) -> None:
        launch, _, _ = self.plan(egress="pypi")
        self.settings.environ["FAKE_ENGINE_LOGS"] = "TokenCrate proxy: starting"
        with (
            mock.patch.object(session, "HELPER_START_TIMEOUT", 0),
            self.quiet(),
            self.assertRaisesRegex(TokenCrateError, "tokencrate-proxy-agent-x did not become ready within 0s"),
            launch.helpers(self.engine),
        ):
            self.fail("the block ran")
        self.assert_ended()


class RunTests(SessionTestCase):
    """`agent` and `smoke --agent`, whose container `Engine.attach` runs in
    the foreground; a test puts its own function there."""

    def run_agent(self, attach, *, egress: str = "", arguments: tuple[str, ...] = (), **options) -> int:
        with mock.patch.object(self.engine, "attach", side_effect=attach) as self.attached:
            return agents.run_agent(
                self.settings,
                self.engine,
                self.configuration,
                "pi",
                profile="",
                project_dir=str(self.scratch.project),
                egress=egress,
                arguments=list(arguments),
                **options,
            )

    def test_an_offline_session_is_one_container_with_the_agents_status(self) -> None:
        with self.quiet(), mock.patch.object(self.engine, "lock") as lock:
            self.assertEqual(self.run_agent(lambda *_, **__: 3, arguments=("-p", "hi")), 3)
        (container,), options = self.attached.call_args
        self.assertRegex(container.name, "^tokencrate-agent-[0-9a-f]{12}$")
        self.assertEqual((container.command, container.network), (("pi", "-p", "hi"), "none"))
        self.assertEqual(options, {"tty": False})
        self.assertEqual(self.fake.calls("run"), [])
        lock.assert_not_called()

    def test_a_session_that_down_stopped_says_so_in_one_line(self) -> None:
        for status, line in ((143, "TokenCrate: the session's container was stopped from outside, "), (1, "")):
            with self.subTest(status=status), self.quiet() as (_, err):
                self.assertEqual(self.run_agent(lambda *_, status=status, **__: status), status)
            self.assertTrue(err.getvalue().startswith(line), err.getvalue())
            self.assertEqual(err.getvalue().count("\n"), 1 if line else 0)

    def test_a_session_does_not_mount_a_volume_that_is_not_this_projects(self) -> None:
        attach = self.engine.attach

        def foreign(*arguments, **options) -> int:
            # A `down` elsewhere removed the model's, and something else made
            # one of the same name.
            self.fake.add_volume("tokencrate-model")
            return attach(*arguments, **options)

        with self.quiet(), self.assertRaisesRegex(TokenCrateError, "the volume tokencrate-model is gone; run: .* up$"):
            self.run_agent(foreign)
        self.assertEqual(self.fake.calls("run"), [])

    def test_a_terminal_reaches_the_container_only_when_it_is_ours(self) -> None:
        for ours in (True, False):
            with self.quiet() as (_, err), mock.patch.object(agents, "terminal_is_ours", return_value=ours):
                self.run_agent(lambda *_, **__: 0)
            self.assertEqual(self.attached.call_args.kwargs, {"tty": ours})
            # Only a person at a terminal is told how to come back.
            self.assertEqual("run the same command with -- --continue" in err.getvalue(), ours)

    def test_an_older_stack_is_refused_before_anything_starts(self) -> None:
        self.fake.add_container("tokencrate-llama-1", OLDER_LLAMA)
        with self.assertRaisesRegex(TokenCrateError, "older TokenCrate version are present; run: .* up$"):
            self.run_agent(lambda *_, **__: 0)
        with self.assertRaisesRegex(TokenCrateError, "older TokenCrate version are present; run: .* up$"):
            agents.agent_check(self.settings, self.engine, self.configuration, "")
        self.assertEqual(self.fake.calls("run"), [])

    def test_a_session_with_a_route_out_prints_its_egress_on_stderr_when_it_ends(self) -> None:
        project = session.resolve_project_directory(self.settings, str(self.scratch.project))
        log = self.settings.agents_dir / "egress" / agenthome.agent_home_name(project) / "agent-000000000000.jsonl"
        log.parent.mkdir(parents=True)

        def request(host: str, result: str) -> str:
            fields = {"time": "1796766298.465", "method": "CONNECT", "host": host, "port": "443"}
            fields.update(status="200", result=result, sent="1500", received="2500")
            return json.dumps(fields) + "\n"

        # A start of the same name appends: its earlier lines are not this session's.
        log.write_text(request("earlier.example", "TCP_TUNNEL"), encoding="utf-8")

        def attach(*_args, **_options) -> int:
            with log.open("a", encoding="utf-8") as handle:
                handle.write(request("example.com", "TCP_TUNNEL") + request("localtest.me", "TCP_DENIED"))
            return 3

        with self.quiet() as (_, err), mock.patch.object(agents.secrets, "token_hex", return_value="000000000000"):
            status = self.run_agent(attach, egress="report")
        self.assertEqual(status, 3)
        self.assertIn(
            "TokenCrate: this session's egress through its proxy, 3.0 kB sent and 5.0 kB received:\n"
            "  reached 1 host:\n    example.com  4.0 kB\n"
            f"  refused 1 host, 1 request:\n    localtest.me  1 request\n  log: {log}\n",
            err.getvalue(),
        )
        self.assertNotIn("earlier.example", err.getvalue())
        # A log that went away is one line naming it, and the status stays.
        with self.quiet() as (_, err), mock.patch.object(agents.secrets, "token_hex", return_value="000000000000"):
            status = self.run_agent(lambda *_, **__: log.unlink() or 0, egress="report")
        self.assertEqual(status, 0)
        self.assertEqual(
            err.getvalue().splitlines()[-1], f"TokenCrate: this session's proxy log could not be read: {log}"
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

    def test_a_session_whose_proxy_did_not_start_prints_no_egress(self) -> None:
        self.settings.environ["FAKE_ENGINE_FAIL"] = "--name tokencrate-proxy-"
        with self.quiet() as (_, err), self.assertRaisesRegex(TokenCrateError, "docker run failed"):
            self.run_agent(lambda *_, **__: 0, egress="report")
        self.assertNotIn("this session's egress", err.getvalue())

    def check(self, attach, **options) -> int:
        with mock.patch.object(self.engine, "attach", side_effect=attach) as self.attached:
            return agents.agent_check(self.settings, self.engine, self.configuration, "", **options)

    def test_the_check_runs_its_script_and_removes_its_scratch_after_the_container(self) -> None:
        seen = []

        def attach(container, **_options) -> int:
            seen.append(container)
            self.assertTrue(Path(container.workdir).is_dir())
            raise KeyboardInterrupt

        with self.quiet(), self.assertRaises(KeyboardInterrupt):
            self.check(attach, egress="pypi")
        [container] = seen
        self.assertRegex(container.name, "^tokencrate-agent-check-[0-9a-f]{12}$")
        self.assertEqual(container.command, ("/usr/local/bin/tokencrate-agent-check",))
        environment = dict(container.environment)
        self.assertEqual(environment["TOKENCRATE_CHECK_ACCESS"], "filtered")
        self.assertIn("ok|llama has no network", environment["TOKENCRATE_HOST_FINDINGS"])
        self.assertRegex(container.workdir, "/tokencrate-agent-check-[^/]+/project$")
        self.assertFalse(Path(container.workdir).parent.exists())
        # The proxy's log is of the scratch project, and goes with it.
        self.assertEqual(list((self.settings.agents_dir / "egress").iterdir()), [])
        self.assert_ended()

    def test_a_port_the_host_did_not_reach_fails_the_check(self) -> None:
        port = publish.Port(free_port(), 5000)
        with self.quiet() as (out, _):
            self.assertEqual(self.check(lambda *_, **__: 0, ports=(port,)), 1)
        self.assertIn(f"[fail] the host did not reach session port 5000 at 127.0.0.1:{port.host}", out.getvalue())
        self.assertIn(f"[ok] the engine publishes host port {port.host} on 127.0.0.1 alone", out.getvalue())
        with self.quiet():
            self.assertEqual(self.check(lambda *_, **__: 4, ports=(port,)), 4)

    def test_the_check_judges_whether_the_model_services_can_download(self) -> None:
        # llama-server downloads a request's image URLs itself. Only no
        # network and getent's "not found" (2) pass; a probe that could not
        # run fails.
        self.fake.add_role("judge")
        self.assertEqual(
            agents.model_findings(self.engine).split(";"),
            [
                "ok|llama has no network",
                "ok|llama resolves no public name (example.com)",
                "ok|judge has no network",
                "ok|judge resolves no public name (example.com)",
            ],
        )
        llama = {"Id": "llama-id", "HostConfig": {"NetworkMode": "bridge"}, "State": {"Status": "running"}}
        for status, finding in (
            (0, "fail|llama resolves a public name (example.com), so it can download image URLs"),
            (126, "fail|llama: the resolver check did not run (getent exited 126)"),
        ):
            engine = mock.Mock()
            engine.running.side_effect = {"llama": llama}.get
            engine.command.return_value.returncode = status
            self.assertEqual(agents.model_findings(engine).split(";"), ["fail|llama has the network bridge", finding])
            self.assertEqual(engine.command.call_args.args, ("exec", "llama-id", "getent", "hosts", "example.com"))
        # Without a model service there is nothing to judge.
        engine.running.side_effect = {}.get
        self.assertEqual(agents.model_findings(engine), "")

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


class MemorySessionTests(SessionTestCase):
    """`agent pi --memory`: the store and the refusals."""

    def test_project_memory_is_a_store_in_the_projects_home(self) -> None:
        launch, _, err = self.plan(memory="project", feature_names="memory")
        store = launch.session.home / agenthome.MEMORY_DIRECTORY
        self.assertEqual(launch.session.memory, store)
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)
        self.assertEqual(err, "")
        container = services.agent(self.engine.host, self.settings, launch.session)
        target = f"{services.HOME}/{agenthome.MEMORY_DIRECTORY}"
        self.assertIn(services.Mount(str(store), target, read_only=False), container.mounts)

    def test_global_memory_is_one_store_for_every_project(self) -> None:
        launch, _, _ = self.plan(memory="global", feature_names="memory")
        store = self.settings.agents_dir / "pi" / agenthome.GLOBAL_MEMORY
        self.assertEqual(launch.session.memory, store)
        self.assertEqual(stat.S_IMODE(store.stat().st_mode), 0o700)

    def test_a_cloud_session_is_told_where_the_store_goes(self) -> None:
        self.configure(LLM_CLOUD_KEYS_FILE=str(self.write_keys("A_API_KEY=x\n")))
        _, _, err = self.plan(memory="global", feature_names="memory", egress="report", cloud=True)
        self.assertIn("the notes the global memory puts in a prompt go to the cloud model", err)

    def test_a_session_with_a_route_out_is_warned_about_the_global_store(self) -> None:
        warning = "the global memory store holds every project's notes, and this session has a route out"
        for memory, egress, expected in (
            ("global", "report", True),
            ("global", "", False),
            ("project", "report", False),
        ):
            with self.subTest(memory=memory, egress=egress):
                _, _, err = self.plan(memory=memory, feature_names="memory", egress=egress)
                self.assertEqual(warning in err, expected, err)

    def test_refusals_come_before_the_pre_flight(self) -> None:
        with mock.patch.object(session, "require_session_ready") as ready:
            with self.assertRaisesRegex(TokenCrateError, "^--memory needs the memory feature"):
                self.plan(feature_names="coding", memory="project")
            with self.assertRaisesRegex(TokenCrateError, "^unknown feature: hindsight"):
                self.plan(feature_names="hindsight", memory="project")
            ready.assert_not_called()
        # A linked store is refused like a linked home.
        store = session.agent_home_directory(self.settings, "pi", self.scratch.project) / agenthome.MEMORY_DIRECTORY
        store.parent.mkdir(parents=True)
        store.symlink_to(self.scratch.tmp)
        with self.assertRaisesRegex(TokenCrateError, "is a symbolic link"):
            self.plan(feature_names="memory", memory="project")

    def test_the_cli_takes_a_scope(self) -> None:
        project = str(self.scratch.project)
        refused = self.scratch.run("agent", "pi", "--dir", project, "--memory", "everything")
        self.assertIn("--memory requires project or global", refused.stderr)


class RenderNodeTests(SessionTestCase):
    """The render node a feature asks for, found in a fake sysfs tree; a
    link to /dev/null (1:3) stands in for a device node."""

    def setUp(self) -> None:
        super().setUp()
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

    def test_the_plan_refuses_before_the_pre_flight_and_passes_the_node(self) -> None:
        with (
            mock.patch.object(session, "require_session_ready") as ready,
            mock.patch.object(session, "render_node", side_effect=TokenCrateError("igpu needs a render node")),
            self.assertRaises(TokenCrateError),
        ):
            self.plan(feature_names="igpu")
        ready.assert_not_called()
        with mock.patch.object(session, "render_node", return_value="/dev/dri/renderD128") as found:
            launch, out, err = self.plan(feature_names="igpu")
            self.assertEqual([entry.name for entry in found.call_args.args[0]], ["display", "igpu"])
            self.assertIn("GPU render node: /dev/dri/renderD128, passed to the agent container.", out)
            self.assertEqual(launch.session.render_node, "/dev/dri/renderD128")
            # A model service on the same GPU is a warning, not a refusal.
            self.assertNotIn("shares the AMD GPU", err)
            self.configure(LLM_DEVICE="amd")
            _, _, err = self.plan(feature_names="igpu")
        self.assertIn(
            "TokenCrate: igpu shares the AMD GPU with the model server or the judge service: rendering and the model "
            "slow each other, and the model's memory (GTT on an integrated GPU) leaves less for rendering.\n",
            err,
        )
        # No feature selected, so nothing asks.
        launch, _, _ = self.plan(feature_names="")
        self.assertEqual(launch.session.render_node, "")


class CloudSessionTests(unittest.TestCase):
    """What a user observes from bin/tokencrate, through the fake engine,
    which prints the names of the credential variables it sees and of those
    in the key copies a `run` mounts."""

    PROFILE = "qwen3.8-27b-q4-mtp-2x128k"

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.scratch.render_fixture(self.PROFILE)
        self.fake = FakeEngine(self.scratch)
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

    def agent_run(self) -> list[str]:
        """The arguments of the last foreground container."""
        return [call for call in self.fake.calls("run") if "--detach" not in call][-1]

    def test_a_signal_during_the_end_cannot_cut_it_short(self) -> None:
        for prefix, signum, status in (
            ([], signal.SIGINT, 0),
            ([], signal.SIGHUP, 128 + signal.SIGHUP),
            ([str(shutil.which("nohup"))], signal.SIGHUP, 0),
            ([], signal.SIGTERM, 128 + signal.SIGTERM),
        ):
            with self.subTest(prefix=prefix, signal=signum.name):
                self.assertNotIn("failed", self.end_with_signal(signum, status, prefix=prefix))
                self.assertEqual(set(self.fake.volumes()), {"tokencrate-model"})

    def test_a_signal_during_the_end_does_not_hide_what_could_not_be_removed(self) -> None:
        err = self.end_with_signal(signal.SIGTERM, 128 + signal.SIGTERM, FAKE_ENGINE_FAIL="^volume rm ")
        self.assertRegex(err, "volume rm failed.*; the next agent, ui, or up removes what is left")

    def end_with_signal(self, signum: signal.Signals, status: int, prefix: Sequence[str] = (), **overrides) -> str:
        # From the terminal the signal goes to the whole process group.
        slow = self.scratch.tmp / "engine.slow"
        slow.unlink(missing_ok=True)
        with subprocess.Popen(
            [*prefix, sys.executable, "-m", "tokencrate", *self.agent("--egress", "pypi")],
            cwd=self.scratch.root,
            env=self.scratch.environment(**self.running, FAKE_ENGINE_SLOW="^stop ", **overrides),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        ) as wrapper:
            deadline = time.monotonic() + 30
            while not slow.exists() and wrapper.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            os.killpg(wrapper.pid, signum)
            _, err = wrapper.communicate(timeout=30)
        self.assertTrue(slow.exists(), err)
        self.assertEqual(wrapper.returncode, status, err)
        self.assertEqual(set(self.fake.containers()), {"tokencrate-llama", "tokencrate-llama-publish"})
        return err

    def test_without_cloud_a_session_stays_local_whatever_is_configured(self) -> None:
        for flags, access in (((), None), (("--egress", "report"), "1")):
            with self.subTest(flags=flags):
                output = self.succeed(*self.agent(*flags))
                self.assertIn("env_keys= cloud_keys= ", output)
                variables = environment(self.agent_run())
                self.assertEqual(variables.get("TOKENCRATE_EGRESS_REPORT"), access)
                self.assertNotIn("TOKENCRATE_CLOUD", variables)
                self.assertNotIn("this session gets", output)

    def test_cloud_mounts_a_copy_of_its_providers_lines_read_only_and_implies_egress(self) -> None:
        output = self.succeed(*self.agent("--cloud", "report"))
        self.assertIn(f"this session gets every line of {self.keys}", output)
        self.assertIn("every process in the session can read those keys", output)
        # Only the agent's container mounts the copy, and no key is ever in
        # the engine's environment or arguments. Report mode reaches every
        # host, so it gets every line.
        self.assertIn("env_keys= cloud_keys=ANTHROPIC_API_KEY,OPENAI_API_KEY,0o600/0o700 ", output)
        run = self.agent_run()
        variables = environment(run)
        self.assertEqual((variables["TOKENCRATE_CLOUD"], variables["TOKENCRATE_EGRESS_REPORT"]), ("1", "1"))
        source, writable = binds(run)[keyfiles.CLOUD_KEYS_MOUNT_TARGET]
        self.assertRegex(source, r"/build/sessions/tokencrate/agent-[0-9a-f]{12}\.private/cloud-keys$")
        self.assertFalse(writable)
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
        self.assertNotIn("sk-ant-test", output + str(self.fake.calls()))
        self.assertNotIn("sk-openai-test", output + str(self.fake.calls()))
        self.assertEqual(list((self.scratch.root / "build" / "sessions" / "tokencrate").iterdir()), [])
        # A Git token line in the file refuses the start, naming the line.
        self.keys.write_text("ANTHROPIC_API_KEY=sk-ant-test\nGIT_TOKEN_GITHUB_COM=sk-ant-test\n")
        self.expect_failure("the cloud keys file line 2 sets GIT_TOKEN_GITHUB_COM", *self.agent("--cloud", "anthropic"))

    def test_the_terminal_is_attached_only_when_the_session_runs_in_one(self) -> None:
        # Under a pipe (a script, cron, CI) the engine attaches no terminal,
        # which would otherwise stop a background job on SIGTTOU; a session
        # started from a terminal keeps it.
        piped = self.succeed(*self.agent(), "--", "-p", "hi")
        self.assertRegex(piped, r"run stdin=(?!tty).*args=run (?!.*--tty).*--interactive .* pi -p hi")
        self.assertRegex(self.on_a_terminal(), r"run stdin=tty .*args=run .*--tty .* pi -p hi")

    def test_a_terminal_the_wrapper_may_not_read_is_kept_from_the_engine(self) -> None:
        # `timeout` moves itself and the wrapper into a new process group
        # (unless it is already a group leader, which a shell's job or an
        # exec makes it; hence the `sh -c` with a second command, so the
        # shell forks): the terminal's foreground group is another one, so
        # the engine gets /dev/null on stdin instead of the terminal it
        # would read from and stop the job with SIGTTIN.
        tool_path(Path(self.scratch.tools), "sh", "timeout")
        on_terminal = self.on_a_terminal("sh", "-c", 'timeout 60 "$@"; exit $?', "sh")
        self.assertRegex(on_terminal, r"run stdin=devnull .*args=run (?!.*--tty).* pi -p hi")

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

    def ui(self, *flags: str, **overrides: str) -> str:
        port = str(self.scratch.ui_port)
        self.fake.add_ui("pi-web", port)
        with self.scratch.ui_listener():
            return self.succeed(
                *("ui", "pi-web", "--profile", self.PROFILE, "--dir", self.project, "--port", port, *flags), **overrides
            )

    def mounted(self, target: str) -> list[str]:
        """The roles of the containers that mount a key copy."""
        return [
            item["Config"]["Labels"]["io.tokencrate.role"]
            for item in self.fake.containers().values()
            if item["Arguments"] and target in binds(item["Arguments"])
        ]

    def test_only_the_ui_container_mounts_the_copies(self) -> None:
        dummy = "dummy-not-a-token-77d0"
        tokens = self.scratch.tmp / "git-tokens.env"
        tokens.write_text(f"GIT_TOKEN_GITHUB_COM={dummy}\nGIT_TOKEN_GITLAB_COM={dummy}\n")
        tokens.chmod(0o600)
        output = self.ui("--cloud", "anthropic,github", LLM_GIT_TOKENS_FILE=str(tokens))
        self.assertIn(f"this session gets the lines ANTHROPIC_API_KEY of {self.keys}", output)
        self.assertIn("this session gets the Git tokens GIT_TOKEN_GITHUB_COM", output)
        self.assertEqual(self.mounted(keyfiles.CLOUD_KEYS_MOUNT_TARGET), ["ui"])
        self.assertEqual(self.mounted(keyfiles.GIT_TOKENS_MOUNT_TARGET), ["ui"])
        private = self.scratch.root / "build" / "sessions" / "tokencrate" / "ui-pi-web.private"
        self.assertEqual((private / "cloud-keys").read_text(), "ANTHROPIC_API_KEY=sk-ant-test\n")
        self.assertEqual((private / "git-tokens").read_text(), f"GIT_TOKEN_GITHUB_COM={dummy}\n")
        self.assertNotIn(dummy, output + str(self.fake.calls()))
        self.assertNotIn("sk-ant-test", output + str(self.fake.calls()))
        self.succeed("ui", "stop", "pi-web")
        self.assertFalse(private.exists())

    def test_a_terminal_session_gets_its_git_tokens_as_a_copy(self) -> None:
        dummy = "dummy-not-a-token-77d0"
        tokens = self.scratch.tmp / "git-tokens.env"
        tokens.write_text(f"GIT_TOKEN_GITHUB_COM={dummy}\nGIT_TOKEN_GITLAB_COM={dummy}\n")
        tokens.chmod(0o600)
        output = self.succeed(*self.agent("--egress", "github"), LLM_GIT_TOKENS_FILE=str(tokens))
        self.assertIn("git_tokens=GIT_TOKEN_GITHUB_COM,0o600/0o700 ", output)
        [proxy] = [call for call in self.fake.calls("run") if "--detach" in call and "proxy" in str(call)]
        self.assertNotIn(".private", str(proxy))
        self.assertNotIn(dummy, output + str(self.fake.calls()))
        self.assertEqual(list((self.scratch.root / "build" / "sessions" / "tokencrate").iterdir()), [])

    def test_the_containment_check_carries_no_key(self) -> None:
        for flags, access in (((), "offline"), (("--egress", "report"), "report")):
            with self.subTest(flags=flags):
                output = self.succeed("smoke", "--agent", "pi", "--profile", self.PROFILE, *flags)
                self.assertIn("env_keys= cloud_keys= ", output)
                variables = environment(self.agent_run())
                self.assertEqual(variables["TOKENCRATE_CHECK_ACCESS"], access)
                self.assertNotIn("TOKENCRATE_CLOUD", variables)
        self.expect_failure("--egress applies to smoke --agent", "smoke", "--egress", "--profile", self.PROFILE)


class SessionReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)

    def test_a_failed_build_cannot_advertise_a_new_profile_to_an_old_router(self) -> None:
        settings = env.load(self.scratch.root, self.scratch.environment(LLM_DEFAULT_PROFILE="ci-small"))
        llama = {"Id": "old-router", "Config": {"Labels": {}}, "State": {"Status": "running"}}
        for kind in ("weights", "profiles"):
            shutil.copy(SOURCE_ROOT / "tests/fixtures" / kind / "ci-small.toml", settings.config_dir / kind)
        configuration = profiles.load(settings.config_dir, 999999)
        for entry in configuration.weights_catalog["ci-small"].files:
            path = settings.weights_dir / entry.destination
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        engine = mock.MagicMock()
        engine.running.return_value = llama
        engine.containers.return_value = []
        engine.host = services.Host("podman", "tokencrate", 1000, 1000)
        with contextlib.redirect_stdout(io.StringIO()):
            runtime.render(settings, configuration)
        llama["Config"]["Labels"][CONFIG_LABEL] = runtime.config_digest(settings)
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
        with self.assertRaisesRegex(TokenCrateError, "runs an older configuration"):
            session.require_session_ready(settings, engine, configuration, "ci-added")
        llama["Config"]["Labels"][CONFIG_LABEL] = runtime.config_digest(settings)
        session.require_session_ready(settings, engine, configuration, "ci-added")
