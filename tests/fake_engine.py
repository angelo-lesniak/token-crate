"""What the fake engine (tests/fixtures/engine-bin) holds after a test drove
the wrapper: its containers, volumes, and networks, and the calls it got."""

from __future__ import annotations

import csv
import json

from tests.support import Scratch
from tokencrate import engine, env
from tokencrate.containers import PROJECT_LABEL, ROLE_LABEL
from tokencrate.services import SESSION_LABEL, UI_LABEL


class FakeEngine:
    def __init__(self, scratch: Scratch) -> None:
        self.scratch = scratch
        self.path = scratch.root.parent / "engine.json"

    def engine(self, name: str = "docker", **overrides: str) -> engine.Engine:
        """The product's engine on this fake, with the scratch settings; a
        test drives it in its own process."""
        settings = env.load(self.scratch.root, self.scratch.environment(CONTAINER_ENGINE=name, **overrides))
        return engine.Engine(name, settings)

    def _state(self) -> dict:
        empty = {"container": {}, "volume": {}, "network": {}, "calls": []}
        return json.loads(self.path.read_text()) if self.path.exists() else empty

    def _change(self, kind: str, name: str, document: dict) -> None:
        state = self._state()
        state[kind][name] = document
        self.path.write_text(json.dumps(state))

    def containers(self) -> dict[str, dict]:
        return self._state()["container"]

    def volumes(self) -> dict[str, dict]:
        return self._state()["volume"]

    def networks(self) -> dict[str, dict]:
        return self._state()["network"]

    def role(self, role: str) -> dict:
        """The one container with this role."""
        [found] = [item for item in self.containers().values() if engine.label(item, ROLE_LABEL) == role]
        return found

    def calls(self, *first: str) -> list[list[str]]:
        """The calls that begin with these words, in order."""
        return [call for call in self._state()["calls"] if call[: len(first)] == list(first)]

    def forget_calls(self) -> None:
        state = self._state()
        self.path.write_text(json.dumps(state | {"calls": []}))

    def add_container(
        self, name: str, labels: dict[str, str], *, state: str = "running", port: str = "", **document
    ) -> None:
        """A container that no command of the test started; `document` adds
        to what `inspect` reports."""
        ports = {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": port}]} if port else {}
        found = {
            "Id": f"id-{name}",
            "Name": f"/{name}",
            "Config": {"Labels": labels, "Env": [], "Cmd": []},
            "HostConfig": {"NetworkMode": "none"},
            "State": {"Status": state},
            "NetworkSettings": {"Ports": ports},
            "Volumes": [],
            "Arguments": ["run"],
        } | document
        self._change("container", name, found)

    def add_volume(self, name: str, labels: dict[str, str] | None = None) -> None:
        self._change("volume", name, {"Name": name, "Labels": labels, "Options": None})

    def add_network(self, name: str, labels: dict[str, str]) -> None:
        self._change("network", name, {"Name": name, "Labels": labels, "Options": {}})

    def add_role(self, role: str, *, state: str = "running", **labels: str) -> None:
        """A container of this project with a role, as `up` starts one."""
        self.add_container(f"tokencrate-{role}", {PROJECT_LABEL: "tokencrate", ROLE_LABEL: role, **labels}, state=state)

    def add_ui(self, name: str, port: str) -> None:
        """A browser UI with its forwarder on a host port. A test's server
        that answers there stands in for the next start's forwarder too,
        which may take the port from this one."""
        labels = {PROJECT_LABEL: "tokencrate", SESSION_LABEL: f"ui-{name}", UI_LABEL: name}
        self.add_container(f"tokencrate-ui-{name}", {**labels, ROLE_LABEL: "ui"})
        self.add_container(f"tokencrate-ui-forward-{name}", {**labels, ROLE_LABEL: "ui-forward"}, port=port)

    def end(self, name: str) -> None:
        """The container's process ends."""
        state = self._state()
        state["container"][name]["State"]["Status"] = "exited"
        self.path.write_text(json.dumps(state))


def values(call: list[str], flag: str) -> list[str]:
    """The values of one option of a call."""
    return [value for option, value in zip(call, call[1:], strict=False) if option == flag]


def environment(call: list[str]) -> dict[str, str]:
    return dict(value.split("=", 1) for value in values(call, "--env"))


def binds(call: list[str]) -> dict[str, tuple[str, bool]]:
    """The host paths of a `run`, by target: the source, and whether the
    container may write it."""
    found = {}
    for value in values(call, "--mount"):
        fields = dict(field.partition("=")[::2] for field in next(csv.reader([value])))
        found[fields["target"]] = (fields["source"], "readonly" not in fields)
    return found
