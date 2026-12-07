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

from . import TokenCrateError, allowlists, features, profiles, publish, stale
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
    no_peers: bool = False,
    memory: str = "",
    skill_request: SkillRequest | None = None,
    ports: tuple[publish.Port, ...] = (),
) -> int:
    """One foreground session; its status is the agent's. The CLI has
    refused `cloud` and `memory` for oh-my-pi before this. Nothing here
    holds the stack lock: the pre-flight's checks and the sweep
    (`stale.sweep`) refuse or step back on their own when the stack moves,
    the build is content-addressed, and the session is the user's. With
    `ports`, the session's forwarder starts once the session has its
    address and goes when the session ends, however it ends
    (`publish.forwarder`)."""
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
        no_peers=no_peers,
        memory=memory,
        skill_request=skill_request,
    )
    launch.build(engine)
    # Compose `run` replaces the image command, so name the agent binary
    # explicitly and append the user's arguments to it.
    name = f"tokencrate-agent-{secrets.token_hex(6)}"
    with launch.session(engine, name) as proxy, publish.forwarder(engine, launch, name, ports) as options:
        return launch.run(
            engine, name, *options, proxy=proxy, command=(agent, *arguments), tty=terminal_is_ours()
        ).returncode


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
        if name == own or service not in ("agent-pi", "agent-omp", "session-proxy"):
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
    no_peers: bool = False,
    skill_request: SkillRequest | None = None,
    ui_name: str = "",
    ports: tuple[publish.Port, ...] = (),
) -> int:
    """Prove from inside an agent container that the model is reachable and
    that there is no route out, no browser-UI peer, and on Docker no gateway
    address on the agents network. The scratch project and agent home live
    in a temporary directory, removed after the container is stopped. The
    engine name, the start's access, the session proxy's address, the
    gateway of the network the agent sits on, the UI peers
    (`uis.peer_targets`), and the other sessions (`peer_targets`) go in
    from here, because the container cannot tell a gateway from a peer;
    so do the model services' own findings (`model_findings`).
    The check holds the stack lock while it runs: it is short, and a
    `down` meanwhile would turn into a finding.

    With `egress` the same container starts as `agent --egress` would
    place it: with `all` on the default network, where a route out is the
    expected finding and the gateway probe does not apply; with an
    allowlist or `report` on its session network, where the forward
    proxy is the only route out. `no_peers` places it as `agent
    --no-peers` does. What still must not be reachable is a browser UI,
    including one started with --egress all or --cloud all. No provider key is
    passed either way, so the check never carries a credential.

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
            no_peers=no_peers,
            home=scratch / "home",
            skill_request=skill_request,
            checked_ui=features.load_ui(settings.root, ui_name) if ui_name else None,
        )
        launch.build(engine)
        with engine.lock("smoke --agent"):
            offline = launch.access == "offline" and not no_peers
            if offline and engine.network_document("agents", missing_ok=True) is None:
                # With no llama service (LLM_MODEL_SERVER=false) nothing has
                # created the network yet; a first container does, so the
                # check gets the gateway the network is created with.
                created = launch.run(
                    engine, f"tokencrate-agent-check-{secrets.token_hex(6)}", command=("true",), no_deps=True
                )
                if created.returncode:
                    raise TokenCrateError(
                        f"the container that creates the agents network failed (status {created.returncode})"
                    )
            name = f"tokencrate-agent-check-{secrets.token_hex(6)}"
            with (
                launch.session(engine, name) as proxy,
                publish.forwarder(engine, launch, name, ports) as options,
                publish.host_probe(ports) as reached,
            ):
                if proxy is not None:
                    gateway = proxy.gateway
                else:
                    gateway = engine.network_gateway("agents") if offline else ""
                result = launch.run(
                    engine,
                    name,
                    *options,
                    "-e",
                    f"TOKENCRATE_ENGINE={engine.name}",
                    "-e",
                    f"TOKENCRATE_CHECK_ACCESS={launch.access}",
                    *(("-e", "TOKENCRATE_CHECK_NO_PEERS=1") if no_peers else ()),
                    "-e",
                    f"TOKENCRATE_SESSION_PROXY={proxy.address if proxy else ''}",
                    "-e",
                    f"TOKENCRATE_AGENTS_GATEWAY={gateway}",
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
