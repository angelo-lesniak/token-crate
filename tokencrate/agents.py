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

from . import TokenCrateError, features, profiles, publish
from .engine import Engine
from .env import Settings
from .session import SkillRequest, plan, resolve_project_directory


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
    egress: bool,
    arguments: list[str],
    feature_names: str | None = None,
    cloud: bool = False,
    memory: str = "",
    skill_request: SkillRequest | None = None,
    ports: tuple[publish.Port, ...] = (),
) -> int:
    """One foreground session; its status is the agent's. The CLI has
    refused `cloud` and `memory` for oh-my-pi before this. Nothing here holds the stack
    lock: the pre-flight's checks refuse on their own when the stack moves,
    the build is content-addressed, and the session is the user's. With
    `ports`, the session's forwarder starts once the session has its
    address and goes when the session ends, however it ends
    (`publish.forwarder`)."""
    publish.sweep(engine)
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
    with publish.forwarder(engine, launch, name, ports) as options:
        return launch.run(engine, name, *options, command=(agent, *arguments), tty=terminal_is_ours()).returncode


def agent_check(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    agent: str,
    profile: str,
    *,
    ui_targets: str,
    feature_names: str | None = None,
    egress: bool = False,
    skill_request: SkillRequest | None = None,
    ui_name: str = "",
    ports: tuple[publish.Port, ...] = (),
) -> int:
    """Prove from inside an agent container that the model is reachable and
    that there is no route out, no browser-UI peer, and on Docker no gateway
    address on the agents network. The scratch project and agent home live
    in a temporary directory, removed after the container is stopped. The
    engine name, the gateway of the agents network, and the UI peers
    (`uis.peer_targets`) go in from here, because the container cannot
    tell a gateway from a peer. The check holds the stack lock while it
    runs: it is short, and a `down` meanwhile would turn into a finding.

    With `egress` the same container runs under the overlay, on the default
    network instead of the agents network: a route out is then the expected
    finding, the gateway probe does not apply, and what still must not be
    reachable is a browser UI, including one started with --egress or
    --cloud. No provider key is passed
    either way, so the check never carries a credential.

    `ui_name` builds that UI into the checked image, so its `check` lines
    run too; the container is still a terminal agent's, not the UI's.

    With `ports` the container is published as `agent --publish` publishes
    a session: it listens on each session port, the host connects to each
    host port and reports what it reached and the loopback binding
    (`publish.host_findings`). With or without, the container must reach
    no running forwarder's `port-publish` address (`publish.peer_targets`):
    that network has a route out."""
    publish.sweep(engine)
    publish.check(engine, ports)
    # A real path: the retained mounts below it refuse a linked ancestor.
    scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="tokencrate-agent-check-")))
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
            if not egress and engine.network_document("agents", missing_ok=True) is None:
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
            gateway = "" if egress else engine.network_gateway("agents")
            name = f"tokencrate-agent-check-{secrets.token_hex(6)}"
            with publish.forwarder(engine, launch, name, ports) as options, publish.host_probe(ports) as reached:
                result = launch.run(
                    engine,
                    name,
                    *options,
                    "-e",
                    f"TOKENCRATE_ENGINE={engine.name}",
                    "-e",
                    f"TOKENCRATE_AGENTS_GATEWAY={gateway}",
                    "-e",
                    f"TOKENCRATE_UI_TARGETS={ui_targets}",
                    "-e",
                    f"TOKENCRATE_PUBLISH_PEERS={publish.peer_targets(engine)}",
                    command=("/usr/local/bin/tokencrate-agent-check",),
                    no_deps=True,
                )
                failures = publish.host_findings(engine, name, ports, reached) if ports else 0
        return result.returncode or (1 if failures else 0)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
