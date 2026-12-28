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
import signal
import sys
import tempfile
from pathlib import Path

from . import egresslog, features, legacy, profiles, publish, stale, warn
from .engine import Engine
from .env import Settings
from .session import SkillRequest, plan, resolve_project_directory


def terminal_is_ours() -> bool:
    """Whether the engine may attach the terminal: both standard streams
    are one and this process runs in its foreground process group. A
    command under `timeout`, in cron, or in a pipeline is not, and an
    attach would stop it with SIGTTIN, silently."""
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
    """One foreground session; its status is the agent's. Its proxy and
    the publisher of its `ports` start before it and go when it ends,
    however it ends (`session.Launch.helpers`). Only their start holds the
    stack lock: the build is content-addressed, and the session is the
    user's. A session with a route out ends with the hosts it reached and
    was refused on stderr (`egress_summary`)."""
    legacy.refuse(engine)
    stale.sweep(engine)
    publish.check(engine, ports)
    launch = plan(
        settings,
        engine,
        configuration,
        f"tokencrate-agent-{secrets.token_hex(6)}",
        profile,
        resolve_project_directory(settings, project_dir),
        feature_names=feature_names,
        egress=egress,
        cloud=cloud,
        memory=memory,
        skill_request=skill_request,
        ports=ports,
    )
    launch.build(engine)
    if ports:
        print(f"Published ports: {publish.shown(ports)}", flush=True)
    log = launch.session.log
    start = log_size(log) if log else 0
    started = False
    try:
        with launch.helpers(engine):
            started = True
            tty = terminal_is_ours()
            status = launch.run(engine, (agent, *arguments), tty=tty)
        if status == 128 + signal.SIGTERM:
            # Nothing in the session ended it, and the agent says nothing.
            warn("the session's container was stopped from outside, as by: bash bin/tokencrate down")
        elif tty and not arguments:
            # pi names its own command, which the host does not have.
            warn("to reopen this session from the host, run the same command with -- --continue at its end")
        return status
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


def model_findings(engine: Engine) -> str:
    """What the running model services find when llama-server downloads a
    request's image URL itself, which no switch turns off: they have no
    network, and no public name resolves (getent's status 2, not found).
    Checked from outside, since a request cannot tell a refused download
    from a missing image. A probe that could not run fails.
    `<ok|fail>|<text>` entries joined by `;` for the check
    (TOKENCRATE_HOST_FINDINGS)."""
    findings = []
    for role in ("llama", "judge"):
        found = engine.running(role)
        if found is None:
            continue
        mode = (found.get("HostConfig") or {}).get("NetworkMode") or "unknown"
        findings.append(f"ok|{role} has no network" if mode == "none" else f"fail|{role} has the network {mode}")
        probe = engine.command("exec", found["Id"], "getent", "hosts", "example.com", capture=True, check=False)
        if probe.returncode == 2:
            findings.append(f"ok|{role} resolves no public name (example.com)")
        elif probe.returncode == 0:
            findings.append(f"fail|{role} resolves a public name (example.com), so it can download image URLs")
        else:
            findings.append(f"fail|{role}: the resolver check did not run (getent exited {probe.returncode})")
    return ";".join(findings)


def agent_check(
    settings: Settings,
    engine: Engine,
    configuration: profiles.Configuration,
    profile: str,
    *,
    feature_names: str | None = None,
    egress: str = "",
    skill_request: SkillRequest | None = None,
    ui_name: str = "",
    ports: tuple[publish.Port, ...] = (),
) -> int:
    """Prove from inside an agent container that the model is reachable and
    that nothing else is (services/agents/agent-check.sh). The container
    starts as `agent` starts one, with the script in place of the agent;
    with `egress` (an allowlist or `report`) its proxy is the only route
    out. The scratch project and agent home live in a temporary directory,
    removed after the container is stopped, and the proxy's log goes with
    them. No provider key is passed, so the check never carries a
    credential. What only the host can tell goes in from here: the start's
    access and the model services' own findings (`model_findings`).

    `ui_name` builds that UI into the checked image, so its `check` lines
    run too; the container is still a terminal agent's, not the UI's. With
    `ports` the container listens on each session port, and the host
    connects to each host port and reports what it reached and the loopback
    binding (`publish.host_findings`)."""
    legacy.refuse(engine)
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
            f"tokencrate-agent-check-{secrets.token_hex(6)}",
            profile,
            scratch / "project",
            feature_names=feature_names,
            egress=egress,
            home=scratch / "home",
            skill_request=skill_request,
            checked_ui=features.load_ui(settings.root, ui_name) if ui_name else None,
            ports=ports,
        )
        launch.build(engine)
        environment = (
            ("TOKENCRATE_CHECK_ACCESS", launch.session.access),
            ("TOKENCRATE_HOST_FINDINGS", model_findings(engine)),
        )
        with launch.helpers(engine), publish.host_probe(ports) as reached:
            status = launch.run(engine, ("/usr/local/bin/tokencrate-agent-check",), environment)
            failures = publish.host_findings(engine, launch.session.id, ports, reached)
        return status or (1 if failures else 0)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if launch is not None and launch.session.log:
            shutil.rmtree(launch.session.log.parent, ignore_errors=True)
