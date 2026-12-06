"""What a killed wrapper leaves behind, and `sweep`, which removes it.

A start removes its port forwarder (`publish.forwarder`), session proxy,
and session network (`session.Launch.session`) when it ends, however it
ends, unless SIGKILL or a second signal cuts the unwind short. A
forwarder and a filtered session's proxy have a route out, and a
forwarder holds host ports, so `up` and every agent, `smoke --agent`,
and `ui` start run `sweep` before their own checks.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import TokenCrateError, publish, warn
from .engine import PROJECT_LABEL, WRAPPER_LABEL, Engine, process_alive
from .session import end_session, session_names

# Session networks are named after their start's container (`session_names`).
SESSION_PREFIX = "session-"


@dataclass(frozen=True)
class SessionNetwork:
    """One session network as `network inspect` showed it: its ID, and
    the mark of the wrapper that created it (`WRAPPER_LABEL`)."""

    id: str
    mark: str


def session_networks(engine: Engine) -> dict[str, SessionNetwork]:
    """This project's session networks, by the name `session_names` gives
    them. The ID comes from the same inspect as the mark (Docker `Id`,
    Podman `id`), so it names the network the mark was read from."""
    prefix = f"{engine.settings.project_name}_{SESSION_PREFIX}"
    listed = engine.command(
        "network",
        "ls",
        "--filter",
        f"label={PROJECT_LABEL}={engine.settings.project_name}",
        "--format",
        "{{.Name}}",
        capture=True,
    ).stdout.split()
    found = {}
    for name in listed:
        if not name.startswith(prefix):
            continue
        network = name.removeprefix(f"{engine.settings.project_name}_")
        document = engine.network_document(network, missing_ok=True)
        network_id = str((document or {}).get("Id") or (document or {}).get("id") or "")
        if network_id:
            labels = document.get("Labels") or document.get("labels") or {}
            found[network] = SessionNetwork(network_id, str(labels.get(WRAPPER_LABEL, "")))
    return found


def sweep(engine: Engine) -> None:
    """Remove what no live start owns, in this project alone (its label):
    a port forwarder whose target is not running, since the target's
    address passes to the next container on that network; and the session
    of a start whose agent or UI container is gone, its proxy, network,
    and configuration below build/sessions, as the start's own end does
    (`session.end_session`). A session whose wrapper still runs
    (`WRAPPER_LABEL` on its network) is being started or used, and keeps
    its proxy and network; the mark protects only a wrapper in this PID
    namespace, and a start from another one (a toolbox, another host on
    the same engine) may lose its proxy before its container exists.
    The wrapper marks are read first and the containers listed once after
    them, so a start whose wrapper was already gone has its container in
    that listing, or never gets one; every decision comes from those two
    reads, and every removal names the container or network ID they
    showed. The sweep takes no lock, so a `ui` start may replace a UI
    under the same names meanwhile; what that start creates has new IDs
    and stays, and a session directory goes only with the network this
    sweep removed. A session that cannot be removed is named and left to
    `down`. A forwarder that cannot be removed is the start's error on
    purpose: it holds host ports the start may be about to bind."""
    orphaned = {name: found for name, found in session_networks(engine).items() if not process_alive(found.mark)}
    listed = {(item.get("Name") or "").lstrip("/"): item for item in engine.containers()}

    def state(name: str) -> str:
        return ((listed.get(name) or {}).get("State") or {}).get("Status", "removed")

    for name, item in list(listed.items()):
        if publish.is_forwarder(item) and state(publish.target_name(name)) != "running":
            engine.remove_containers([item])
            del listed[name]
    for network, found in orphaned.items():
        owner = "tokencrate-" + network.removeprefix(SESSION_PREFIX)
        if owner in listed:
            continue
        names = session_names(engine.settings.build_dir, owner)
        proxy = listed.get(names.container)
        try:
            end_session(engine, network, [proxy] if proxy else [], names.directory, network_id=found.id)
        except TokenCrateError as error:
            warn(f"the session of {owner} was left: {error}")
