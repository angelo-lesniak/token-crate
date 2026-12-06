"""Browser UIs: the launch and container ownership.

A UI container is not an agent. It runs a daemon that creates and destroys
agent sessions as the browser asks for them, so unlike a terminal session
it is detached, outlives any one conversation, is reachable on a published
loopback port through a forwarder, and has to be findable afterwards for
`ui stop` and `ui logs`. Both containers start with `compose run`, as a
terminal session does, under fixed names; the labels the Compose files
put on them, rather than launch-time shell variables, identify lifecycle
targets.
"""

from __future__ import annotations

import dataclasses
import os
import urllib.parse
from pathlib import Path

from . import TokenCrateError, features, profiles, publish, runtime, stale
from .engine import SERVICE_LABEL, Engine, addresses
from .env import SERVICE_HOST, Settings
from .localhttp import http_get
from .session import SkillRequest, end_session, plan, resolve_project_directory, session_names

# The UI a container belongs to (its session proxy's too), and on the UI
# container of a UI started with --egress all, the mark the egress overlay
# sets.
UI_LABEL = "io.tokencrate.ui"
EGRESS_LABEL = "io.tokencrate.ui-egress"
# How long `ui` waits for the UI to answer on the published port.
UI_START_TIMEOUT = 90


def container_names(name: str) -> tuple[str, str]:
    """The UI container and its forwarder; the first is the forwarder's
    target, so the name has to resolve on the `ui` network."""
    return f"tokencrate-ui-{name}", f"tokencrate-ui-forward-{name}"


def containers(engine: Engine, *, all_states: bool = True) -> list[dict]:
    return [item for item in engine.containers(all_states=all_states) if ui_of(item)]


def ui_of(container: dict) -> str:
    return (container.get("Config", {}).get("Labels") or {}).get(UI_LABEL, "")


def is_forwarder(container: dict) -> bool:
    return container["Config"]["Labels"].get(SERVICE_LABEL) == "ui-forward"


def is_proxy(container: dict) -> bool:
    return container["Config"]["Labels"].get(SERVICE_LABEL) == "session-proxy"


def environment(container: dict) -> dict[str, str]:
    return dict(value.split("=", 1) for value in container["Config"].get("Env") or [] if "=" in value)


def access(container: dict) -> str:
    """What a UI container was started with beyond the model: `cloud`, and
    `egress` (--egress all), `filtered`, or `report`; or nothing."""
    variables = environment(container)
    if "TOKENCRATE_EGRESS_PROXY" in variables:
        route = "report" if "TOKENCRATE_EGRESS_REPORT" in variables else "filtered"
    else:
        route = "egress" if container["Config"]["Labels"].get(EGRESS_LABEL) else ""
    return " ".join(part for part in ("cloud" if "TOKENCRATE_CLOUD" in variables else "", route) if part)


def remove(engine: Engine, name: str, owned: list[dict]) -> None:
    """A UI's containers, its session proxy among them, then the session
    network and configuration a filtered UI keeps while it runs."""
    names = session_names(engine.settings.build_dir, container_names(name)[0])
    end_session(engine, names.network, owned, names.directory)


def stop(engine: Engine, name: str = "") -> int:
    with engine.lock("ui stop"):
        owned = [item for item in containers(engine) if not name or ui_of(item) == name]
        if name and not owned:
            raise TokenCrateError(f"no UI container found: {name}")
        for stopped in sorted({ui_of(item) for item in owned}):
            remove(engine, stopped, [item for item in owned if ui_of(item) == stopped])
    if not owned:
        print("no browser UIs are running")
    else:
        for stopped in sorted({ui_of(item) for item in owned}):
            print(f"Stopped UI {stopped}")
    return 0


def logs(engine: Engine, name: str = "") -> int:
    owned = containers(engine)
    if not name:
        names = sorted({ui_of(item) for item in owned})
        if len(names) > 1:
            raise TokenCrateError("several UIs are present; name one: bash bin/tokencrate ui logs <name>")
        name = names[0] if names else ""
    matches = [
        item
        for item in owned
        if name
        and ui_of(item) == name
        and not is_forwarder(item)
        and not is_proxy(item)
        and not publish.is_forwarder(item)
    ]
    if not matches:
        raise TokenCrateError(f"no UI container found{': ' + name if name else ''}")
    return engine.command("logs", "--follow", matches[0]["Id"], check=False).returncode


def print_status(engine: Engine) -> None:
    """One line per UI, from its UI container: a UI whose forwarder
    never started still holds its project, and with `--cloud` the keys."""
    owned = [item for item in containers(engine) if not publish.is_forwarder(item)]
    forwarders = {ui_of(item): item for item in owned if is_forwarder(item)}
    for item in sorted(owned, key=ui_of):
        if is_forwarder(item) or is_proxy(item):
            continue
        forwarder = forwarders.get(ui_of(item))
        if forwarder is None:
            listening = "forwarder missing"
        else:
            state = (forwarder.get("State") or {}).get("Status", "unknown")
            ports = (forwarder.get("NetworkSettings") or {}).get("Ports") or {}
            urls = ", ".join(f"http://{e['HostIp']}:{e['HostPort']}/" for e in ports.get("8080/tcp") or [])
            listening = f"forwarder {state} {urls}"
        project = environment(item).get("TOKENCRATE_PROJECT_DIR", "unknown")
        extra = access(item)
        print(f"UI {ui_of(item)}: {listening} project={project}{' ' + extra if extra else ''}")


def peer_targets(engine: Engine) -> str:
    """Names and effective IP:port targets for terminal containment probes.
    The name of a UI started with --egress all, and its address on
    the default network, carry the prefix `egress:`: an egress session
    may resolve that name, but every TCP target must stay unreachable:
    the daemon binds only its `ui` address, and the forwarder is isolated."""
    targets = []
    default_network = f"{engine.settings.project_name}_default"
    for item in sorted(containers(engine, all_states=False), key=ui_of):
        if publish.is_forwarder(item) or is_proxy(item):
            # A port forwarder is probed with the others
            # (`publish.peer_targets`), a proxy with the sessions'
            # (`agents.peer_targets`).
            continue
        port = "8080" if is_forwarder(item) else environment(item).get("TOKENCRATE_UI_PORT", "")
        if not port:
            continue
        opted_in = EGRESS_LABEL in item["Config"]["Labels"]
        name = item["Name"].lstrip("/")
        targets.append(f"{'egress:' if opted_in else ''}{name}:{port}")
        for network, address in addresses(item).items():
            mark = "egress:" if opted_in and network == default_network else ""
            targets.append(f"{mark}{address}:{port}")
    return " ".join(targets)


# --- Launching a browser UI -------------------------------------------------


def ui_entry(settings: Settings, ui_id: str) -> features.Feature:
    """The named UI from config/uis or local/uis."""
    return features.load_ui(settings.root, ui_id)


def print_catalog(settings: Settings) -> None:
    """One line per UI with its default host port and description."""
    for name, entry in features.catalog(settings.root, "ui").items():
        port = entry.ui.host_port if entry.ui.host_port is not None else "--port"
        print(f"{name} [{port}] - {entry.description}")
    print("Start one with: bash bin/tokencrate ui <name>; private UIs go below local/uis.")


def host_port(entry: features.Feature, requested: str) -> str:
    """The loopback port the forwarder publishes: `--port` for this launch
    (validated by the flag), else the `host_port` the manifest declares."""
    if requested:
        return requested
    if entry.ui.host_port is None:
        raise TokenCrateError(f"UI {entry.name} declares no host_port; pass --port")
    return str(entry.ui.host_port)


def address(entry: features.Feature, port: str, project: Path) -> str:
    """The address `ui` prints: the manifest's path with the project in it.
    The project is mounted at its host path, so the UI knows it by that
    name; its bytes are quoted, as a path need not be UTF-8."""
    quoted = urllib.parse.quote(os.fsencode(project), safe="")
    return f"http://{SERVICE_HOST}:{port}{entry.ui.path.replace(features.PROJECT_PLACEHOLDER, quoted)}"


def wait_for_ui(engine: Engine, ui_id: str, port: str, timeout: int) -> None:
    """Readiness needs both owned containers alive and a forwarded response."""
    url = f"http://{SERVICE_HOST}:{port}"
    hint = f"Check: bash bin/tokencrate ui logs {ui_id}"
    stopped: list[str] = []

    def state() -> str:
        for name in container_names(ui_id):
            state = engine.container_state(name)
            if state in runtime.STOPPED_STATES:
                stopped.append(name)
                return state
        return "running"

    try:
        for _ in runtime.poll(
            state,
            timeout,
            stopped=f"the container <name> is {{state}} before it answered. {hint}",
            timed_out=f"{ui_id} did not answer at {url}/ within {timeout}s. {hint}",
        ):
            if http_get(f"{url}/") is not None:
                return
    except TokenCrateError as error:
        # The message names the container that stopped, so the logs hint
        # points at the right one.
        raise TokenCrateError(str(error).replace("<name>", stopped[0] if stopped else ui_id)) from None


def start(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    ui_id: str,
    profile: str,
    project_dir: str,
    feature_names: str | None = None,
    port: str = "",
    egress: str = "",
    cloud: bool = False,
    skill_request: SkillRequest | None = None,
    ports: tuple[publish.Port, ...] = (),
) -> int:
    """Start or replace only the named UI; keep the model and sibling UIs.
    `egress` and `cloud` mean what they mean for a terminal session
    (`agents.run_agent`), for the UI container alone: the forwarders get
    neither the route out nor the keys. A filtered or report UI keeps its
    session proxy and network while it runs; its ui-forward container and
    the model reach it on `ui` as before. With `ports`, a port forwarder
    publishes those ports of the UI container from the network
    `Launch.network` names (that session network for a filtered or report
    UI) and goes with the UI. The stack lock covers the replacement (the
    removal and the starts), not the image build or the readiness wait."""
    entry = ui_entry(settings, ui_id)
    port = host_port(entry, port)
    resolved = resolve_project_directory(settings, project_dir)
    ui_name, forward_name = container_names(ui_id)
    publish_name = publish.forwarder_name(ui_name)
    if str(port) in {str(item.host) for item in ports}:
        raise TokenCrateError(f"--publish names host port {port}, which the UI itself publishes")
    if entry.ui.port in {item.session for item in ports}:
        # Published plainly, the daemon would skip the forwarder's checks.
        raise TokenCrateError(
            f"--publish names the UI daemon's port {entry.ui.port}, which only its forwarder publishes"
        )
    stale.sweep(engine)
    engine.require_port(forward_name, port)
    publish.check(engine, ports, publish_name)
    launch = plan(
        settings,
        engine,
        configuration,
        "pi",
        profile,
        resolved,
        feature_names=feature_names,
        ui=entry,
        egress=egress,
        cloud=cloud,
        skill_request=skill_request,
    )
    # The launcher's variables: the UI's name (the label of both
    # containers and the forwarder's target), command, container port,
    # and state directory, and the forwarder's host port.
    launch = dataclasses.replace(
        launch,
        variables={
            **launch.variables,
            "TOKENCRATE_UI": ui_id,
            "TOKENCRATE_UI_COMMAND": entry.ui.command,
            "TOKENCRATE_UI_PORT": str(entry.ui.port),
            "TOKENCRATE_UI_STATE": entry.ui.state,
            "TOKENCRATE_UI_HOST_PORT": port,
        },
    )
    # A build failure leaves the running pair untouched.
    launch.build(engine)
    with engine.lock("ui"):
        engine.require_port(forward_name, port)
        publish.check(engine, ports, publish_name)
        # A replace: the UI's own pair goes, nothing else. --no-deps keeps
        # Compose from touching llama or another UI. A failed target stays
        # for logs/retry/stop.
        # The names are not project-scoped: one held by another checkout's
        # UI would fail the `run`, whose unwind would then stop that UI.
        for name in (ui_name, forward_name, publish_name, session_names(settings.build_dir, ui_name).container):
            if engine.foreign_container(name):
                raise TokenCrateError(
                    f"the container {name} belongs to another checkout's UI; "
                    f"free it there with: bash bin/tokencrate ui stop {ui_id}"
                )
        remove(engine, ui_id, [item for item in containers(engine) if ui_of(item) == ui_id])
        # A UI that fails once its session is up stays for logs, retry, or
        # stop, as a failed UI does, its session included.
        with launch.session(engine, ui_name, keep=True) as proxy:
            published = publish.session_options(ports) if ports else ()
            launch.run(engine, ui_name, *published, proxy=proxy, detach=True, no_deps=True)
        # The forwarder is not an agent container: no keys, no overlay.
        engine.compose(
            "run",
            "--detach",
            "--no-deps",
            "-T",
            "--service-ports",
            "--name",
            forward_name,
            "ui-forward",
            compose_profiles=("ui",),
            **launch.variables,
        )
        if ports:
            network = launch.network(ui_name)
            target = engine.network_address(ui_name, network)
            if not target:
                raise TokenCrateError(
                    f"the container {ui_name} has no address on the {network} network; "
                    f"check: bash bin/tokencrate ui logs {ui_id}"
                )
            publish.start(engine, ui_name, network, target, ports, launch.variables)
            print(f"Published ports of {ui_id}: {publish.shown(ports)}", flush=True)
    wait_for_ui(engine, ui_id, port, UI_START_TIMEOUT)
    print(f"{ui_id} is ready at {address(entry, port, resolved)} for {resolved}")
    print(
        f"Follow its output with: bash bin/tokencrate ui logs {ui_id}; "
        f"stop it with: bash bin/tokencrate ui stop {ui_id}"
    )
    return 0
