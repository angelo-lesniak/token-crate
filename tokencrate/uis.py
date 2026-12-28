"""Browser UIs: the launch and container ownership.

A UI container is not an agent. It runs a daemon that creates and destroys
agent sessions as the browser asks for them, so unlike a terminal session
it is detached, outlives any one conversation, is reachable on a published
loopback port through a forwarder, and has to be findable afterwards for
`ui stop` and `ui logs`. Everything of a UI carries its name as a label
(`containers.UI_LABEL`), which these commands go by.
"""

from __future__ import annotations

import os
import urllib.parse
from pathlib import Path

from . import TokenCrateError, features, legacy, profiles, publish, runtime, services, stale
from .containers import ROLE_LABEL, UI_LABEL
from .engine import Engine, label, name_of, state_of
from .env import SERVICE_HOST, Settings
from .localhttp import http_get
from .session import SkillRequest, abandon, end_session, plan, resolve_project_directory

# How long `ui` waits for the UI to answer on the published port.
UI_START_TIMEOUT = 90


def containers(engine: Engine, role: str) -> dict[str, dict]:
    """The UI containers, or their forwarders, by the UI's name."""
    found = engine.containers(only=f"{ROLE_LABEL}={role}")
    return {label(item, UI_LABEL): item for item in sorted(found, key=name_of)}


def environment(container: dict) -> dict[str, str]:
    return dict(value.split("=", 1) for value in container["Config"].get("Env") or [] if "=" in value)


def access(container: dict) -> str:
    """What a UI container was started with beyond the model: `cloud`, and
    `filtered` or `report`; or nothing."""
    variables = environment(container)
    route = ""
    if "TOKENCRATE_EGRESS_PROXY" in variables:
        route = "report" if "TOKENCRATE_EGRESS_REPORT" in variables else "filtered"
    return " ".join(part for part in ("cloud" if "TOKENCRATE_CLOUD" in variables else "", route) if part)


def stop(engine: Engine, name: str = "") -> int:
    with engine.lock("ui stop"):
        # A UI whose own container is gone may still have a forwarder, or a volume.
        owned = [*engine.containers(), *engine.volumes()]
        names = sorted({found for item in owned if (found := label(item, UI_LABEL))})
        if not names or name and name not in names:
            legacy.require_no_session(engine)
        if name and name not in names:
            raise TokenCrateError(f"no UI container found: {name}")
        for stopped in [name] if name else names:
            end_session(engine, f"ui-{stopped}")
            print(f"Stopped UI {stopped}")
    if not names:
        print("no browser UIs are running")
    return 0


def logs(engine: Engine, name: str = "") -> int:
    owned = containers(engine, "ui")
    if not name and len(owned) > 1:
        raise TokenCrateError("several UIs are present; name one: bash bin/tokencrate ui logs <name>")
    found = owned.get(name) if name else next(iter(owned.values()), None)
    if found is None:
        legacy.require_no_session(engine)
        raise TokenCrateError(f"no UI container found{': ' + name if name else ''}")
    return engine.command("logs", "--follow", found["Id"], check=False).returncode


def print_status(engine: Engine) -> None:
    """One line per UI, from its UI container: a UI whose forwarder
    never started still holds its project, and with `--cloud` the keys. The
    forwarder of a UI that ended still listens, and nothing answers."""
    forwarders = containers(engine, "ui-forward")
    for name, item in containers(engine, "ui").items():
        listening = "no port container"
        if forwarder := forwarders.get(name):
            ports = (forwarder.get("NetworkSettings") or {}).get("Ports") or {}
            bound = ports.get(f"{services.SERVICE_PORT}/tcp") or []
            urls = ", ".join(f"http://{e['HostIp']}:{e['HostPort']}/" for e in bound)
            listening = f"port container {state_of(forwarder)} {urls}"
        if (state := state_of(item)) != "running":
            listening = f"{state}, see: bash bin/tokencrate ui logs {name};"
        project = environment(item).get("TOKENCRATE_PROJECT_DIR", "unknown")
        extra = access(item)
        print(f"UI {name}: {listening} project={project}{' ' + extra if extra else ''}")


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


def wait_for_ui(engine: Engine, names: tuple[str, ...], ui_id: str, port: str, timeout: int) -> None:
    """Return once the UI answers through its forwarder, while the
    containers `names` run."""
    url = f"http://{SERVICE_HOST}:{port}/"
    hint = f"Check: bash bin/tokencrate ui logs {ui_id}"
    for _ in runtime.poll(engine, names, timeout, hint=hint):
        if http_get(url) is not None:
            return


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
    `egress`, `cloud`, and `ports` mean what they mean for a terminal
    session (`agents.run_agent`), for the UI container alone: its forwarder
    gets neither the route out nor the keys. The stack lock covers the
    replacement (the removal and the starts), not the image build or the
    readiness wait. A start that fails leaves nothing, except a UI
    container that ran: it stays for logs, retry, or stop."""
    entry = ui_entry(settings, ui_id)
    port = host_port(entry, port)
    resolved = resolve_project_directory(settings, project_dir)
    if int(port) in {item.host for item in ports}:
        raise TokenCrateError(f"--publish names host port {port}, which the UI itself publishes")
    if entry.ui.port in {item.session for item in ports}:
        # Published plainly, the daemon would skip the forwarder's checks.
        raise TokenCrateError(
            f"--publish names the UI daemon's port {entry.ui.port}, which ui publishes itself; name another"
        )
    ui_name, forward_name = f"tokencrate-ui-{ui_id}", f"tokencrate-ui-forward-{ui_id}"
    publish_name, proxy_name = f"tokencrate-publish-ui-{ui_id}", f"tokencrate-proxy-ui-{ui_id}"

    def require_ports() -> None:
        engine.require_port(forward_name, port)
        publish.check(engine, ports, publish_name)

    legacy.refuse(engine)
    stale.sweep(engine)
    require_ports()
    launch = plan(
        settings,
        engine,
        configuration,
        ui_name,
        profile,
        resolved,
        feature_names=feature_names,
        ui=entry,
        egress=egress,
        cloud=cloud,
        skill_request=skill_request,
        ports=ports,
    )
    # A build failure leaves the running UI untouched.
    launch.build(engine)
    if ports:
        print(f"Published ports of {ui_id}: {publish.shown(ports)}", flush=True)
    with engine.lock("ui"):
        require_ports()
        # The names are not project-scoped, and one held by another
        # checkout's UI would fail the start halfway.
        for name in (ui_name, forward_name, publish_name, proxy_name):
            if engine.foreign_container(name):
                raise TokenCrateError(
                    f"the container {name} belongs to another checkout's UI; "
                    f"free it there with: bash bin/tokencrate ui stop {ui_id}"
                )
        end_session(engine, launch.session.id)
        if engine.interrupted:
            raise KeyboardInterrupt
        try:
            launch.start_helpers(engine)
            engine.start(services.ui(engine.host, settings, launch.session))
            engine.start(services.ui_forwarder(engine.host, settings, launch.session, int(port)))
        except BaseException:
            abandon(engine, launch.session.id)
            raise
    wait_for_ui(engine, (ui_name, forward_name), ui_id, port, UI_START_TIMEOUT)
    print(f"{ui_id} is ready at {address(entry, port, resolved)} for {resolved}")
    print(
        f"Follow its output with: bash bin/tokencrate ui logs {ui_id}; "
        f"stop it with: bash bin/tokencrate ui stop {ui_id}"
    )
    return 0
