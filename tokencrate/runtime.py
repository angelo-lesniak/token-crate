"""The model services: host directories, rendering, start, wait, status."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from collections.abc import Callable, Iterator
from pathlib import Path

from . import TokenCrateError, devices, images, legacy, models, profiles, services
from .agenthome import AGENTS
from .containers import PROJECT_LABEL, SESSION_LABEL
from .engine import Engine, label, name_of, state_of
from .env import Settings
from .localhttp import http_get, http_post

# A container in one of these states will not answer (`restarting`: a crash
# loop under a restart policy; `removed`: the engine no longer knows it);
# anything else is polled again until the timeout.
STOPPED_STATES = ("exited", "dead", "stopped", "restarting", "removing", "removed")
LLAMA_NOT_RUNNING = "the model server is not running (run: bash bin/tokencrate up)"
# How many polls (two seconds apart) the default profile may still read
# `unloaded` after this run's own load request before that counts as failed.
LOAD_GRACE_POLLS = 3


# What `init` writes: `.env.example` stays the defaults layer, so a setting
# is copied into `.env` only to change it, and a later checkout's new
# default applies without an edit.
ENV_HEADER = """\
# Settings for this machine, read by bin/tokencrate; not committed. Every
# setting and its default is documented in .env.example.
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
    print("The storage directories are ready. To change a setting, copy its line from .env.example into .env.")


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


# The judge service (LLM_JUDGE_SERVER=true) serves these weights, at the path
# services.JUDGE_MODEL names, and takes about this much memory of its device
# beside the default profile, measured and rounded up: 6.9 GiB of an RTX
# 5090, 7.0 GiB of a Radeon 610M's VRAM and GTT, and 9.7 GiB resident on cpu.
JUDGE_WEIGHTS = "nemotron-3.5-decision-8b-q4-k-m"
JUDGE_MEMORY_GIB = {"nvidia": 7, "amd": 7, "cpu": 10}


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


def judge_files(configuration: profiles.Configuration) -> list[models.ModelFile]:
    return [item for item in configuration.weights_catalog[JUDGE_WEIGHTS].files if item.role != "mmproj"]


def require_weights(
    settings: Settings,
    configuration: profiles.Configuration,
    rendered: list[profiles.RenderedProfile],
    fetching: tuple[str, ...] = (),
) -> None:
    """Refuse a start without the weights of the judge service or of the
    default profile, unless `fetching`, what `up` is about to download,
    names them."""
    if settings.judge_server and JUDGE_WEIGHTS not in fetching:
        if profiles.missing_files(judge_files(configuration), weights_directory(settings)):
            raise TokenCrateError(
                f"LLM_JUDGE_SERVER needs the weights {JUDGE_WEIGHTS} "
                f"(run: bash bin/tokencrate weights fetch {JUDGE_WEIGHTS}, or set LLM_JUDGE_SERVER=false)"
            )
    name = settings.default_profile
    if name and name not in {item.profile.name for item in rendered if item.loadable}:
        weights = configuration.find(name).weights
        if weights not in fetching:
            raise TokenCrateError(
                f"the weights of the default profile {name} are not downloaded; run: bash bin/tokencrate up "
                f"--weights {weights}; or set LLM_DEFAULT_PROFILE to a profile that can load"
            )


def check_configuration(settings: Settings, configuration: profiles.Configuration, fetching: tuple[str, ...]) -> None:
    """What `start_stack` refuses about the configuration, judged before the
    download and before models.ini is written: a running model server takes
    no new session once that file differs from the one it started with."""
    require_judge_profile(settings)
    rendered, _ = profiles.evaluate(configuration, settings.default_profile, weights_directory(settings))
    require_weights(settings, configuration, rendered, fetching)


def require_judge_profile(settings: Settings) -> None:
    if shares_memory(settings) and not settings.default_profile:
        raise TokenCrateError(
            "LLM_JUDGE_SERVER needs LLM_DEFAULT_PROFILE, the profile doctor and up keep room for the judge beside"
        )


def start_stack(settings: Settings, engine: Engine, configuration: profiles.Configuration, timeout: int) -> None:
    """Render profiles against the downloaded model files, build the image
    of each model service unless the engine has it from the same inputs,
    start the model server with the publisher of its port, and wait until
    it is ready; with LLM_JUDGE_SERVER=true the judge follows. A container
    that already runs as described is kept, so the model stays loaded
    (`Engine.ensure`). The stack lock covers the starts and the stack
    record only; a `down` during the wait removes the container, and the
    wait reports that."""
    legacy.require_no_session(engine)
    publisher = services.model_publisher(engine.host, settings)
    # The port is judged first so a taken one fails before the build,
    # and again under the lock, which is the judgement that counts.
    if not legacy.holds_port(engine, settings.port):
        engine.require_port(publisher.name, settings.port)
    require_judge_profile(settings)
    require_weights(settings, configuration, render(settings, configuration))
    if settings.judge_server:
        files = [(JUDGE_WEIGHTS, model_file) for model_file in judge_files(configuration)]
        profiles.warn_outdated(files, weights_directory(settings))
    if settings.dashboard:
        prepare_metrics_directory(settings)
    device = devices.model_device(settings, "LLM_DEVICE")
    judge_device = devices.model_device(settings, "LLM_JUDGE_DEVICE") if settings.judge_server else device
    # The judge needs an image of its own only on another device.
    for backend in dict.fromkeys((device.backend, judge_device.backend)):
        images.build(engine, images.llama(settings, backend))
    engine.pull(images.node(settings))
    llama = services.llama(engine.host, settings, device)
    with engine.lock("up"):
        legacy.require_no_session(engine)
        legacy.remove(engine)
        engine.require_port(publisher.name, settings.port)
        # Before anything exists, so that `down` and the next `up` look on this
        # engine for what a failed or killed start leaves.
        engine.record_stack()
        engine.ensure_volume(services.model_volume(engine.host))
        # The publisher first: a port fault shows before the model loads.
        engine.ensure(publisher)
        engine.ensure(llama)
    # Doctor judged the card against the default profile beside the judge,
    # so another profile the running router kept loaded gives way first.
    names = (llama.name, publisher.name)
    wait_until_ready(settings, engine, names, timeout, replace_other=shares_card(settings))
    if settings.judge_server:
        judge = services.judge(engine.host, settings, judge_device)
        with engine.lock("up"):
            engine.ensure_volume(services.judge_volume(engine.host))
            engine.ensure(judge)
        wait_for_judge(engine, judge.name, timeout)
        print(f"Judge service ready for the judge feature (weights {JUDGE_WEIGHTS})")


def prepare_metrics_directory(settings: Settings) -> Path:
    """The metrics collector's day files' directory, which only the llama
    service mounts, writable (`services.llama`): a real directory,
    created for the calling user, the container user on both engines, and
    outside every directory a container mounts, so no other container sees
    it. A `data` link may lead it out of the checkout, which no project may
    contain or lie inside, but not below the home directory or an
    LLM_PROJECT_ROOTS entry, where an agent could mount it as a project."""
    path = settings.metrics_dir
    if path.is_symlink():
        raise TokenCrateError(f"the metrics directory must be a directory, not a link: {path}")
    real = Path(os.path.realpath(path))
    for place in settings.storage:
        if place.mounted and (real.is_relative_to(place.path) or place.path.is_relative_to(real)):
            raise TokenCrateError(
                f"the metrics directory {real} must not contain or lie inside {place.label} ({place.path}), "
                f"which containers mount; set {place.key} elsewhere"
            )
    if not real.is_relative_to(os.path.realpath(settings.root)):
        for root in project_roots(settings):
            if real.is_relative_to(root) or root.is_relative_to(real):
                raise TokenCrateError(
                    f"the metrics directory {real} must not contain or lie inside {root}, below which agents "
                    f"mount projects (the home directory or LLM_PROJECT_ROOTS); point {path.parent} elsewhere"
                )
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as error:
        # A dangling `data` link, for one: mkdir cannot create its target.
        link = next((parent for parent in path.parents if parent.is_symlink() and not parent.exists()), None)
        named = f" ({link} is a link to a missing directory)" if link else ""
        raise TokenCrateError(f"cannot create the metrics directory {real}: {error.strerror}{named}") from error
    if path.is_symlink() or not path.is_dir():
        raise TokenCrateError(f"the metrics directory must be a directory, not a link: {path}")
    return path


def project_roots(settings: Settings) -> list[Path]:
    """The directories below which `agent` mounts projects: the home
    directory and each LLM_PROJECT_ROOTS entry that is an absolute
    directory, resolved as session.resolve_project_directory does."""
    home = settings.environ.get("HOME", "")
    entries = [home, *settings.get("LLM_PROJECT_ROOTS").split(":")]
    return [Path(os.path.realpath(entry)) for entry in entries if entry.startswith("/") and os.path.isdir(entry)]


def stop_stack(engine: Engine) -> None:
    """Remove every container, volume, and network of this project, whatever
    the settings say now, then the stack record, so the next `up` may
    choose its engine; name the removed containers."""
    with engine.lock("down"):
        old = legacy.containers(engine)
        # The sessions before the model services they use.
        owned = sorted(engine.containers(), key=lambda item: label(item, SESSION_LABEL) == "")
        # Podman does not stop a paused container.
        for item in (*old, *owned):
            if state_of(item) == "paused":
                engine.command("unpause", item["Id"], capture=True, check=False)
        legacy.remove(engine)
        engine.remove_containers(item["Id"] for item in owned)
        # Before the volumes, as `session.end_session` does.
        shutil.rmtree(engine.settings.sessions_dir, ignore_errors=True)
        engine.remove_all("volume")
        engine.remove_all("network")
        engine.forget_stack()
    names = ", ".join(name_of(item) for item in (*old, *owned))
    print(f"Removed {names}." if names else "No containers to remove.")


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


def poll(
    engine: Engine,
    names: tuple[str, ...],
    timeout: int,
    *,
    hint: str,
    interval: float = 2,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[None]:
    """Yield every `interval` seconds while the named containers run and the
    deadline has not passed; the caller returns from its loop body once
    they are ready. A container in one of STOPPED_STATES is refused by its
    name, and `hint` says what to look at."""
    deadline = clock() + timeout
    while True:
        for name in names:
            if (state := engine.container_state(name)) in STOPPED_STATES:
                raise TokenCrateError(f"the container {name} is {state} before it was ready. {hint}")
        yield
        if clock() >= deadline:
            raise TokenCrateError(f"{names[0]} did not become ready within {timeout}s. {hint}")
        sleep(interval)


def wait_until_ready(
    settings: Settings,
    engine: Engine,
    names: tuple[str, ...],
    timeout: int,
    *,
    replace_other: bool = False,
    **poll_options,
) -> None:
    """Wait until the router answers on the published port and, when a default
    profile is set, until it reports that profile as loaded.

    A fresh container loads the profile at start (`loading`, then `loaded`);
    `unloaded` after that means its model server exited. `up` keeps a
    running container whose description did not change: when another
    profile holds the single model slot, the router loads the default on its
    first request and `up` says so, unless `replace_other` asks for the
    default in its place (doctor checked room for the judge service beside
    the default profile only); when nothing is loaded (an earlier load
    failed), `up` asks the router to load the profile once. The load
    request returns once the router has unloaded the other profile and
    started the default, so it may take as long as the wait. The containers
    `names`, the server's and its publisher's, must stay running throughout;
    an exit or removal fails immediately."""
    profile = settings.default_profile
    load_started = False
    polls = asked = 0
    refused = ""
    for _ in poll(
        engine,
        names,
        timeout,
        hint="A model that still loads shows in status once it is loaded. Check the logs: bash bin/tokencrate logs",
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


def wait_for_judge(engine: Engine, name: str, timeout: int, **poll_options) -> None:
    """Wait until the judge service answers /health. llama-server listens
    before it loads the model and answers 503 until then; the host has no way
    to the judge, so the check runs in its container."""
    url = f"http://127.0.0.1:{services.SERVICE_PORT}/health"
    hint = f"Check its logs: {engine.name} logs {name}, or set LLM_JUDGE_SERVER=false"
    for _ in poll(engine, (name,), timeout, hint=hint, **poll_options):
        if not engine.command("exec", name, "curl", "-sfo", "/dev/null", url, capture=True, check=False).returncode:
            return


def print_containers(settings: Settings, engine: Engine) -> None:
    engine.command("ps", "--all", "--filter", f"label={PROJECT_LABEL}={settings.project_name}")


def print_models(settings: Settings, engine: Engine) -> None:
    if engine.running("llama"):
        print("Models (GET /models):")
        states = model_states(settings)
        if states is None:
            print("  (not reachable yet)")
        for name, status in (states or {}).items():
            print(f"  {name}: {status}")
        print()
