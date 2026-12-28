"""Command-line dispatch: the command table, option parsing, and usage.

`COMMANDS` is the one description of the interface: each entry is a usage
line, the flags it accepts, and its handler. `USAGE` and every refusal of
a misplaced flag are generated from it. Usage and error text are part of
the documented interface (`docs/cli.md`), so a change here changes the
page."""

from __future__ import annotations

import contextlib
import io
import os
import re
import signal
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path
from typing import Any

from . import (
    PROJECT_ROOT,
    TokenCrateError,
    agenthome,
    agents,
    allowlists,
    checkpins,
    display,
    doctor,
    egresslog,
    env,
    features,
    legacy,
    models,
    probe,
    profiles,
    publish,
    runtime,
    session,
    skills,
    stacks,
    stale,
    stats,
    transcriptlog,
    uis,
    warn,
)
from . import engine as engines
from .names import NAME_RE, PROFILE_NAME_RE, parse_list, select_entries
from .stats import page as statspage
from .stats import server as statsserver

POSITIVE_INTEGER_RE = re.compile(r"^[1-9][0-9]*$")


@dataclass
class Context:
    """What every handler may need: the settings, and the pins and the
    model configuration read once, on first use. Commands that do not act
    on a profile never read the configuration, so a broken profile or
    weights manifest cannot stop `init`, or `doctor` without a selected or default profile."""

    settings: env.Settings

    @cached_property
    def pinned(self) -> dict[str, str]:
        return env.load_pins(PROJECT_ROOT / "pins.env")

    @cached_property
    def configuration(self) -> profiles.Configuration:
        return profiles.load(self.settings.config_dir, env.pinned_llama_build(self.pinned))


Options = dict[str, Any]
Handler = Callable[[Context, Options, list[str]], int | None]


@dataclass(frozen=True)
class Flag:
    """One option. `what` names the value it carries (empty for a switch)
    and `valid` accepts that value; a `repeatable` flag collects the value
    of each occurrence in a list. An `optional` value may be left out:
    the next argument is its value only when the command has its fewest
    positional arguments already and that argument does not start with
    `-`, so `agent --cloud pi` names the agent; else the flag is True, as
    a switch is."""

    what: str = ""
    valid: Callable[[str], object] = lambda raw: True
    repeatable: bool = False
    optional: bool = False


@dataclass(frozen=True)
class Command:
    """One usage line. `name` is the command and, after a space, either its
    subcommand (`weights fetch`) or the flag that selects a mode of it
    (`stats --serve`); `synopsis` is the rest of the usage line; `arguments`
    bounds the positional arguments (None: unbounded)."""

    name: str
    synopsis: str
    summary: str
    flags: dict[str, Flag]
    handler: Handler
    arguments: tuple[int, int | None] = (0, 0)

    @property
    def family(self) -> str:
        return self.name.split()[0]

    @property
    def selector(self) -> str:
        words = self.name.split()
        return words[1] if len(words) > 1 and words[1].startswith("--") else ""

    @property
    def usage(self) -> str:
        return f"bin/tokencrate {self.name} {self.synopsis}".rstrip()


SWITCH = Flag()
PROFILE = Flag("a profile id", PROFILE_NAME_RE.fullmatch)
PROFILES = Flag("a comma-separated list of profile ids", bool)
WEIGHTS = Flag("a comma-separated list of weights names", bool)
POSITIVE = Flag("a positive integer", POSITIVE_INTEGER_RE.fullmatch)
PORT = Flag("a port from 1 to 65535", partial(env.validate_port, label="--port"))
AGENT = Flag("pi", agenthome.AGENTS.__contains__)
FEATURES = Flag("a comma-separated list of features (or an empty string)")
SKILLS = Flag("a comma-separated list of skills, each <skill> or <source>/<skill> (or an empty string)")
UI = Flag("a UI name", bool)
SKILL_SETS = Flag("a comma-separated list of skill sets (or an empty string)")
STACK = Flag("a stack name", NAME_RE.fullmatch)
DIRECTORY = Flag("a directory", bool)
SINCE = Flag("a duration (30m, 12h, 7d, 2w) or an ISO date or date-time")
MEMORY = Flag("project or global", ("project", "global").__contains__)
CONTAINER = Flag("a container name", bool)
DISPLAY = Flag("a display number, such as :0", re.compile(r"^:?[0-9]+$").fullmatch)
PUBLISH = Flag(publish.SPEC, bool, repeatable=True)
EGRESS_WHAT = "report (every host, logged) or a comma-separated list of allowlists, features, and hosts"
EGRESS = Flag(EGRESS_WHAT, lambda raw: raw and not raw.startswith("-"))
CLOUD = Flag(EGRESS_WHAT, EGRESS.valid, optional=True)


# -- Parsing -------------------------------------------------------------------


class CommandHelp(Exception):
    """`--help` after a command: print the usage lines of its family."""

    def __init__(self, command: Command) -> None:
        super().__init__(command.name)
        self.command = command


def usage_error(name: str) -> TokenCrateError:
    return TokenCrateError(f"usage: {BY_NAME[name].usage}")


def names_for(flag: str, commands: list[Command]) -> str:
    """`a, b, or c` for the commands that accept `flag`: a family whose base
    command accepts it, or whose mode it selects, is named once, in the
    order of the usage text."""
    names: list[str] = []
    for command in commands:
        base = BY_NAME.get(command.family)
        name = command.family if command.selector == flag or base in commands else command.name
        if name not in names:
            names.append(name)
    if len(names) > 2:
        return ", ".join(names[:-1]) + ", or " + names[-1]
    return " or ".join(names)


def refusal(command: Command, flag: str) -> str:
    """Why `command` does not take `flag`: another command does, another
    mode of the same command does, or nothing does."""
    accepting = [entry for entry in COMMANDS if flag in entry.flags]
    related = [entry for entry in accepting if entry.family == command.family]
    if not accepting:
        return f"unknown option for {command.name}: {flag}"
    if not related:
        return f"{flag} is only valid with {names_for(flag, accepting)}"
    if command.selector and BY_NAME.get(command.family) in related:
        return f"{flag} is not valid with {command.selector}"
    return f"{flag} applies to {names_for(flag, related)}"


def resolve(argv: list[str]) -> tuple[Command, list[str]]:
    """The table entry `argv` names and the arguments left for it: the
    subcommand when the second word is one, else the mode whose selector
    appears, else the command itself."""
    word = argv[0]
    family = [entry for entry in COMMANDS if entry.family == word]
    if not family:
        raise TokenCrateError(f"unknown command: {word} (run: bash bin/tokencrate help)")
    subcommand = BY_NAME.get(" ".join(argv[:2]))
    if subcommand is not None and not subcommand.selector:
        return subcommand, argv[2:]
    base = BY_NAME.get(word)
    if base is None:
        raise TokenCrateError(f"usage: bin/tokencrate {word} " + " | ".join(entry.name.split()[1] for entry in family))
    arguments = argv[1:]
    for mode in family:
        if mode.selector and mode.selector in arguments:
            return mode, arguments
    return base, arguments


def parse(command: Command, arguments: list[str]) -> tuple[Options, list[str]]:
    """The flags of `command` with their values (True for a switch, the rest
    of the line for `--`, a list for a repeatable flag) and its positional
    arguments. Another repeated flag is refused rather than resolved to one
    occurrence, so a typo in either stays visible."""
    options: Options = {}
    names: list[str] = []
    least, most = command.arguments
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--" and "--" in command.flags:
            options["--"] = arguments[index + 1 :]
            break
        if argument in ("--help", "-h") and argument not in command.flags:
            raise CommandHelp(command)
        if not argument.startswith("--"):
            if most == 0:
                raise TokenCrateError(f"unexpected argument for {command.name}: {argument}")
            names.append(argument)
            index += 1
            continue
        flag = command.flags.get(argument)
        if flag is None:
            raise TokenCrateError(refusal(command, argument))
        if argument in options and not flag.repeatable:
            raise TokenCrateError(f"{argument} may be given once with {command.name}")
        bare = flag.optional and (
            len(names) < least or index + 1 >= len(arguments) or arguments[index + 1].startswith("-")
        )
        if not flag.what or bare:
            options[argument] = True
            index += 1
            continue
        if index + 1 >= len(arguments) or not flag.valid(arguments[index + 1]):
            raise TokenCrateError(f"{argument} requires {flag.what}")
        if flag.repeatable:
            options.setdefault(argument, []).append(arguments[index + 1])
        else:
            options[argument] = arguments[index + 1]
        index += 2
    if len(names) < least or (most is not None and len(names) > most):
        raise usage_error(command.name)
    return options, names


# -- Shared steps --------------------------------------------------------------


def print_catalog(catalog: dict) -> None:
    """One line per manifest with its description."""
    for name, entry in catalog.items():
        print(f"{name} - {entry.description}")


def run_weights(settings: env.Settings, action: str, names: list[str], verify: bool = False) -> int:
    catalog = models.catalog(settings.config_dir)
    selected = select_entries(catalog, names, "weights")
    weights_dir = runtime.weights_directory(settings)
    if action == "status":
        return models.status(selected, weights_dir, verify=verify)
    with models.model_download_lock(weights_dir):
        models.fetch(selected, weights_dir, settings.hf_token)
    return 0


def save_report(settings: env.Settings, kind: str, text: str) -> Path:
    reports = settings.root / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    path = reports / f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}.md"
    path.write_text(text, encoding="utf-8")
    return path


def require_model_server(settings: env.Settings, command: str, remedy: str = "set LLM_MODEL_SERVER=true") -> None:
    """A command that needs the local model server refuses without one."""
    if not settings.model_server:
        raise TokenCrateError(f"{command} needs the local model server, and {session.NO_MODEL_SERVER}; {remedy}")


def require_cloud(settings: env.Settings, command: str, options: Options) -> None:
    """Without the local model server a pi start has only the cloud models."""
    if not settings.model_server and "--cloud" not in options:
        raise TokenCrateError(
            f"{session.NO_MODEL_SERVER}, so {command} has no local model; add --cloud and the provider's "
            "allowlist (--cloud anthropic) for the cloud providers keyed in LLM_CLOUD_KEYS_FILE"
        )


def egress_value(options: Options) -> str:
    """`--egress` and a valued `--cloud`, joined: the start reaches the
    union (`allowlists.resolve`)."""
    cloud = options.get("--cloud")
    return ",".join(value for value in (options.get("--egress"), cloud) if isinstance(value, str))


def run_probe(context: Context, kind: str, selected: list[str], options: Options) -> int:
    settings = context.settings
    require_model_server(settings, kind)
    engine = engines.detect(settings)
    configuration = context.configuration
    # The profile is judged before the stack is asked for, so a name that does
    # not exist is that message and not "the model server is not running".
    selected = selected or [session.chosen_profile(settings, "")]
    for name in selected:
        configuration.require(name)
    if engine.running("llama") is None:
        raise TokenCrateError(runtime.LLAMA_NOT_RUNNING)
    url = settings.service_url
    if kind == "smoke":
        profile = selected[0]
        found = configuration.find(profile)
        efforts = found.reasoning_efforts if found else []
        patched = bool(found and configuration.weights_catalog[found.weights].chat_template_file)
        results = probe.smoke(url, profile, basic="--basic" in options, efforts=efforts, patched_template=patched)
        text, status = probe.smoke_report(profile, url, results, probe.server_facts(url, profile))
        rows = None
    else:
        rows = probe.bench(url, selected, int(options.get("--iterations", 3)), "--long" in options)
        text, status = probe.bench_report(url, rows), 0
    print(text, end="")
    path = save_report(settings, kind, text)
    print(f"Saved {kind} report to {path}")
    if rows is not None:
        # The same stem as the Markdown report, so the pair stays together.
        samples = path.with_suffix(".json")
        samples.write_text(probe.bench_json(url, rows), encoding="utf-8")
        print(f"Saved bench samples to {samples}")
    if status != 0:
        warn(f"the {kind} run failed with status {status}")
    return status


def run_doctor(context: Context, profile: str, facts: doctor.HostFacts | None = None) -> int:
    """The host checks, with the named profile's requirements when one is
    named; the configuration is read only then, so a broken profile or weights
    manifest does not stop the host checks."""
    settings = context.settings
    if not settings.model_server and profile:
        raise TokenCrateError(session.PROFILE_NEEDS_MODEL_SERVER)
    profile = (profile or settings.default_profile or None) if settings.model_server else None
    vram = ram = wait = None
    if profile:
        configuration = context.configuration
        found = configuration.find(profile)
        if found is None:
            # The host checks are worth more than the profile requirements.
            warn(f"unknown profile {profile}, so its host requirements were not checked")
            profile = None
        else:
            vram = found.requires.get("vram_gib")
            ram = found.requires.get("ram_gib")
            wait = configuration.wait(profile) or None
    return doctor.run(
        settings,
        min_driver_major=int(context.pinned["CUDA_MIN_DRIVER_MAJOR"]),
        profile=profile,
        required_vram_gib=vram,
        required_ram_gib=ram,
        build_wait=wait,
        facts=facts,
    )


def apply_stack(context: Context, options: Options) -> Options:
    """The options with `--stack` expanded to the `--features`,
    `--skill-sets`, and `--skills` it stands for. Combined with any of
    them it is refused, so neither the stack nor a flag is dropped
    silently."""
    if "--stack" not in options:
        return options
    given = [flag for flag in ("--features", "--skills", "--skill-sets") if flag in options]
    if given:
        raise TokenCrateError(
            f"--stack cannot be combined with {', '.join(given)}: the stack names the features and skills"
        )
    return {**options, **stacks.expand(context.settings, options["--stack"])}


def stats_filter(options: Options) -> stats.Filter:
    """The cutoff is resolved once, so a served page shows what it says."""
    since = stats.since_cutoff(options["--since"]) if "--since" in options else None
    return stats.Filter(since=since)


# -- Handlers ------------------------------------------------------------------


def cmd_init(context: Context, _options: Options, _names: list[str]) -> None:
    runtime.init_project(context.settings)


def cmd_doctor(context: Context, options: Options, _names: list[str]) -> int:
    return run_doctor(context, options.get("--profile", ""))


def cmd_up(context: Context, options: Options, _names: list[str]) -> None:
    settings = context.settings
    require_model_server(settings, "up", "agents start without it: bash bin/tokencrate agent pi --cloud anthropic")
    weights_catalog = parse_list(options.get("--weights", ""), "weights")
    if "all" in weights_catalog:
        raise TokenCrateError("name the weights of up individually; all is available through weights fetch")
    if weights_catalog:
        select_entries(models.catalog(settings.config_dir), weights_catalog, "weights")
    # The host checks run before the download, so the check that matters
    # most (the card against the profile) cannot be skipped by starting; the
    # engine they probed is the one the stack starts on.
    facts = doctor.gather(settings)
    if run_doctor(context, "", facts) != 0:
        raise TokenCrateError("fix the [fail] lines above before starting (bash bin/tokencrate doctor repeats them)")
    loaded = context.configuration
    # A default profile that does not exist, or that the pinned build
    # cannot load, must fail before a download.
    if settings.default_profile:
        loaded.require(settings.default_profile)
    runtime.prepare_host_directories(settings)
    engine = engines.detect(settings, selection=facts.selection)
    # No proxy with a route out outlives its session.
    stale.sweep(engine)
    if weights_catalog:
        # So must weights the start needs and nobody named.
        runtime.render_for_start(settings, loaded, tuple(weights_catalog))
        run_weights(settings, "fetch", weights_catalog)
    runtime.start_stack(settings, engine, loaded, int(options.get("--timeout", 600)))


def cmd_down(context: Context, _options: Options, _names: list[str]) -> None:
    runtime.stop_stack(engines.detect(context.settings))


def cmd_status(context: Context, _options: Options, _names: list[str]) -> None:
    engine = engines.detect(context.settings)
    if old := legacy.problem(engine):
        warn(old)
    runtime.print_containers(context.settings, engine)
    uis.print_status(engine)
    publish.print_status(engine)
    runtime.print_models(context.settings, engine)


def cmd_logs(context: Context, _options: Options, _names: list[str]) -> int:
    require_model_server(context.settings, "logs", "browser UIs have ui logs")
    engine = engines.detect(context.settings)
    llama = engine.container("llama")
    if llama is None:
        raise TokenCrateError("the model server has no container (run: bash bin/tokencrate up)")
    return engine.command("logs", "--follow", llama["Id"], check=False).returncode


def cmd_smoke(context: Context, options: Options, _names: list[str]) -> int:
    return run_probe(context, "smoke", [options["--profile"]] if "--profile" in options else [], options)


def cmd_agent_check(context: Context, options: Options, _names: list[str]) -> int:
    ports = publish.parse(options.get("--publish", []))
    options = apply_stack(context, options)
    return agents.agent_check(
        context.settings,
        engines.detect(context.settings),
        context.configuration,
        options.get("--profile", ""),
        feature_names=options.get("--features"),
        egress=options.get("--egress", ""),
        skill_request=skill_request(options),
        ui_name=options.get("--ui", ""),
        ports=ports,
    )


def cmd_bench(context: Context, options: Options, _names: list[str]) -> int:
    return run_probe(context, "bench", parse_list(options.get("--profiles", ""), "profile", PROFILE_NAME_RE), options)


def cmd_stats(context: Context, options: Options, _names: list[str]) -> None:
    # Reads the retained transcripts on the host; no engine, stack, or
    # profile is needed, so the report works with everything down.
    settings = context.settings
    selection = stats_filter(options)
    sessions = stats.read_sessions(settings.agents_dir, selection)
    slots = profiles.rendered_slots(settings.build_dir)
    text = stats.report(sessions, selection, slots)
    print(text, end="")
    path = save_report(settings, "stats", text)
    print(f"Saved stats report to {path}")
    page = path.with_suffix(".html")
    since = selection.since.timestamp() if selection.since else None
    egress = egresslog.read_logs(settings.agents_dir, since)
    page.write_text(statspage.html(sessions, selection=selection, slots=slots, egress=egress), encoding="utf-8")
    print(f"Saved stats page to {page}")


def cmd_stats_serve(context: Context, options: Options, _names: list[str]) -> int:
    port = int(options.get("--port", statsserver.SERVE_PORT))
    return statsserver.serve(context.settings, port, stats_filter(options))


def cmd_transcripts(context: Context, options: Options, _names: list[str]) -> int:
    # Like stats, reads the retained transcripts on the host: no engine or stack.
    project = Path(os.path.realpath(options["--dir"])) if "--dir" in options else None
    since = stats.since_cutoff(options["--since"]).timestamp() if "--since" in options else None
    selection = transcriptlog.Selection(context.settings.agents_dir, project, since)
    if "--follow" in options:
        warn(f"following {selection.describe()}; Ctrl-C stops")
        return transcriptlog.follow(selection, sys.stdout)
    transcriptlog.show(selection, sys.stdout)
    return 0


def cmd_agent(context: Context, options: Options, names: list[str]) -> int:
    [agent] = names
    ports = publish.parse(options.get("--publish", []))
    if agent not in agenthome.AGENTS:
        raise TokenCrateError(f"unknown agent: {agent} (the agent is pi)")
    options = apply_stack(context, options)
    settings = context.settings
    require_cloud(settings, "agent pi", options)
    return agents.run_agent(
        settings,
        engines.detect(settings),
        context.configuration,
        agent,
        profile=options.get("--profile", ""),
        project_dir=options.get("--dir") or os.getcwd(),
        egress=egress_value(options),
        arguments=options.get("--", []),
        feature_names=options.get("--features"),
        cloud="--cloud" in options,
        memory=options.get("--memory", ""),
        skill_request=skill_request(options),
        ports=ports,
    )


def cmd_features_list(context: Context, _options: Options, _names: list[str]) -> None:
    settings = context.settings
    for name, entry in features.catalog(settings.root).items():
        brings = "; ".join(
            f"{key} {', '.join(values)}"
            for key, values in (("requires", entry.requires), ("skills", entry.skills))
            if values
        )
        print(f"{name} - {entry.description}" + (f" [{brings}]" if brings else ""))
    selected = settings.get("LLM_FEATURES") or "none"
    print(
        f"Selected by LLM_FEATURES ({selected}), or --features or a stack for one start; "
        "private features go below local/features."
    )


def cmd_allowlists_list(context: Context, _options: Options, _names: list[str]) -> None:
    for name, entry in allowlists.catalog(context.settings.root).items():
        private = " [local]" if entry.origin == "local" else ""
        deny = f"; deny {', '.join(entry.deny)}" if entry.deny else ""
        keys = f"; --cloud keys {', '.join(entry.keys)}" if entry.keys else ""
        print(f"{name}{private} [{entry.kind}] - {entry.description}: {', '.join(entry.hosts)}{deny}{keys}")
    print(
        "Named by --egress or --cloud for one start, with features (their egress key) and hosts; "
        "private allowlists go below local/allowlists."
    )


def cmd_allowlists_learn(context: Context, options: Options, names: list[str]) -> None:
    # Reads the proxy logs on the host, like stats: no engine or stack.
    settings = context.settings
    project = Path(os.path.realpath(options.get("--dir") or os.getcwd()))
    since = stats.since_cutoff(options["--since"]).timestamp() if "--since" in options else None
    learned = allowlists.learn(settings.root, settings.agents_dir, project, names[0], since, "--replace" in options)
    entry = learned.entry
    print(f"Read {', '.join(str(log) for log in learned.logs)}.")
    if since is None and learned.logs[0].name.startswith("ui-"):
        print("A browser UI appends to one log, so this holds every earlier start of it too; --since limits it.")
    if learned.skipped:
        warn(f"{learned.skipped} line(s) of the log are not the proxy's format and were skipped")
    print(
        f"Wrote {learned.path}: {len(entry.hosts)} host(s), class {entry.kind} "
        f"({allowlists.CLASSES[entry.kind]}); its comments name the hosts it left out."
    )
    print(
        "Review it before you use it: remove every host the session should not reach, and set a narrower class "
        f"only when it holds for every host. Then start with --egress {entry.name}."
    )


def cmd_ui_list(context: Context, _options: Options, _names: list[str]) -> None:
    uis.print_catalog(context.settings)


def cmd_ui(context: Context, options: Options, names: list[str]) -> int:
    ports = publish.parse(options.get("--publish", []))
    settings = context.settings
    require_cloud(settings, f"ui {names[0]}", options)
    options = apply_stack(context, options)
    return uis.start(
        settings,
        engines.detect(settings),
        context.configuration,
        names[0],
        options.get("--profile", ""),
        options.get("--dir") or os.getcwd(),
        options.get("--features"),
        options.get("--port", ""),
        egress_value(options),
        "--cloud" in options,
        skill_request(options),
        ports,
    )


def cmd_ui_action(action: str, context: Context, _options: Options, names: list[str]) -> int:
    engine = engines.detect(context.settings)
    name = names[0] if names else ""
    return uis.stop(engine, name) if action == "stop" else uis.logs(engine, name)


def cmd_display_view(context: Context, options: Options, _names: list[str]) -> int:
    return display.serve(
        engines.detect(context.settings),
        options.get("--container", ""),
        options.get("--display", "").lstrip(":"),
        int(options.get("--port", display.VIEW_PORT)),
    )


def cmd_weights_list(context: Context, _options: Options, _names: list[str]) -> None:
    print_catalog(models.catalog(context.settings.config_dir))
    print("Download with weights fetch <name>; files go below LLM_WEIGHTS_DIR.")


def cmd_weights(action: str, context: Context, options: Options, names: list[str]) -> int:
    status = run_weights(context.settings, action, names, verify="--verify" in options)
    if action == "fetch":
        print("Start the model server with them: bash bin/tokencrate up")
    return status


def cmd_weights_draft(context: Context, _options: Options, names: list[str]) -> None:
    sys.stdout.write(models.draft(names[0], context.settings.hf_token))


def cmd_profiles_list(context: Context, _options: Options, _names: list[str]) -> None:
    loaded = context.configuration
    for profile in loaded.profiles:
        wait = loaded.wait(profile.name)
        marks = profile.requirement_text() + (f"; {wait}" if wait else "")
        print(f"{profile.name} [{profile.weights}] {marks} - {profile.description}")
    default = context.settings.default_profile or "unset"
    print(f"Selected by LLM_DEFAULT_PROFILE ({default}) or --profile; a waiting profile cannot be loaded yet.")


def cmd_profiles_check(context: Context, _options: Options, _names: list[str]) -> None:
    profiles.validate(context.configuration, default_profile=context.settings.default_profile)


def skill_request(options: Options) -> session.SkillRequest:
    return session.SkillRequest(options.get("--skills"), options.get("--skill-sets"))


def selected_skills_line(settings: env.Settings) -> str:
    return (
        f"Selected by LLM_SKILLS ({settings.get('LLM_SKILLS') or 'none'}) and LLM_SKILL_SETS "
        f"({settings.get('LLM_SKILL_SETS') or 'none'}), or --skills and --skill-sets or a stack for one start, "
        "plus the skills of the selected features."
    )


def cmd_skills_list(context: Context, _options: Options, _names: list[str]) -> None:
    """Every source with its skills and their fetched state, without the
    network, then the private skills."""
    settings = context.settings
    for source in skills.catalog(settings.config_dir).values():
        print(f"{source.name} - {source.description} ({source.commit[:12]})")
        for skill in source.skills:
            current = skills.state(settings.skills_dir, skill)
            shown = {"different-digest": "not at its pin", "missing": "not fetched"}.get(current, current)
            needs = f"; requires {', '.join(skill.requires)}" if skill.requires else ""
            print(f"  {skill.name} [{shown}{needs}]")
    private = skills.local_skills(settings.local_skills_dir)
    print(f"{skills.LOCAL} - private skills below {settings.local_skills_dir}: {', '.join(private) or 'none'}")
    print(selected_skills_line(settings))


def cmd_skill_sources(action: str, context: Context, _options: Options, names: list[str]) -> int:
    settings = context.settings
    skills_dir = settings.skills_dir
    if not skills_dir.is_dir():
        raise TokenCrateError(f"skills directory does not exist: {skills_dir} (run: bash bin/tokencrate init)")
    selected = select_entries(skills.catalog(settings.config_dir), names, "skill source")
    return skills.fetch(selected, skills_dir.resolve(), verify_only=action == "status")


def cmd_skill_sets_list(context: Context, _options: Options, _names: list[str]) -> None:
    settings = context.settings
    for name, entry in skills.skill_sets(settings.root).items():
        private = " [local]" if entry.origin == "local" else ""
        print(f"{name}{private} - {entry.description}: {', '.join(entry.skills)}")
    print(f"{selected_skills_line(settings)} Private skill sets go below local/skill-sets.")


def cmd_stacks_list(context: Context, _options: Options, _names: list[str]) -> None:
    for name, entry in stacks.stacks(context.settings.root).items():
        private = " [local]" if entry.origin == "local" else ""
        parts = (("features", entry.features), ("skill sets", entry.skill_sets), ("skills", entry.skills))
        members = "; ".join(f"{label} {', '.join(values)}" for label, values in parts if values)
        print(f"{name}{private} - {entry.description}: {members}")
    print(
        "Selected by --stack for one pi start, in place of --features, --skill-sets, and --skills. "
        "Private stacks go below local/stacks."
    )


def cmd_pins(context: Context, _options: Options, _names: list[str]) -> None:
    # Through the validating loader, so a bad edit is a refusal.
    sys.stdout.write("".join(f"{key}={value}\n" for key, value in context.pinned.items()))


def cmd_pins_check(context: Context, _options: Options, names: list[str]) -> None:
    component = names[0] if names else "all"
    # Only the llama.cpp build gate reads the manifests, so a broken one
    # must not break `pins check pi`.
    waits = (
        profiles.weights_waits(models.catalog(context.settings.config_dir), env.pinned_llama_build(context.pinned))
        if component in ("all", "llama-cpp")
        else ()
    )
    try:
        sys.stdout.write(checkpins.check(component, context.pinned, waits=waits))
    except checkpins.LookupsFailed as failure:
        sys.stdout.write(failure.report)
        raise


# -- The table -----------------------------------------------------------------

COMMANDS = (
    Command("init", "", "Create .env and the host storage directories.", {}, cmd_init),
    Command(
        "doctor",
        "[--profile id]",
        "Check the host (engine, device, memory, directories, port) before starting.",
        {"--profile": PROFILE},
        cmd_doctor,
    ),
    Command(
        "up",
        "[--weights names] [--timeout seconds]",
        "Check the host, download the named weights, build the image if needed, and start the model server.",
        {"--weights": WEIGHTS, "--timeout": POSITIVE},
        cmd_up,
    ),
    Command(
        "down",
        "",
        "Stop and remove the model server, every session and browser UI, and their volumes and networks.",
        {},
        cmd_down,
    ),
    Command(
        "status",
        "",
        "Show the containers, browser UIs, published ports, and the load state of each profile.",
        {},
        cmd_status,
    ),
    Command("logs", "", "Follow the logs of the model server.", {}, cmd_logs),
    Command(
        "smoke",
        "[--profile id] [--basic]",
        "Run API probes against the running model server and save a report "
        "(--basic skips the checks that need a capable model).",
        {"--profile": PROFILE, "--basic": SWITCH},
        cmd_smoke,
    ),
    Command(
        "smoke --agent",
        "pi [--profile id] [--stack name] [--features names] [--ui name] "
        "[--skills names] [--skill-sets names] [--egress report|<allowlists,features,hosts>] "
        "[--publish ports]",
        "Prove from inside a session's container what it reaches: only the model, or with --egress also the hosts "
        "it names; --publish also proves the host reaches those ports on 127.0.0.1 alone.",
        {
            "--agent": AGENT,
            "--profile": PROFILE,
            "--stack": STACK,
            "--features": FEATURES,
            "--ui": UI,
            "--skills": SKILLS,
            "--skill-sets": SKILL_SETS,
            "--egress": EGRESS,
            "--publish": PUBLISH,
        },
        cmd_agent_check,
    ),
    Command(
        "bench",
        "[--profiles ids] [--iterations n] [--long]",
        "Measure prompt-processing and generation speed per profile and save a report.",
        {"--profiles": PROFILES, "--iterations": POSITIVE, "--long": SWITCH},
        cmd_bench,
    ),
    Command(
        "stats",
        "[--since when]",
        "Summarize token usage and context sizes from the saved session transcripts and save a report.",
        {"--since": SINCE},
        cmd_stats,
    ),
    Command(
        "stats --serve",
        "[--port port] [--since when]",
        "Serve the stats page on loopback and re-read the transcripts on each refresh (Ctrl-C stops it).",
        {"--serve": SWITCH, "--port": PORT, "--since": SINCE},
        cmd_stats_serve,
    ),
    Command(
        "transcripts",
        "[--dir path] [--since when] [--follow]",
        "Print the saved session transcripts, one line per prompt, answer, tool call, and failure; "
        "--follow keeps printing what the sessions write (Ctrl-C stops it).",
        {"--dir": DIRECTORY, "--since": SINCE, "--follow": SWITCH},
        cmd_transcripts,
    ),
    Command(
        "agent",
        "pi [--profile id] [--stack name] [--features names] [--skills names] [--skill-sets names] "
        "[--dir path] [--egress report|<allowlists,features,hosts>] "
        "[--cloud [report|<allowlists,features,hosts>]] [--memory project|global] "
        "[--publish ports] [-- args]",
        "Open pi in the current (or named) project directory; --egress names the hosts it reaches; "
        "--cloud does too, and gives it the keys of LLM_CLOUD_KEYS_FILE that those allowlists name; "
        "--memory keeps the memory feature's store for the project or for all projects; "
        "--publish publishes ports of the session on 127.0.0.1; "
        "-- passes the rest to pi (-- --continue reopens the last session of the project).",
        {
            "--profile": PROFILE,
            "--stack": STACK,
            "--features": FEATURES,
            "--skills": SKILLS,
            "--skill-sets": SKILL_SETS,
            "--dir": DIRECTORY,
            "--egress": EGRESS,
            "--cloud": CLOUD,
            "--memory": MEMORY,
            "--publish": PUBLISH,
            "--": SWITCH,
        },
        cmd_agent,
        arguments=(1, 1),
    ),
    Command("features list", "", "List the features that can be built into the pi image.", {}, cmd_features_list),
    Command(
        "allowlists list",
        "",
        "List the allowlists --egress and --cloud name, with their hosts and class.",
        {},
        cmd_allowlists_list,
    ),
    Command(
        "allowlists learn",
        "<name> [--dir path] [--since when] [--replace]",
        "Write local/allowlists/<name>.toml from the hosts a session in the current (or named) project reached, "
        "read from its proxy log (the newest, or every log since a time); --replace overwrites a private list.",
        {"--dir": DIRECTORY, "--since": SINCE, "--replace": SWITCH},
        cmd_allowlists_learn,
        arguments=(1, 1),
    ),
    Command(
        "ui",
        "<name> [--profile id] [--stack name] [--features names] [--skills names] [--skill-sets names] [--dir path] "
        "[--port port] [--egress report|<allowlists,features,hosts>] "
        "[--cloud [report|<allowlists,features,hosts>]] [--publish ports]",
        "Start a browser UI for pi in the background; --egress, --cloud, and --publish work as for agent.",
        {
            "--profile": PROFILE,
            "--stack": STACK,
            "--features": FEATURES,
            "--skills": SKILLS,
            "--skill-sets": SKILL_SETS,
            "--dir": DIRECTORY,
            "--port": PORT,
            "--egress": EGRESS,
            "--cloud": CLOUD,
            "--publish": PUBLISH,
        },
        cmd_ui,
        arguments=(1, 1),
    ),
    Command("ui list", "", "List the browser UIs that ui can start.", {}, cmd_ui_list),
    Command(
        "ui stop",
        "[<name>]",
        "Stop and remove the named UI, or all UIs when none is named.",
        {},
        partial(cmd_ui_action, "stop"),
        arguments=(0, 1),
    ),
    Command(
        "ui logs",
        "[<name>]",
        "Follow the named UI logs; omit the name only when one UI is present.",
        {},
        partial(cmd_ui_action, "logs"),
        arguments=(0, 1),
    ),
    Command(
        "display view",
        "[--container name] [--display :n] [--port port]",
        "Show a session's virtual display to VNC viewers on loopback, view-only (Ctrl-C stops it).",
        {"--container": CONTAINER, "--display": DISPLAY, "--port": PORT},
        cmd_display_view,
    ),
    Command("weights list", "", "List the available pinned weights.", {}, cmd_weights_list),
    Command(
        "weights fetch",
        "<name> [<name> ...] | all",
        "Download and verify the named weights from Hugging Face.",
        {},
        partial(cmd_weights, "fetch"),
        arguments=(1, None),
    ),
    Command(
        "weights status",
        "[--verify] <name> [<name> ...] | all",
        "Verify the selected files already present in the weights directory; --verify re-reads every file.",
        {"--verify": SWITCH},
        partial(cmd_weights, "status"),
        arguments=(1, None),
    ),
    Command(
        "weights draft",
        "hf:<owner>/<repo>:<file.gguf>",
        "Print a weights manifest draft for one Hugging Face file.",
        {},
        cmd_weights_draft,
        arguments=(1, 1),
    ),
    Command("profiles list", "", "List the available profiles and their weights.", {}, cmd_profiles_list),
    Command(
        "profiles check",
        "",
        "Validate every profile and weights manifest; nothing is written.",
        {},
        cmd_profiles_check,
    ),
    Command(
        "skills list",
        "",
        "List the skill sources, their skills and state, and the private skills.",
        {},
        cmd_skills_list,
    ),
    Command(
        "skills fetch",
        "<source> [<source> ...] | all",
        "Fetch every skill of the named sources at its pinned commit.",
        {},
        partial(cmd_skill_sources, "fetch"),
        arguments=(1, None),
    ),
    Command(
        "skills status",
        "<source> [<source> ...] | all",
        "Verify fetched skills against their pinned tree digests.",
        {},
        partial(cmd_skill_sources, "status"),
        arguments=(1, None),
    ),
    Command("skill-sets list", "", "List the skill sets and their skills.", {}, cmd_skill_sets_list),
    Command("stacks list", "", "List the stacks and the features and skills each one selects.", {}, cmd_stacks_list),
    Command("pins", "", "Show the pinned components (pins.env).", {}, cmd_pins),
    Command(
        "pins check",
        "[component|all]",
        "Print the latest eligible upstream pins next to the current ones; nothing is written.",
        {},
        cmd_pins_check,
        arguments=(0, 1),
    ),
)
BY_NAME = {command.name: command for command in COMMANDS}
FAMILIES = {command.family for command in COMMANDS}

USAGE = (
    "TokenCrate - a coding agent on your own model, in a container that keeps it off the rest of your machine"
    "\n\nUsage:\n"
    + "".join(f"  {command.usage}\n      {command.summary}\n" for command in COMMANDS)
    + "\nSet CONTAINER_ENGINE=docker or CONTAINER_ENGINE=podman to override detection.\n"
)


# -- Entry ---------------------------------------------------------------------


def dispatch(argv: list[str]) -> int:
    command, arguments = resolve(argv)
    options, names = parse(command, arguments)
    return command.handler(Context(env.load(PROJECT_ROOT)), options, names) or 0


def install_signal_handlers() -> None:
    """A hang-up or termination ends the wrapper the way an exception does,
    so its `with` and `try` blocks unwind, and `agent` stops the session
    container it started (which the engine's client alone would leave
    running). A disposition of SIG_IGN, which `nohup`
    and `setsid` leave behind, is respected: a backgrounded `up` or
    `weights fetch` keeps running. The first signal ignores both from then
    on, so a second hang-up cannot cut the unwind short and leave a session's
    proxy behind."""

    def raise_exit(signum: int, _frame: object) -> None:
        for each in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(each, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    for signum in (signal.SIGHUP, signal.SIGTERM):
        if signal.getsignal(signum) is not signal.SIG_IGN:
            signal.signal(signum, raise_exit)


def main(argv: list[str]) -> int:
    install_signal_handlers()
    try:
        if not argv or argv[0] in ("help", "--help", "-h"):
            sys.stdout.write(USAGE)
            status = 0
        else:
            try:
                if argv[1:2] in (["--help"], ["-h"]) and argv[0] in FAMILIES:
                    raise CommandHelp(next(entry for entry in COMMANDS if entry.family == argv[0]))
                status = dispatch(argv)
            except CommandHelp as request:
                family = [entry for entry in COMMANDS if entry.family == request.command.family]
                sys.stdout.write("".join(f"  {entry.usage}\n      {entry.summary}\n" for entry in family))
                status = 0
        # A listing fits the pipe buffer, so a reader that is gone is first
        # seen here; left to interpreter shutdown it is an "Exception
        # ignored" line and exit status 120.
        sys.stdout.flush()
        return status
    except TokenCrateError as error:
        warn(str(error))
        return 1
    except BrokenPipeError:
        # Before the OSError clause, of which this is a subclass: a reader
        # that closed the pipe (`| head`) is not a filesystem failure.
        with contextlib.suppress(OSError):
            sys.stdout = io.TextIOWrapper(open(1, "wb", closefd=False))
        return 1
    except OSError as error:
        warn(f"filesystem operation failed: {error}")
        return 1
    except KeyboardInterrupt:
        return 130
