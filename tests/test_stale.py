"""The sweep of what a killed wrapper left behind (`stale.sweep`), on a fake
engine: the sessions without an owner, and nothing else."""

from __future__ import annotations

import contextlib
import io
import os
import signal
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.fake_engine import FakeEngine
from tests.support import Scratch
from tokencrate import runtime, session, stale
from tokencrate.containers import PROJECT_LABEL, ROLE_LABEL, SESSION_LABEL, WRAPPER_LABEL

# A wrapper mark no process carries: its wrapper was killed.
DEAD = "999999999:1"


class SweepTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.fake = FakeEngine(self.scratch)
        self.engine = self.fake.engine()
        self.live = session.process_mark(os.getpid())

    def session(
        self, session: str, mark: str, *, state: str = "running", helpers: bool = True, project: str = "tokencrate"
    ) -> None:
        """A session's volume and helpers, and its own container in `state`
        unless that is empty."""
        labels = {PROJECT_LABEL: project, SESSION_LABEL: session, WRAPPER_LABEL: mark}
        self.fake.add_volume(f"{project}-{session}-proxy", labels)
        if helpers:
            for role in ("proxy", "publish"):
                self.fake.add_container(f"tokencrate-{role}-{session}", {**labels, ROLE_LABEL: role})
        if state:
            role = "ui" if session.startswith("ui-") else "agent"
            self.fake.add_container(f"tokencrate-{session}", {**labels, ROLE_LABEL: role}, state=state)
        self.files(session).mkdir(parents=True)

    def files(self, session: str) -> Path:
        return self.scratch.root / "build" / "sessions" / "tokencrate" / f"{session}.private"

    def left(self) -> set[str]:
        return {*self.fake.containers(), *self.fake.volumes()}

    def test_a_killed_wrappers_session_goes_once_its_agent_is_gone(self) -> None:
        for state in ("", "exited"):
            with self.subTest(state=state):
                self.session("agent-1", DEAD, state=state)
                stale.sweep(self.engine)
                self.assertEqual(self.left(), set())
                self.assertFalse(self.files("agent-1").exists())

    def test_a_volume_alone_is_enough_to_find_a_killed_start(self) -> None:
        self.session("agent-1", DEAD, state="", helpers=False)
        stale.sweep(self.engine)
        self.assertEqual(self.left(), set())
        self.assertFalse(self.files("agent-1").exists())

    def test_the_key_copies_go_before_the_volume_that_leads_to_them(self) -> None:
        def remove(kind: str, **_) -> None:
            if kind == "volume":
                self.assertFalse(self.files("agent-1").exists())
                volumes.append(end)

        volumes: list[object] = []
        self.session("agent-1", DEAD, state="")
        for end in (stale.sweep, runtime.stop_stack):
            self.files("agent-1").mkdir(parents=True, exist_ok=True)
            with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(self.engine, "remove_all", remove):
                end(self.engine)
        self.assertEqual(volumes, [stale.sweep, runtime.stop_stack])

    def test_what_still_has_an_owner_is_left_alone(self) -> None:
        # The wrapper was killed, but the agent lives on.
        self.session("agent-1", DEAD)
        # Between the volume and the agent's `run`, only the wrapper's mark
        # tells a start from a leftover.
        self.session("agent-2", self.live, state="")
        self.session("agent-3", self.live, state="", helpers=False)
        # `ui` returns once the UI runs; one that failed stays for its logs.
        self.session("ui-web", DEAD)
        self.session("ui-failed", DEAD, state="exited")
        # Another checkout's.
        self.session("agent-4", DEAD, state="", project="other")
        self.fake.add_role("llama")
        before = self.left()
        with mock.patch.object(self.engine, "lock") as lock:
            stale.sweep(self.engine)
        self.assertEqual(self.left(), before)
        self.assertTrue(self.files("agent-1").is_dir())
        lock.assert_not_called()

    def test_a_start_that_ends_its_creation_meanwhile_is_not_swept(self) -> None:
        # The first listing saw a leftover; under the lock, its agent runs.
        self.session("agent-1", DEAD, state="")

        @contextlib.contextmanager
        def lock(_command: str):
            labels = {PROJECT_LABEL: "tokencrate", SESSION_LABEL: "agent-1", ROLE_LABEL: "agent"}
            self.fake.add_container("tokencrate-agent-1", labels)
            yield

        with mock.patch.object(self.engine, "lock", lock):
            stale.sweep(self.engine)
        self.assertIn("tokencrate-proxy-agent-1", self.left())

    def test_what_cannot_be_removed_is_named_and_does_not_stop_the_start(self) -> None:
        self.session("agent-1", DEAD, state="")
        self.session("agent-2", DEAD, state="")
        self.engine.settings.environ["FAKE_ENGINE_FAIL"] = "^stop id-tokencrate-proxy-agent-1$"
        with contextlib.redirect_stderr(io.StringIO()) as err:
            stale.sweep(self.engine)
        self.assertRegex(err.getvalue(), "the ended session agent-1 left something behind: docker stop failed: ")
        self.assertEqual(self.left(), {"tokencrate-proxy-agent-1"})

    def test_a_killed_wrapper_that_nobody_reaped_counts_as_gone(self) -> None:
        child = subprocess.Popen(["sleep", "60"])
        mark = session.process_mark(child.pid)
        self.assertTrue(session.process_alive(mark))
        child.send_signal(signal.SIGKILL)
        deadline = time.monotonic() + 5
        while session.process_mark(child.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            # A zombie keeps its /proc entry and start time until reaped.
            self.assertTrue(os.path.exists(f"/proc/{child.pid}"))
            self.assertFalse(session.process_alive(mark))
        finally:
            child.wait()
