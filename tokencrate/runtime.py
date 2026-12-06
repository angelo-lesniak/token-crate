"""The llama service: host directories, rendering, start, wait, status."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path

from . import TokenCrateError, devices, profiles, warn
from .agenthome import AGENTS
from .engine import PROJECT_LABEL, SERVICE_LABEL, Engine, addresses
from .env import Settings
from .localhttp import http_get, http_post

# A container in one of these states will not answer (`restarting`: a crash
# loop under a restart policy; `removed`: the engine no longer knows it);
# anything else is polled again until the timeout.
STOPPED_STATES = ("exited", "dead", "stopped", "restarting", "removing", "removed")
# How many polls (two seconds apart) the default profile may still read
# `unloaded` after this run's own load request before that counts as failed.
LOAD_GRACE_POLLS = 3
# On a session proxy (compose.yaml): the model server's address it relays to.
LLAMA_ADDRESS_LABEL = "io.tokencrate.llama-address"
# What carries each model service's traffic on the default network, and
# for llama publishes its port (compose.yaml): the model services sit on
# internal networks alone.
FORWARDERS = {"llama": "llama-forward", "judge": "judge-forward"}


# What `init` writes: `.env.example` stays the defaults layer, so a setting
# is copied into `.env` only to change it, and a later checkout's new
# default applies without an edit.
ENV_HEADER = """\
# Settings for this machine, read by bin/tokencrate and by Compose; not
# committed. Every setting and its default is documented in .env.example.
# A setting omitted here keeps that default: copy a line here only to
# change it (for example LLM_WEIGHTS_DIR, CONTAINER_ENGINE, or the Git
# identity for the agent's commits).
"""


def init_project(settings: Settings) -> None:
    env_file = settings.root / ".env"
    if not env_file.is_file():
        env_file.write_text(ENV_HEADER, encoding="utf-8")
        print(f"Created {env_file}")
    else:
        print(f"Keeping existing {env_file}")
    env_file.chmod(0o600)
    prepare_host_directories(settings)
    print("TokenCrate host directories are ready. Review .env before starting.")


def prepare_host_directories(settings: Settings) -> None:
    """The storage entries `init` owns, plus the home directory of each
    agent below the agents directory."""
    for place in settings.storage:
        if place.created_by_init:
            place.path.mkdir(parents=True, exist_ok=True)
    for agent in AGENTS:
        (settings.agents_dir / agent).mkdir(exist_ok=True)


def weights_directory(settings: Settings) -> Path:
    path = settings.weights_dir
    if not path.is_dir():
        raise TokenCrateError(f"weights directory does not exist: {path} (run: bash bin/tokencrate init)")
    return Path(os.path.realpath(path))


def render(settings: Settings, configuration: profiles.Configuration) -> list[profiles.RenderedProfile]:
    """Render config/profiles and config/weights into build/, leaving out a
    profile whose model files are missing and one whose weights need a
    newer llama.cpp build than pins.env pins."""
    return profiles.render(
        configuration,
        output_dir=settings.build_dir,
        models_root=weights_directory(settings),
        default_profile=settings.default_profile,
    )


def config_digest(settings: Settings) -> str:
    return hashlib.sha256((settings.build_dir / profiles.CONFIG_FILE_NAME).read_bytes()).hexdigest()


# The dashboard services's services, started by name: `compose up llama`
# starts llama alone, and a profile flag by itself starts nothing. The GPU
# exporter has its own profile, added when the llama service runs on nvidia
# (compose/llama-cuda.yaml gives it the device).
DASHBOARD_SERVICES = ("llama-exporter", "victoriametrics", "grafana")
DASHBOARD_GPU_SERVICE = "gpu-exporter"
DASHBOARD_RETENTION = "90 days"
# The judge service (LLM_JUDGE_SERVER=true) serves these weights,
# at the path its command in compose.yaml names, and takes about this much
# memory of its device beside the default profile: VRAM on nvidia, the
# 4.6 GiB it took of a Radeon 610M's GTT on amd, and the 5.7 GiB it held
# resident on cpu, each rounded up.
JUDGE_WEIGHTS = "kev-4b-q4-k-m"
JUDGE_MEMORY_GIB = {"nvidia": 4, "amd": 5, "cpu": 6}
# The judge service's --port (compose.yaml).
JUDGE_PORT = 8080


def shares_card(settings: Settings) -> bool:
    """Whether the judge service runs on the model server's GPU, where
    doctor keeps room for it beside the default profile only."""
    return settings.judge_server and settings.judge_device == settings.device != "cpu"


def shares_memory(settings: Settings) -> bool:
    """Whether doctor counts the judge service in one memory pool with the
    default profile: on the model server's GPU, in system memory with both
    on cpu, or with one on cpu and the other on an integrated AMD GPU,
    whose memory is system memory (devices.AmdMemory)."""
    if not settings.judge_server:
        return False
    placed = {settings.device, settings.judge_device}
    if len(placed) == 1:
        return True
    if placed != {"amd", "cpu"}:
        return False
    key = "LLM_DEVICE" if settings.device == "amd" else "LLM_JUDGE_DEVICE"
    node = devices.vendor_render_node("amd", f"{key}=amd", devices.DRM_CLASS, devices.DRI_DIRECTORY)
    memory = devices.amd_memory(node, devices.DRM_CLASS, devices.KFD_TOPOLOGY)
    return memory is not None and memory.integrated


def start_stack(settings: Settings, engine: Engine, configuration: profiles.Configuration, timeout: int) -> None:
    """Render profiles against the downloaded model files, build the image
    of the llama service (and of the judge service, for its device), start
    the llama service in the background, and wait until it is ready. The
    hash of the rendered models.ini travels as a container label, so
    Compose recreates the container when the file changed and keeps it
    otherwise. With LLM_DASHBOARD=true the dashboard services follow, and
    with LLM_MEMORY_SERVER=true the memory server, and with
    LLM_JUDGE_SERVER=true the judge service. The stack lock covers
    the Compose `up` calls and the stack record only: the image build is
    content-addressed and the readiness wait polls, so a `down` meanwhile
    removes the container and the wait reports that."""
    # The ports are judged first so a taken one fails before the build,
    # and again under the lock, which is the judgement that counts.
    engine.require_port(FORWARDERS["llama"], settings.port)
    if settings.dashboard:
        if settings.dashboard_port == settings.port:
            raise TokenCrateError("LLM_DASHBOARD_PORT must differ from LLM_PORT")
        engine.require_port("grafana", settings.dashboard_port)
    if settings.memory_server and not settings.default_profile:
        raise TokenCrateError(
            "LLM_MEMORY_SERVER needs LLM_DEFAULT_PROFILE, the profile the memory server extracts with"
        )
    if shares_memory(settings) and not settings.default_profile:
        raise TokenCrateError(
            "LLM_JUDGE_SERVER needs LLM_DEFAULT_PROFILE, the profile doctor and up keep room for the judge beside"
        )
    if settings.judge_server and profiles.missing_files(
        [
            model_file
            for model_file in configuration.weights_catalog[JUDGE_WEIGHTS].files
            if model_file.role != "mmproj"
        ],
        weights_directory(settings),
    ):
        raise TokenCrateError(
            f"LLM_JUDGE_SERVER needs the weights {JUDGE_WEIGHTS} "
            f"(run: bash bin/tokencrate weights fetch {JUDGE_WEIGHTS}, or set LLM_JUDGE_SERVER=false)"
        )
    rendered = render(settings, configuration)
    default_profile = settings.default_profile
    if default_profile and default_profile not in {item.profile.name for item in rendered if item.loadable}:
        raise TokenCrateError(
            f"the default profile {default_profile} is not loadable; download its weights "
            f"(bash bin/tokencrate weights fetch {configuration.find(default_profile).weights}) "
            "or set LLM_DEFAULT_PROFILE to a profile listed as loadable above"
        )
    extra = {"TOKENCRATE_CONFIG_SHA256": config_digest(settings)}
    # The judge needs an image of its own only on another device.
    if settings.judge_server and settings.judge_device != settings.device:
        engine.compose("build", "llama", "judge", compose_profiles=("judge",), model_overlays=True, **extra)
    else:
        engine.compose("build", "llama", model_overlays=True, **extra)
    with engine.lock("up"):
        engine.require_port(FORWARDERS["llama"], settings.port)
        remove_stopped(engine, "llama")
        engine.compose("up", "--no-build", "--detach", "llama", model_overlays=True, **extra)
        engine.record_stack()
    # Doctor judged the card against the default profile beside the judge,
    # so another profile the running router kept loaded gives way first.
    wait_until_ready(settings, engine, timeout, replace_other=shares_card(settings))
    if settings.dashboard:
        with engine.lock("up"):
            engine.require_port("grafana", settings.dashboard_port)
            start_dashboard(settings, engine)
    if settings.memory_server:
        with engine.lock("up"):
            engine.compose("up", "--no-build", "--detach", "hindsight", compose_profiles=("memory",))
        print(f"Memory server started for agent pi --memory (its database is under {settings.agents_dir}/hindsight)")
    if settings.judge_server:
        with engine.lock("up"):
            remove_stopped(engine, "judge")
            engine.compose("up", "--no-build", "--detach", "judge", compose_profiles=("judge",), model_overlays=True)
        wait_for_judge(engine, timeout)
        print(f"Judge service ready for the judge feature (Kev-4B, weights {JUDGE_WEIGHTS})")


def remove_stopped(engine: Engine, service: str) -> None:
    """Remove a stopped container of a model service before `up` starts it:
    podman-compose recreates a changed forwarder with its running
    dependents alone, but removes the stopped ones too and then starts
    a container it no longer has. `up` creates the service again."""
    stopped = set(engine.container_ids(service, all_states=True)) - set(engine.container_ids(service))
    engine.remove_containers([{"Id": container} for container in sorted(stopped)])


def warn_about_stale_llama_entries(engine: Engine) -> None:
    """Name the running sessions and UIs whose hosts entry for `llama`
    (compose/agent-llama.yaml) holds another address than llama-forward's
    on the default network, as after `up` recreated that forwarder, and
    the session proxies that
    relay to such an address (their label; an offline relay names the
    server and holds none): that address can pass to another container on
    the default network, which would receive their conversations. An
    entry that names a session proxy is its relay. `up` warns and starts
    anyway, since the sessions belong to the user."""
    engine.running_llama_id()
    forwarder = engine.container_ids(FORWARDERS["llama"])
    address = engine.network_address(forwarder[0], "default") if len(forwarder) == 1 else ""
    running = engine.containers(all_states=False)
    relays = {
        held
        for item in running
        if item["Config"]["Labels"].get(SERVICE_LABEL) == "session-proxy"
        for held in addresses(item).values()
    }
    stale = sorted(
        item["Name"].lstrip("/")
        for item in running
        if item["Config"]["Labels"].get(LLAMA_ADDRESS_LABEL, "") not in ("", address)
        or any(
            # Podman keeps `llama:<address>`; Docker Compose may write `llama=<address>`.
            (held := re.fullmatch(r"llama[:=](.+)", entry)) and held[1] not in (address, *relays)
            for entry in (item.get("HostConfig") or {}).get("ExtraHosts") or []
        )
    )
    if stale:
        warn(
            f"llama is at {address} (llama-forward) now, but these sessions and session proxies still send to its "
            f"old address, which another container may take: {', '.join(stale)}; end each and start it again "
            "(a UI: ui stop <name>, then ui <name> with its flags)"
        )


def start_dashboard(settings: Settings, engine: Engine) -> None:
    """The dashboard services beside the running model: VictoriaMetrics'
    samples live under data/dashboard, Grafana answers on loopback."""
    services, compose_profiles = list(DASHBOARD_SERVICES), ["dashboard"]
    if settings.device == "nvidia":
        services.append(DASHBOARD_GPU_SERVICE)
        compose_profiles.append("dashboard-gpu")
    engine.compose(
        "up", "--no-build", "--detach", *services, compose_profiles=tuple(compose_profiles), model_overlays=True
    )
    print(
        f"Dashboard at http://127.0.0.1:{settings.dashboard_port}/ "
        f"(Grafana over VictoriaMetrics; the samples of the last {DASHBOARD_RETENTION} stay under data/dashboard)"
    )


def stop_stack(engine: Engine) -> None:
    """Remove all project-owned containers and networks without launch
    config, then the stack record, so the next `up` may choose its engine."""
    with engine.lock("down"):
        owned = engine.containers()
        # podman-compose turns depends_on into --requires, and Podman
        # refuses to remove a container that another one requires.
        required = {dependency for item in owned for dependency in item.get("Dependencies") or ()}
        engine.remove_containers(sorted(owned, key=lambda item: item["Id"] in required))
        pods = sorted({item["Pod"] for item in owned if item.get("Pod")})
        if engine.name == "podman" and pods:
            engine.command("pod", "rm", *pods)
        networks = engine.command(
            "network",
            "ls",
            "--quiet",
            "--filter",
            f"label={PROJECT_LABEL}={engine.settings.project_name}",
            capture=True,
        ).stdout.split()
        if networks:
            engine.command("network", "rm", *networks)
        shutil.rmtree(engine.settings.build_dir / "sessions", ignore_errors=True)
        engine.forget_stack()


def require_isolated_networks(engine: Engine) -> None:
    """The internal networks as the Compose files declare them: internal,
    created by this Compose project, on Docker without a gateway address
    (compose/docker.yaml), and on rootless Podman with IPv4 forwarding
    off on the bridge, which is what keeps a session on another network
    from reaching the containers on it (docs/privacy.md: an internal
    bridge created before forwarding was switched on in the engine's
    network namespace forwards). Compose keeps an existing network with
    the options it was created with, so a network made without the
    overlay, or by hand under the project's name, would keep its options
    silently. `up` refuses before any download, and every agent session
    refuses before its container starts, until the network is gone. With
    LLM_MODEL_SERVER false `up` is refused, so the remedy is the start
    itself, which creates the network again."""
    again = "up" if engine.settings.model_server else "start the session again"
    rebuild = f"Run: bash bin/tokencrate down, then {again}"
    for network in ("agents", "ui", "dashboard", "memory", "filtered", "model"):
        document = engine.network_document(network, missing_ok=True)
        if document is None:
            continue
        labels = document.get("Labels") or document.get("labels") or {}
        if labels.get(PROJECT_LABEL) != engine.settings.project_name:
            name = f"{engine.settings.project_name}_{network}"
            raise TokenCrateError(
                f"the {network} network was not created by this Compose project; "
                f"remove it ({engine.name} network rm {name}), then "
                + ("run: bash bin/tokencrate up" if engine.settings.model_server else again)
            )
        if not document.get("Internal", document.get("internal")):
            raise TokenCrateError(f"the {network} network is not internal. {rebuild}")
        require_isolated_bridge(engine, network, document, f". {rebuild}")


def require_isolated_bridge(
    engine: Engine, network: str, document: dict, remedy: str = "", *, strict: bool = False
) -> None:
    """One internal network's boundary: on Docker no gateway address, on
    rootless Podman no IPv4 forwarding on its bridge. No bridge exists
    while no container uses the network, so a missing one passes, and a
    flag that cannot be read is a warning: the probe failed, the boundary
    is unjudged. With `strict` (a session network, whose bridge exists)
    both refuse, since the session would start with its boundary
    unjudged. `remedy` ends the refusal of a crossable boundary."""
    if engine.name == "docker":
        if gateway := engine.network_gateway(network):
            raise TokenCrateError(
                f"the {network} network keeps a host gateway address ({gateway}); it was created without "
                f"gateway mode isolated{remedy}"
            )
        return
    interface = str(document.get("network_interface") or "")
    flag, cause = engine.bridge_forwarding(interface) if interface else ("", "no bridge interface reported")
    if flag == "1":
        raise TokenCrateError(
            f"the {network} network's bridge {interface} forwards IPv4 traffic, so a session on another network "
            f"can reach it{remedy}"
        )
    if flag == "0" or not (strict or (interface and "No such file" not in cause)):
        return
    unread = f"could not read the forwarding flag of the {network} network's bridge {interface}: {cause}"
    if strict:
        raise TokenCrateError(unread)
    warn(unread)


def model_states(settings: Settings) -> dict[str, str] | None:
    """The router's model listing (GET /models) as {id: status}, where the
    status is `unloaded`, `loading`, `loaded`, or `sleeping`; None when the
    service does not answer."""
    body = http_get(f"{settings.service_url}/models")
    if body is None:
        return None
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return None
    states: dict[str, str] = {}
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            status = entry.get("status")
            states[entry["id"]] = str(status.get("value", "")) if isinstance(status, dict) else ""
    return states


def poll(state, timeout: int, *, stopped: str, timed_out: str, sleep=time.sleep, clock=time.monotonic):
    """Yield every two seconds while the container runs and the deadline has
    not passed; the caller returns from its loop body once it is ready.
    `state` reports the container's state; one of `STOPPED_STATES` raises
    `stopped` with `{state}` filled in, the deadline raises `timed_out`."""
    deadline = clock() + timeout
    while True:
        current = state()
        if current in STOPPED_STATES:
            raise TokenCrateError(stopped.format(state=current))
        yield
        if clock() >= deadline:
            raise TokenCrateError(timed_out)
        sleep(2)


def wait_until_ready(
    settings: Settings, engine: Engine, timeout: int, *, replace_other: bool = False, **poll_options
) -> None:
    """Wait until the router answers on the published port and, when a default
    profile is set, until it reports that profile as loaded.

    A fresh container loads the profile at start (`loading`, then `loaded`);
    `unloaded` after that means its model server exited. Compose keeps a
    running container whose configuration did not change: when another
    profile holds the single model slot, the router loads the default on its
    first request and `up` says so, unless `replace_other` asks for the
    default in its place (doctor checked room for the judge service beside
    the default profile only); when nothing is loaded (an earlier load
    failed), `up` asks the router to load the profile once. The load
    request returns once the router has unloaded the other profile and
    started the default, so it may take as long as the wait. The container
    must stay running throughout; an exit or removal fails immediately."""
    # Looked up in every state: a container that exited between `up` and
    # this first poll is judged by the poll like any later exit.
    ids = engine.container_ids("llama", all_states=True)
    container_id = ids[0] if ids else ""
    profile = settings.default_profile
    load_started = False
    polls = asked = 0
    refused = ""
    for _ in poll(
        lambda: engine.container_state(container_id) if container_id else "removed",
        timeout,
        stopped="container is {state} before it was ready. Check the logs: bash bin/tokencrate logs",
        timed_out=(
            f"container did not become ready within {timeout}s; it keeps loading, and status shows the profile "
            "once it is loaded. Check the logs: bash bin/tokencrate logs"
        ),
        **poll_options,
    ):
        polls += 1
        states = model_states(settings)
        if states is None:
            continue
        if not profile:
            print(f"TokenCrate is healthy at {settings.service_url}/")
            return
        status = states.get(profile, "")
        if status in ("loaded", "sleeping"):
            print(f"TokenCrate is ready at {settings.service_url}/ with profile {profile} loaded")
            return
        if status == "loading":
            load_started = True
            continue
        if status == "unloaded" and not load_started and not refused:
            if not asked:
                if occupied := [name for name, value in states.items() if value in ("loading", "loaded", "sleeping")]:
                    if not replace_other:
                        print(
                            f"TokenCrate is running at {settings.service_url}/ with profile {occupied[0]} loaded; "
                            f"profile {profile} loads on its first request"
                        )
                        return
                    print(
                        f"Unloading profile {occupied[0]} and loading profile {profile}, since doctor "
                        "checked room for the judge beside the default profile only"
                    )
                refused = http_post(f"{settings.service_url}/models/load", {"model": profile}, timeout=timeout)
                asked = polls
                continue
            if polls - asked <= LOAD_GRACE_POLLS:
                # The router spawns the model server after answering the
                # load request; the listing may still say unloaded.
                continue
        # `loading` then `unloaded` is a model server that exited; a load
        # this run asked for and that never began was refused outright or
        # failed at once, and the refusal is the more useful half.
        cause = f" (the load request was refused: {refused})" if refused else ""
        raise TokenCrateError(
            f"profile {profile} is {status or 'not listed'} instead of loaded{cause}. "
            "Check the logs: bash bin/tokencrate logs"
        )


def wait_for_judge(engine: Engine, timeout: int, **poll_options) -> None:
    """Wait until the judge service answers /health. llama-server listens
    before it loads Kev-4B and answers 503 until then; the judge publishes
    no port, so the check runs in its container."""
    ids = engine.container_ids("judge", all_states=True)
    container_id = ids[0] if ids else ""
    logs = f"{engine.name} logs {container_id or 'the judge container'}"
    remedy = f"Check its logs: {logs}, or set LLM_JUDGE_SERVER=false"
    probe = ("exec", container_id, "curl", "-sf", "-o", "/dev/null", f"http://127.0.0.1:{JUDGE_PORT}/health")
    for _ in poll(
        lambda: engine.container_state(container_id) if container_id else "removed",
        timeout,
        stopped=f"the judge container is {{state}} before it was ready. {remedy}",
        timed_out=f"the judge did not become ready within {timeout}s. {remedy}",
        **poll_options,
    ):
        if engine.command(*probe, capture=True, check=False).returncode == 0:
            return


def print_containers(settings: Settings, engine: Engine) -> None:
    engine.command("ps", "--all", "--filter", f"label={PROJECT_LABEL}={settings.project_name}")


def print_models(settings: Settings, engine: Engine) -> None:
    if engine.llama_container_ids():
        print("Models (GET /models):")
        states = model_states(settings)
        if states is None:
            print("  (not reachable yet)")
        for name, status in (states or {}).items():
            print(f"  {name}: {status}")
        print()
