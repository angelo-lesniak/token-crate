"""The sweep of what a killed wrapper left behind (`stale.sweep`): port
forwarders, session proxies, and session networks, against a fake engine
that holds containers and networks in memory."""

from __future__ import annotations

import contextlib
import copy
import io
import os
import signal
import subprocess
import time
import unittest
import unittest.mock

from tests.support import Scratch
from tokencrate import TokenCrateError, engine, env, publish, stale

PROJECT = "tokencrate"
# A wrapper mark no process carries: its wrapper was killed.
DEAD = "999999999:1"


def container(name: str, service: str, *networks: str, project: str = PROJECT, state: str = "running") -> dict:
    return {
        "Id": name,
        "Name": f"/{name}",
        "State": {"Status": state},
        "Config": {"Labels": {engine.PROJECT_LABEL: project, engine.SERVICE_LABEL: service}},
        "NetworkSettings": {"Networks": {f"{project}_{network}": {"IPAddress": "10.90.0.2"} for network in networks}},
    }


class FakeEngine(engine.Engine):
    """Containers and networks in memory, each with its project; the
    engine's lookups filter by this project's label, as the real ones do."""

    def __init__(self, settings: env.Settings) -> None:
        super().__init__("podman", settings)
        self.held: dict[str, dict] = {}
        self.networks: dict[str, dict] = {}
        self.removed: list[str] = []

    def add(self, item: dict) -> None:
        self.held[item["Id"]] = item

    def add_network(self, network: str, mark: str, project: str = PROJECT, network_id: str = "") -> None:
        labels = {engine.PROJECT_LABEL: project, engine.WRAPPER_LABEL: mark}
        name = f"{project}_{network}"
        self.networks[name] = {"id": network_id or f"id-{name}", "labels": labels}

    def mine(self, labels: dict) -> bool:
        return labels.get(engine.PROJECT_LABEL) == self.settings.project_name

    def containers(self, *, all_states: bool = True) -> list[dict]:
        return [
            item
            for item in self.held.values()
            if self.mine(item["Config"]["Labels"]) and (all_states or item["State"]["Status"] == "running")
        ]

    def container_state(self, container_id: str) -> str:
        # The sweep decides from its one listing: a failed inspect of a
        # single container must not read as a removed one.
        raise AssertionError(f"the sweep inspected {container_id} on its own")

    def lock(self, command: str = ""):
        # A start waits for no `smoke --agent` or `ui` to sweep.
        raise AssertionError(f"the sweep took the stack lock ({command})")

    def remove_containers(self, owned: list[dict]) -> None:
        for item in owned:
            self.held.pop(item["Id"], None)
            self.removed.append(item["Id"])

    def command(self, *args: str, **_kwargs) -> subprocess.CompletedProcess:
        assert args[:2] == ("network", "ls"), args
        names = [name for name, document in self.networks.items() if self.mine(document["labels"])]
        return subprocess.CompletedProcess(args, 0, "\n".join(names) + "\n", "")

    def network_document(self, network: str, *, missing_ok: bool = False) -> dict | None:
        return self.networks.get(f"{self.settings.project_name}_{network}")

    def remove_network(self, network: str) -> None:
        raise AssertionError(f"the sweep removed {network} by name")

    def remove_network_id(self, network_id: str) -> bool:
        name = next((name for name, document in self.networks.items() if document["id"] == network_id), None)
        if name is None:
            return False
        attached = [item["Id"] for item in self.held.values() if name in item["NetworkSettings"]["Networks"]]
        if attached:
            raise TokenCrateError(f"podman network rm failed: {name} is in use by {attached}")
        del self.networks[name]
        self.removed.append(name)
        return True


class SweepTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.settings = env.load(self.scratch.root, self.scratch.environment())
        self.engine = FakeEngine(self.settings)
        self.live = engine.process_mark(os.getpid())

    def session(self, rest: str, mark: str, *, agent: str = "running", forwarder: bool = False) -> None:
        """A filtered session's network, proxy, agent (unless `agent` is
        `removed`), and with `forwarder` its port forwarder."""
        network = f"session-{rest}"
        self.engine.add_network(network, mark)
        self.engine.add(container(f"tokencrate-proxy-{rest}", "session-proxy", "default", network))
        if agent != "removed":
            self.engine.add(container(f"tokencrate-{rest}", "agent-pi", network, "filtered", state=agent))
        if forwarder:
            self.engine.add(container(f"tokencrate-publish-{rest}", publish.SERVICE, "port-publish", network))
        (self.settings.build_dir / "sessions" / rest).mkdir(parents=True)

    def test_a_killed_wrappers_forwarder_proxy_and_network_go_once_the_agent_is_gone(self) -> None:
        self.session("agent-1", DEAD, agent="removed", forwarder=True)
        stale.sweep(self.engine)
        self.assertEqual(
            self.engine.removed,
            ["tokencrate-publish-agent-1", "tokencrate-proxy-agent-1", "tokencrate_session-agent-1"],
        )
        self.assertEqual(self.engine.held, {})
        self.assertFalse((self.settings.build_dir / "sessions" / "agent-1").exists())

    def test_a_killed_wrapper_that_nobody_reaped_counts_as_gone(self) -> None:
        child = subprocess.Popen(["sleep", "60"])
        mark = engine.process_mark(child.pid)
        self.assertTrue(engine.process_alive(mark))
        child.send_signal(signal.SIGKILL)
        deadline = time.monotonic() + 5
        while engine.process_mark(child.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            # A zombie keeps its /proc entry and start time until reaped.
            self.assertTrue(os.path.exists(f"/proc/{child.pid}"))
            self.assertFalse(engine.process_alive(mark))
        finally:
            child.wait()

    def test_a_session_whose_agent_still_runs_is_left_alone(self) -> None:
        # The wrapper was killed, but the agent and so the session live on.
        self.session("agent-1", DEAD, forwarder=True)
        stale.sweep(self.engine)
        self.assertEqual(self.engine.removed, [])
        self.assertTrue((self.settings.build_dir / "sessions" / "agent-1").is_dir())

    def test_a_start_whose_wrapper_lives_is_left_alone_before_its_agent_exists(self) -> None:
        # Between the proxy's start and the agent's `run`, only the
        # wrapper's mark on the network tells a start from a leftover.
        self.session("agent-1", self.live, agent="removed")
        self.engine.add_network("session-agent-2", self.live)
        stale.sweep(self.engine)
        self.assertEqual(self.engine.removed, [])

    def test_a_ui_keeps_its_session_after_its_wrapper_exits(self) -> None:
        # `ui` returns once the UI runs; a UI that failed stays for logs.
        for state in ("running", "exited"):
            with self.subTest(state=state):
                self.engine.held.clear()
                self.engine.networks.clear()
                self.engine.add_network("session-ui-web", DEAD)
                self.engine.add(container("tokencrate-proxy-ui-web", "session-proxy", "default", "session-ui-web"))
                self.engine.add(container("tokencrate-ui-web", "agent-ui", "ui", "session-ui-web", state=state))
                stale.sweep(self.engine)
                self.assertEqual(self.engine.removed, [])

    def test_a_forwarder_whose_target_is_not_running_is_removed(self) -> None:
        self.engine.add(container("tokencrate-publish-agent-1", publish.SERVICE, "port-publish", "agents"))
        self.engine.add(container("tokencrate-agent-1", "agent-pi", "agents"))
        self.engine.add(container("tokencrate-publish-agent-2", publish.SERVICE, "port-publish", "agents"))
        self.engine.add(container("tokencrate-publish-ui-web", publish.SERVICE, "port-publish", "ui"))
        self.engine.add(container("tokencrate-ui-web", "agent-ui", "ui", state="exited"))
        stale.sweep(self.engine)
        self.assertEqual(self.engine.removed, ["tokencrate-publish-agent-2", "tokencrate-publish-ui-web"])

    def test_an_empty_session_network_goes_and_another_projects_objects_stay(self) -> None:
        self.engine.add_network("session-agent-1", DEAD)
        self.engine.add_network("session-agent-2", DEAD, project="other")
        self.engine.add(container("tokencrate-proxy-agent-2", "session-proxy", "session-agent-2", project="other"))
        self.engine.add(container("tokencrate-publish-agent-3", publish.SERVICE, "port-publish", project="other"))
        self.engine.add_network("agents", "")
        stale.sweep(self.engine)
        self.assertEqual(self.engine.removed, ["tokencrate_session-agent-1"])

    def test_what_a_ui_start_recreates_under_the_same_names_meanwhile_stays(self) -> None:
        # The sweep's listing shows a UI that `ui` is replacing: its old
        # forwarder and proxy, no UI container, and its old network.
        directory = self.settings.build_dir / "sessions" / "ui-web"
        directory.mkdir(parents=True)
        self.engine.add_network("session-ui-web", DEAD, network_id="old")
        forwarder = container("tokencrate-publish-ui-web", publish.SERVICE, "port-publish", "session-ui-web")
        proxy = container("tokencrate-proxy-ui-web", "session-proxy", "default", "session-ui-web")
        self.engine.add({**forwarder, "Id": "forwarder-old"})
        self.engine.add({**proxy, "Id": "proxy-old"})
        listing = self.engine.containers()
        inspect = self.engine.network_document

        def replaced(*_args, **_kwargs) -> list[dict]:
            # The start removes the old containers and starts the new
            # forwarder right after the sweep's listing.
            self.engine.held.clear()
            self.engine.add({**forwarder, "Id": "forwarder-new"})
            return listing

        def recreated(network: str, **kwargs) -> dict | None:
            # And replaces the network and its configuration right after
            # the sweep inspected the old one.
            document = inspect(network, **kwargs)
            self.engine.networks.clear()
            self.engine.add_network("session-ui-web", self.live, network_id="new")
            (directory / "squid.conf").write_text("new\n", encoding="utf-8")
            return document

        with (
            unittest.mock.patch.object(self.engine, "containers", replaced),
            unittest.mock.patch.object(self.engine, "network_document", recreated),
        ):
            stale.sweep(self.engine)
        self.assertEqual(self.engine.removed, ["forwarder-old", "proxy-old"])
        self.assertEqual(list(self.engine.held), ["forwarder-new"])
        self.assertEqual(self.engine.networks["tokencrate_session-ui-web"]["id"], "new")
        self.assertTrue((directory / "squid.conf").is_file())

    def test_a_ui_start_that_finishes_during_the_sweep_keeps_its_proxy(self) -> None:
        # A detached `ui --egress` start: network and proxy up, wrapper
        # alive, no UI container yet. Right after the sweep's first read
        # of the engine, the start runs its UI and its wrapper exits.
        self.engine.add_network("session-ui-web", self.live)
        self.engine.add(container("tokencrate-proxy-ui-web", "session-proxy", "default", "session-ui-web"))
        reads = {"containers": self.engine.containers, "network_document": self.engine.network_document}
        finished = []

        def read(name: str):
            def call(*args, **kwargs):
                result = copy.deepcopy(reads[name](*args, **kwargs))
                if not finished:
                    finished.append(name)
                    self.engine.add(container("tokencrate-ui-web", "agent-ui", "ui", "session-ui-web"))
                    self.engine.networks["tokencrate_session-ui-web"]["labels"][engine.WRAPPER_LABEL] = DEAD
                return result

            return call

        with (
            unittest.mock.patch.object(self.engine, "containers", read("containers")),
            unittest.mock.patch.object(self.engine, "network_document", read("network_document")),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            stale.sweep(self.engine)
        self.assertEqual(finished, ["network_document"])
        self.assertEqual(self.engine.removed, [])
        self.assertEqual(stderr.getvalue(), "")

    def test_a_session_network_another_container_holds_is_named_and_left(self) -> None:
        self.session("agent-1", DEAD, agent="removed")
        self.engine.add(container("tokencrate-stray", "agent-pi", "session-agent-1"))
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            stale.sweep(self.engine)
        self.assertEqual(self.engine.removed, ["tokencrate-proxy-agent-1"])
        self.assertIn("tokencrate_session-agent-1", self.engine.networks)
        self.assertIn("the session of tokencrate-agent-1 was left", stderr.getvalue())
        self.assertIn("bash bin/tokencrate down removes what is left", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
