"""Terminal coding-agent sessions and the containment check.

Both start the container `session.plan` prepares; what differs is the
lifetime. `agent` runs one agent process in the foreground and the
container goes when it exits, while `smoke --agent` runs the check script
instead of the agent and reports what the container can reach. Browser
UIs, whose container outlives any one agent session, are in `uis`.
"""

from __future__ import annotations

import os
import secrets
import shutil
import sys
import tempfile
from pathlib import Path

from . import allowlists, egresslog, features, profiles, publish, stale
from .engine import SERVICE_LABEL, Engine, addresses
from .env import Settings
from .session import RELAY_PORTS, SkillRequest, plan, resolve_project_directory


def terminal_is_ours() -> bool:
    """Whether Compose may attach the terminal: both standard streams are
    one and this process runs in its foreground process group. A command
    under `timeout`, in cron, or in a pipeline is not, and an attach
    would stop it with SIGTTIN, silently."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except OSError:
        return False


def run_agent(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    agent: str,
    *,
    profile: str,
    project_dir: str,
    egress: str,
    arguments: list[str],
    feature_names: str | None = None,
    cloud: bool = False,
    memory: str = "",
    skill_request: SkillRequest | None = None,
    ports: tuple[publish.Port, ...] = (),
) -> int:
    """One foreground session; its status is the agent's. Nothing here
    holds the stack lock: the pre-flight's checks and the sweep
    (`stale.sweep`) refuse or step back on their own when the stack moves,
    the build is content-addressed, and the session is the user's. With
    `ports`, the session's forwarder starts once the session has its
    address and goes when the session ends, however it ends
    (`publish.forwarder`). Once a session with a forward proxy has
    started, its end prints the hosts it reached and was refused on
    stderr (`egress_summary`), however it ends."""
    stale.sweep(engine)
    publish.check(engine, ports)
    project = resolve_project_directory(settings, project_dir)
    launch = plan(
        settings,
        engine,
        configuration,
        agent,
        profile,
        project,
        feature_names=feature_names,
        egress=egress,
        cloud=cloud,
        memory=memory,
        skill_request=skill_request,
    )
    launch.build(engine)
    # Compose `run` replaces the image command, so name the agent binary
    # explicitly and append the user's arguments to it.
    name = f"tokencrate-agent-{secrets.token_hex(6)}"
    log = launch.log(name)
    start = log_size(log) if log else 0
    started = False
    try:
        with launch.session(engine, name) as proxy, publish.forwarder(engine, launch, name, ports) as options:
            started = True
            return launch.run(
                engine, name, *options, proxy=proxy, command=(agent, *arguments), tty=terminal_is_ours()
            ).returncode
    finally:
        # After the session's end: the proxy has stopped, so its log is whole.
        if log and started:
            egress_summary(settings, log, start)


def log_size(path: Path) -> int:
    """Where a session's lines start in its proxy log: a log of the same
    name is appended to."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def egress_summary(settings: Settings, log: Path, start: int) -> None:
    """Print on stderr what the session's proxy logged from byte `start`
    on (`egresslog.session_lines`), so a scripted session's stdout stays
    the agent's; a log now shorter than `start` was replaced, and is read
    from its start. It never raises, a second Ctrl-C included: the
    session's status is the agent's."""
    try:
        if log_size(log) < start:
            start = 0
        summary = egresslog.read_log(log, Path(os.path.realpath(settings.agents_dir)), start=start)
        for line in egresslog.session_lines(summary, log):
            print(line, file=sys.stderr, flush=True)
    except (Exception, KeyboardInterrupt):
        # A closed stderr, a reader defect, or Ctrl-C while it prints: the
        # session has ended either way.
        pass


def peer_targets(engine: Engine, own: str) -> str:
    """The other sessions' agent and proxy containers for the containment
    check: each name and address, an agent's at port 1 (a refused
    connection proves the packet arrived), a proxy's at its forward and
    relay ports with the prefix `proxy:`. `own` is the check's proxy."""
    proxy_ports = tuple(str(port) for port in (allowlists.FORWARD_PORT, *RELAY_PORTS.values()))
    targets = []
    for item in sorted(engine.containers(all_states=False), key=lambda item: item["Name"]):
        service = item["Config"]["Labels"].get(SERVICE_LABEL)
        name = item["Name"].lstrip("/")
        if name == own or service not in ("agent-pi", "session-proxy"):
            continue
        proxy = service == "session-proxy"
        ports = proxy_ports if proxy else ("1",)
        mark = "proxy:" if proxy else ""
        targets += [f"{mark}{name}:{ports[0]}"] + [
            f"{mark}{address}:{port}" for address in addresses(item).values() for port in ports
        ]
    return " ".join(targets)


def model_findings(engine: Engine) -> str:
    """What the running model services find when llama-server downloads a
    request's image URL itself, which no switch turns off: every network
    they sit on is internal, and no public name resolves (getent's status
    2, not found). Checked from outside, since a request cannot tell a
    refused download from a missing image. A probe that could not run
    fails. `<ok|fail>|<text>` entries joined by `;` for the check
    (TOKENCRATE_HOST_FINDINGS)."""

    def internal(network: str) -> bool:
        # A network of another Compose project is no network of this one.
        document = engine.network_document(network.removeprefix(f"{engine.settings.project_name}_"), missing_ok=True)
        return bool((document or {}).get("Internal", (document or {}).get("internal")))

    findings = []
    for service in ("llama", "judge"):
        ids = engine.container_ids(service)
        if len(ids) != 1:
            continue
        networks = sorted(engine.container_networks(ids[0]))
        routed = [network for network in networks if not internal(network)]
        if not networks:
            findings.append(f"fail|{service}: its networks could not be read")
        elif routed:
            findings.append(f"fail|{service} sits on {', '.join(routed)}, which has a route out")
        else:
            findings.append(f"ok|{service} sits on internal networks alone ({', '.join(networks)})")
        found = engine.command("exec", ids[0], "getent", "hosts", "example.com", capture=True, check=False)
        if found.returncode == 2:
            findings.append(f"ok|{service} resolves no public name (example.com)")
        elif found.returncode == 0:
            findings.append(f"fail|{service} resolves a public name (example.com), so it can download image URLs")
        else:
            findings.append(f"fail|{service}: the resolver check did not run (getent exited {found.returncode})")
    return ";".join(findings)


def agent_check(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    agent: str,
    profile: str,
    *,
    ui_targets: str,
    feature_names: str | None = None,
    egress: str = "",
    skill_request: SkillRequest | None = None,
    ui_name: str = "",
    ports: tuple[publish.Port, ...] = (),
) -> int:
    """Prove from inside an agent container that the model is reachable and
    that there is no route out, no browser-UI peer, no other session, and on
    Docker no gateway address on its session network. The scratch project
    and agent home live in a temporary directory, removed after the
    container is stopped. The
    engine name, the start's access, the session proxy's address, the
    gateway of the network the agent sits on, the UI peers
    (`uis.peer_targets`), and the other sessions (`peer_targets`) go in
    from here, because the container cannot tell a gateway from a peer;
    so do the model services' own findings (`model_findings`).
    The check holds the stack lock while it runs: it is short, and a
    `down` meanwhile would turn into a finding.

    The container starts as `agent` would place it: on its session
    network, beside its session proxy, which relays the model services and,
    with `egress` (an allowlist or `report`), is the only route out. What
    still must not be reachable is a browser UI or another session.
    No provider key is passed, so the check never carries a
    credential.

    `ui_name` builds that UI into the checked image, so its `check` lines
    run too; the container is still a terminal agent's, not the UI's.
    A session proxy's log of the scratch project goes with it.

    With `ports` the container is published as `agent --publish` publishes
    a session: it listens on each session port, the host connects to each
    host port and reports what it reached and the loopback binding
    (`publish.host_findings`). With or without, the container must reach
    no running forwarder's `port-publish` address (`publish.peer_targets`):
    that network has a route out."""
    stale.sweep(engine)
    publish.check(engine, ports)
    # A real path: the retained mounts below it refuse a linked ancestor.
    scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="tokencrate-agent-check-")))
    launch = None
    try:
        (scratch / "project").mkdir()
        launch = plan(
            settings,
            engine,
            configuration,
            agent,
            profile,
            scratch / "project",
            feature_names=feature_names,
            egress=egress,
            home=scratch / "home",
            skill_request=skill_request,
            checked_ui=features.load_ui(settings.root, ui_name) if ui_name else None,
        )
        launch.build(engine)
        with engine.lock("smoke --agent"):
            name = f"tokencrate-agent-check-{secrets.token_hex(6)}"
            with (
                launch.session(engine, name) as proxy,
                publish.forwarder(engine, launch, name, ports) as options,
                publish.host_probe(ports) as reached,
            ):
                result = launch.run(
                    engine,
                    name,
                    *options,
                    "-e",
                    f"TOKENCRATE_ENGINE={engine.name}",
                    "-e",
                    f"TOKENCRATE_CHECK_ACCESS={launch.access}",
                    "-e",
                    f"TOKENCRATE_SESSION_PROXY={proxy.address if proxy else ''}",
                    "-e",
                    f"TOKENCRATE_AGENTS_GATEWAY={proxy.gateway if proxy else ''}",
                    "-e",
                    f"TOKENCRATE_UI_TARGETS={ui_targets}",
                    "-e",
                    f"TOKENCRATE_PEER_TARGETS={peer_targets(engine, proxy.container if proxy else '')}",
                    "-e",
                    f"TOKENCRATE_PUBLISH_PEERS={publish.peer_targets(engine)}",
                    "-e",
                    f"TOKENCRATE_HOST_FINDINGS={model_findings(engine)}",
                    proxy=proxy,
                    command=("/usr/local/bin/tokencrate-agent-check",),
                    no_deps=True,
                )
                failures = publish.host_findings(engine, name, ports, reached) if ports else 0
        return result.returncode or (1 if failures else 0)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if launch is not None:
            shutil.rmtree(launch.logs, ignore_errors=True)
