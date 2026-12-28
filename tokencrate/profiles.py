"""Render reviewed profiles and weights into llama.cpp's preset file.

Inputs are the TOML files under config/profiles and config/weights. Outputs
are build/models.ini, the preset file llama-server reads in router mode (a
`[*]` section of shared keys and one section per loadable profile, keyed by
the long flag names without dashes), and pi's model list,
build/agents/pi/models.json, which the wrapper also reads back for the
loadable profiles and their slots; models.ini is output only. The
renderer owns the keys that tie a profile to the
container layout (model paths, chat template, context, slots) and the ones
the router sets for every child (host, port, alias); profiles express
everything else through typed keys.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import TokenCrateError, models, warn
from .agentmodels import AGENT_THINKING_LEVELS, pi_models_json
from .files import write_atomic
from .names import PROFILE_NAME_RE, load_catalog, read_toml
from .names import description as read_description

# The rendered preset file of the router; services/llama/Dockerfile boots it.
CONFIG_FILE_NAME = "models.ini"
# The rendered pi model list; `rendered_model_ids` and `rendered_slots` read it.
PI_MODEL_LIST = Path("agents", "pi", "models.json")
PI_CLOUD_ONLY_LIST = Path("agents", "pi", "models-cloud-only.json")
MODELS_ROOT_IN_CONTAINER = "/models"
CHAT_TEMPLATES_IN_CONTAINER = "/etc/tokencrate/chat-templates"
UI_CONFIG_IN_CONTAINER = "/etc/tokencrate/ui-config.json"
# The [*] section, which every child server inherits: the Jinja template
# engine (tool calls and chat_template_kwargs), the Prometheus counters
# (GET /metrics?model= on the loopback port; smoke checks them, and a
# request for an unloaded profile is expected to load it first), no slots
# endpoint (GET /slots reports each slot's state and may carry the prompt
# in flight; every network the server joins could read it, and nothing
# in TokenCrate does), and the
# UI defaults (the router
# loads the same file for the UI at the root; the UI reads whichever
# /props it fetched last).
SHARED_KEYS = (
    ("jinja", "true"),
    ("metrics", "true"),
    ("no-slots", "true"),
    ("ui-config-file", UI_CONFIG_IN_CONTAINER),
)
# The choices are the values the shipped profiles use or a validation
# record has measured; a value llama-server accepts but no profile has run
# with is added together with the profile that runs it.
FLASH_ATTN_VALUES = ("on", "off", "auto")
CACHE_TYPES = ("f16", "bf16", "q8_0")
SPEC_TYPES = ("none", "draft-mtp")
# The typed [server] keys: integers with their minimum, booleans, choices; the
# effort, list, and table keys (reasoning_effort, reasoning_efforts, extra) are
# validated in read_profile.
# llama-server reads its integers as C ints.
INT_MAX = 2**31 - 1
# And its sampling numbers as C floats.
FLOAT_MAX = 3.4e38
INT_KEYS = {
    "ctx_size": 1024,
    "n_predict": -1,
    "parallel": 1,
    "gpu_layers": 0,
    "spec_draft_n_max": 1,
    "ctx_checkpoints": 0,
    "batch_size": 1,
    "ubatch_size": 1,
    # Expert weights of the first N layers stay in system memory (a MoE
    # model larger than the card); 0 keeps everything on the GPU.
    "n_cpu_moe": 0,
}
# mmproj: whether the profile loads the weights' projector file, which the
# renderer names as it names the model file (default: whether the weights
# have one).
BOOL_KEYS = ("enable_thinking", "thinking_toggle", "mmproj")
CHOICE_KEYS = {
    "flash_attn": FLASH_ATTN_VALUES,
    "cache_type_k": CACHE_TYPES,
    "cache_type_v": CACHE_TYPES,
    "spec_type": SPEC_TYPES,
}
SERVER_KEYS = {*INT_KEYS, *BOOL_KEYS, *CHOICE_KEYS, "reasoning_effort", "reasoning_efforts", "extra"}
# Every profile states these; the renderer has no fallback for them, so a
# profile's file is the only place the value is written.
REQUIRED_SERVER_KEYS = ("ctx_size", "n_predict", "gpu_layers", "flash_attn", "cache_type_k", "cache_type_v")
SAMPLING_KEYS = ("temperature", "top_p", "top_k", "min_p", "presence_penalty")
# The host memory a profile declares: GPU memory always, system memory for
# a profile that keeps expert weights there (n_cpu_moe).
REQUIRES_KEYS = {"vram_gib", "ram_gib"}
# The agents show the description as the model name, and profiles list
# prints it after the name, the weights, and the requirements.
DESCRIPTION_MAX = 120
# The options [server.extra] passes through to the router, by long name:
# what the shipped profiles, the fixtures, and the documentation use. Every
# other option is refused, the typed keys' own spellings included, so a
# profile cannot set one option twice. llama-server also takes options that
# run tools, proxy MCP servers, serve files, or fetch models, and each
# release adds some; a new option is added here after reading its help.
EXTRA_KEYS = ("override-kv", "load-mode", "log-prompts-dir", "verbose")


@dataclass(frozen=True)
class Profile:
    name: str
    description: str
    weights: str
    server: dict
    sampling: dict
    requires: dict
    # [server] mmproj, or its default: the weights have a projector.
    mmproj: bool

    @property
    def parallel(self) -> int:
        return int(self.server.get("parallel", 1))

    @property
    def ctx_size(self) -> int:
        return int(self.server["ctx_size"])

    @property
    def context_per_slot(self) -> int:
        return self.ctx_size // self.parallel

    @property
    def reasoning_efforts(self) -> list[str]:
        return list(self.server.get("reasoning_efforts", []))

    def requirement_text(self) -> str:
        """The `[requires]` table as `profiles list` prints it."""
        parts = []
        if "vram_gib" in self.requires:
            parts.append(f"{self.requires['vram_gib']} GiB GPU memory")
        if "ram_gib" in self.requires:
            parts.append(f"{self.requires['ram_gib']} GiB system memory")
        return "needs " + " and ".join(parts) if parts else "(no [requires])"


@dataclass
class RenderedProfile:
    profile: Profile
    loadable: bool
    missing: list[str] = field(default_factory=list)
    # Why the pinned llama.cpp build cannot load the profile ("" when it can).
    wait: str = ""


def expect_int(table: dict, key: str, context: str, *, minimum: int | None = None) -> int | None:
    if key not in table:
        return None
    value = table[key]
    if not isinstance(value, int) or isinstance(value, bool):
        raise TokenCrateError(f"{context}: {key} must be an integer")
    if minimum is not None and value < minimum:
        raise TokenCrateError(f"{context}: {key} must be at least {minimum}")
    if abs(value) > INT_MAX:
        raise TokenCrateError(f"{context}: {key} must be between -{INT_MAX} and {INT_MAX}")
    return value


def expect_number(table: dict, key: str, context: str) -> float | None:
    if key not in table:
        return None
    value = table[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not abs(value) <= FLOAT_MAX:
        raise TokenCrateError(f"{context}: {key} must be a number")
    return value


def read_profile(path: Path, weights_catalog: dict) -> Profile:
    name = path.stem
    if not PROFILE_NAME_RE.fullmatch(name):
        raise TokenCrateError(f"unsafe profile filename: {path.name} (use lowercase letters, digits, dots, and dashes)")
    context = f"profile {name}"
    document = read_toml(path, {"schema", "description", "weights", "server", "sampling", "requires"}, context)
    description = read_description(document, context)
    if len(description) > DESCRIPTION_MAX:
        raise TokenCrateError(
            f"{context}: description must be at most {DESCRIPTION_MAX} characters "
            "(the agents show it as the model name); the profile comments take the rest"
        )
    weights = document.get("weights")
    if not isinstance(weights, str) or weights not in weights_catalog:
        raise TokenCrateError(f"{context}: weights must name a file under config/weights (got {weights!r})")
    server = document.get("server", {})
    sampling = document.get("sampling", {})
    requires = document.get("requires", {})
    for table, allowed, label in (
        (server, SERVER_KEYS, "server"),
        (sampling, SAMPLING_KEYS, "sampling"),
        (requires, REQUIRES_KEYS, "requires"),
    ):
        if not isinstance(table, dict):
            raise TokenCrateError(f"{context}: [{label}] must be a table")
        unknown = set(table) - set(allowed)
        if unknown:
            raise TokenCrateError(f"{context}: unknown [{label}] key(s): {', '.join(sorted(unknown))}")

    for key, minimum in INT_KEYS.items():
        expect_int(server, key, context, minimum=minimum)
    for key in BOOL_KEYS:
        if key in server and not isinstance(server[key], bool):
            raise TokenCrateError(f"{context}: {key} must be true or false")
    for key, choices in CHOICE_KEYS.items():
        if key in server and server[key] not in choices:
            raise TokenCrateError(f"{context}: {key} must be one of {', '.join(choices)}")
    for key in REQUIRED_SERVER_KEYS:
        if key not in server:
            raise TokenCrateError(f"{context}: [server] {key} is required")
    # n_predict = 0 would pass the -1 minimum, cap the server at nothing,
    # and still advertise the 8192 fallback to the agents.
    if server["n_predict"] == 0:
        raise TokenCrateError(f"{context}: n_predict must be -1 (unlimited) or a positive integer")
    if server["ctx_size"] % server.get("parallel", 1) != 0:
        raise TokenCrateError(f"{context}: ctx_size must be divisible by parallel")
    efforts = server.get("reasoning_efforts", [])
    if not isinstance(efforts, list) or any(not isinstance(item, str) for item in efforts):
        raise TokenCrateError(f"{context}: reasoning_efforts must be a list of strings")
    if len(set(efforts)) != len(efforts):
        raise TokenCrateError(f"{context}: reasoning_efforts must not repeat values")
    unknown = [item for item in efforts if item not in AGENT_THINKING_LEVELS[1:]]
    if unknown:
        raise TokenCrateError(
            f"{context}: reasoning_efforts must use the agent thinking level names "
            f"({', '.join(AGENT_THINKING_LEVELS[1:])}); unknown: {', '.join(unknown)}"
        )
    # The default goes into chat-template-kwargs for every request that
    # names no effort (the chat UI, curl), so a level outside the declared
    # ones would make the template raise on exactly those requests.
    effort = server.get("reasoning_effort")
    if efforts and effort is None:
        raise TokenCrateError(f"{context}: reasoning_efforts needs a default reasoning_effort")
    if effort is not None and effort not in efforts:
        raise TokenCrateError(
            f"{context}: reasoning_effort must be one of reasoning_efforts ({', '.join(efforts) or 'none declared'})"
        )
    extra = server.get("extra", {})
    if not isinstance(extra, dict):
        raise TokenCrateError(f"{context}: [server.extra] must be a table of llama-server options")
    for key, value in extra.items():
        if key not in EXTRA_KEYS:
            raise TokenCrateError(f"{context}: [server.extra] cannot set {key}; it takes only {', '.join(EXTRA_KEYS)}")
        if not isinstance(value, (str, int, float, bool)):
            raise TokenCrateError(f"{context}: [server.extra] {key} must be a string, number, or boolean")
    for key in SAMPLING_KEYS:
        expect_number(sampling, key, context)
    if isinstance(sampling.get("top_k"), float) and sampling["top_k"].is_integer():
        sampling["top_k"] = int(sampling["top_k"])
    expect_int(sampling, "top_k", context)
    expect_int(requires, "vram_gib", context, minimum=1)
    expect_int(requires, "ram_gib", context, minimum=1)

    # MTP drafting works with several slots only when each slot keeps its
    # own KV cache; with one unified cache every request fails. llama-server
    # turns the unified cache on only for an automatic slot count, and the
    # renderer always writes `parallel`, so no profile can reach it.
    if server.get("spec_type", "none") == "draft-mtp" and not weights_catalog[weights].mtp:
        raise TokenCrateError(f"{context}: draft-mtp needs weights with mtp = true")
    if (server.get("spec_type", "none") != "none") and "spec_draft_n_max" not in server:
        raise TokenCrateError(f"{context}: a spec_type other than none needs spec_draft_n_max")
    has_projector = weights_catalog[weights].mmproj is not None
    if server.get("mmproj") and not has_projector:
        raise TokenCrateError(f'{context}: mmproj needs weights with a file of role = "mmproj"')
    if server.get("cache_type_v") not in (None, "f16", "bf16") and server.get("flash_attn") == "off":
        raise TokenCrateError(f"{context}: a quantized cache_type_v needs flash_attn on or auto")
    return Profile(name, description, weights, server, sampling, requires, server.get("mmproj", has_projector))


def load_profiles(profiles_dir: Path, weights_catalog: dict) -> list[Profile]:
    """Every profile under profiles_dir, in profile-name order."""
    return list(load_catalog(profiles_dir, lambda path: read_profile(path, weights_catalog), "profile").values())


def model_path(destination: str) -> str:
    return f"{MODELS_ROOT_IN_CONTAINER}/{destination}"


def template_kwargs(profile: Profile) -> dict:
    kwargs: dict = {}
    if profile.server.get("enable_thinking") is False:
        kwargs["enable_thinking"] = False
    if profile.server.get("reasoning_effort") is not None:
        kwargs["reasoning_effort"] = profile.server["reasoning_effort"]
    return kwargs


def ini_line(key: str, value: object) -> str:
    """One `key = value` line of models.ini, the router's preset file. The
    router reads a value up to the first `;` or `#` (the rest is a comment)
    and one line at a time, so those characters are refused rather than
    silently truncated."""
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    if not text or any(character in text for character in ";#\n\r"):
        raise TokenCrateError(
            f"{key} = {text!r} cannot be written to models.ini (empty, or contains ; # or a line break)"
        )
    return f"{key} = {text}"


def profile_section(profile: Profile, weights, *, startup: bool) -> list[str]:
    """The INI section of one profile: the model and its template first, the
    typed [server] keys, the sampling keys, then [server.extra], which
    read_profile keeps free of the typed keys' spellings."""
    server = profile.server
    pairs: list[tuple[str, object]] = [("model", model_path(weights.main.destination))]
    if weights.chat_template_file:
        pairs.append(("chat-template-file", f"{CHAT_TEMPLATES_IN_CONTAINER}/{weights.chat_template_file}"))
    if profile.mmproj:
        pairs.append(("mmproj", model_path(weights.mmproj.destination)))
    if startup:
        pairs.append(("load-on-startup", True))
    pairs += [
        ("ctx-size", profile.ctx_size),
        ("n-predict", server["n_predict"]),
        ("parallel", profile.parallel),
        ("gpu-layers", server["gpu_layers"]),
        ("flash-attn", server["flash_attn"]),
        ("cache-type-k", server["cache_type_k"]),
        ("cache-type-v", server["cache_type_v"]),
    ]
    spec_type = server.get("spec_type", "none")
    if spec_type != "none":
        pairs += [("spec-type", spec_type), ("spec-draft-n-max", server["spec_draft_n_max"])]
    for key in ("ctx_checkpoints", "batch_size", "ubatch_size"):
        if key in server:
            pairs.append((key.replace("_", "-"), server[key]))
    if server.get("n_cpu_moe", 0) > 0:
        pairs.append(("n-cpu-moe", server["n_cpu_moe"]))
    kwargs = template_kwargs(profile)
    if kwargs:
        pairs.append(("chat-template-kwargs", json.dumps(kwargs, separators=(",", ":"))))
    # llama-server's --fit would shrink the context or move layers off the
    # card to fit the free memory; a profile states its memory in [requires]
    # and gets what it declares.
    pairs.append(("fit", "off"))
    pairs += [(key.replace("_", "-"), profile.sampling[key]) for key in SAMPLING_KEYS if key in profile.sampling]
    pairs += list(server.get("extra", {}).items())
    return [f"[{profile.name}]", *(ini_line(key, value) for key, value in pairs)]


def build_wait(weights, pinned_build: int) -> str:
    """The reason the pinned llama.cpp build cannot load the weights, as the
    profile lines print it, or "" when it can: weights may require a build the
    pin has not reached, or one that no release carries yet."""
    required = weights.llama_build
    if not required:
        return ""
    if required == models.UNRELEASED_BUILD:
        return f"waits for an unreleased llama.cpp build (pinned: b{pinned_build})"
    if int(required[1:]) <= pinned_build:
        return ""
    return f"waits for llama.cpp build {required} (pinned: b{pinned_build})"


def weights_waits(weights_catalog: dict, pinned_build: int) -> tuple[str, ...]:
    """One line for each weights entry that waits for a newer llama.cpp build, for pins check."""
    return tuple(
        f"weights {weights.name} {wait}"
        for weights in weights_catalog.values()
        if (wait := build_wait(weights, pinned_build))
    )


@dataclass(frozen=True)
class Configuration:
    """The weights, the profiles, and the build that pins.env pins, read
    once for the command that acts on them. Every question of the form
    "which profile is this, and can the pinned build load it" is answered
    from here, so no caller re-reads config_dir or pins.env to ask it."""

    weights_catalog: dict
    profiles: tuple[Profile, ...]
    pinned_build: int

    def find(self, name: str) -> Profile | None:
        return next((profile for profile in self.profiles if profile.name == name), None)

    def wait(self, name: str) -> str:
        """build_wait for the named profile's weights; "" for an unknown
        name. For a listing or a report; a command about to use the profile
        calls `require`."""
        found = self.find(name)
        return build_wait(self.weights_catalog[found.weights], self.pinned_build) if found else ""

    def require(self, name: str) -> Profile:
        """The named profile, which the pinned build can load: the one refusal
        of a profile a command is about to use, for `--profile` and for
        LLM_DEFAULT_PROFILE alike."""
        found = self.find(name)
        if found is None:
            raise TokenCrateError(f"unknown profile: {name} (run: bash bin/tokencrate profiles list)")
        wait = build_wait(self.weights_catalog[found.weights], self.pinned_build)
        if wait:
            raise TokenCrateError(f"profile {name} {wait}; bash bin/tokencrate profiles list shows the others")
        return found


def load(config_dir: Path, pinned_build: int) -> Configuration:
    """The weights and profiles below config_dir. Every chat template a
    weights manifest references must exist under config_dir/chat-templates,
    because llama-server would only fail at load time otherwise."""
    weights_catalog = models.catalog(config_dir)
    chat_templates_dir = config_dir / "chat-templates"
    for weights in weights_catalog.values():
        if weights.chat_template_file and not (chat_templates_dir / weights.chat_template_file).is_file():
            raise TokenCrateError(
                f"weights {weights.name} references a missing chat template: {weights.chat_template_file}"
            )
    return Configuration(weights_catalog, tuple(load_profiles(config_dir / "profiles", weights_catalog)), pinned_build)


def profile_files(profile: Profile, weights) -> list:
    """The weights' files the profile loads: the projector only with mmproj."""
    return [model_file for model_file in weights.files if model_file.role != "mmproj" or profile.mmproj]


def missing_files(files, models_root: Path | None) -> list[str]:
    if models_root is None:
        return []
    return [
        model_file.destination
        for model_file in files
        if not (models_root / Path(*PurePosixPath(model_file.destination).parts)).is_file()
    ]


def warn_outdated(files, models_root: Path) -> None:
    """Name each present file of another version than its manifest pins,
    from pairs of a weights name and a file; the old file is served on."""
    by_destination = {model_file.destination: (weights, model_file) for weights, model_file in files}
    for weights, model_file in by_destination.values():
        path = models_root / model_file.destination
        if models.is_outdated(path, model_file):
            warn(
                f"{path} is not the pinned version; it is still served. To update, move it "
                f"aside, run: bash bin/tokencrate weights fetch {weights} ({model_file.size / 1_000_000_000:.1f} GB), "
                "then down and up"
            )


def build_config(rendered: list[RenderedProfile], weights_catalog: dict, default_profile: str) -> str:
    """The text of models.ini: the shared [*] section, then one section per
    loadable profile; the default profile loads at start."""
    lines = ["[*]", *(ini_line(key, value) for key, value in SHARED_KEYS)]
    for item in rendered:
        if item.loadable:
            section = profile_section(
                item.profile, weights_catalog[item.profile.weights], startup=item.profile.name == default_profile
            )
            lines += ["", *section]
    return "\n".join(lines) + "\n"


def agent_models(rendered: list[RenderedProfile]) -> list[dict]:
    models_list = []
    for item in rendered:
        if not item.loadable:
            continue
        profile = item.profile
        models_list.append(
            {
                "id": profile.name,
                "name": profile.description,
                "context": profile.context_per_slot,
                "max_tokens": n_predict if (n_predict := profile.server["n_predict"]) > 0 else 8192,
                "reasoning": profile.server.get("enable_thinking", True) is not False,
                # Effort levels the chat template accepts; the agents map their
                # thinking levels onto them per turn.
                "efforts": profile.reasoning_efforts,
                # Whether the template honors enable_thinking=false (Qwen) or
                # always thinks (gpt-oss harmony).
                "thinking_toggle": profile.server.get("thinking_toggle", True) is not False,
                "input": ["text", "image"] if profile.mmproj else ["text"],
            }
        )
    return models_list


def evaluate(configuration: Configuration, default_profile: str, models_root: Path | None) -> tuple[list, str]:
    """Judge every profile and build the text of models.ini, which is where
    a value the router would truncate is refused; the caller decides whether
    to write it.

    A profile whose weights need a newer llama.cpp build than the pinned
    one is not loadable. With a models_root, neither is a profile whose model
    files are missing below it; without one, no file is looked at."""
    weights_catalog, profiles = configuration.weights_catalog, configuration.profiles
    pinned_build = configuration.pinned_build
    if default_profile:
        configuration.require(default_profile)
    rendered = []
    for profile in profiles:
        wait = build_wait(weights_catalog[profile.weights], pinned_build)
        missing = [] if wait else missing_files(profile_files(profile, weights_catalog[profile.weights]), models_root)
        rendered.append(RenderedProfile(profile, not (wait or missing), missing, wait))
    return rendered, build_config(rendered, weights_catalog, default_profile)


def validate(configuration: Configuration, *, default_profile: str) -> list[RenderedProfile]:
    """Judge the configuration and write nothing; model files are not looked
    at, so this needs no storage."""
    rendered, _ = evaluate(configuration, default_profile, None)
    for item in rendered:
        print(f"{item.profile.name}: {item.wait or 'valid'}")
    print(f"Validated {len(rendered)} profile(s) against {len(configuration.weights_catalog)} weights manifest(s).")
    return rendered


def render(
    configuration: Configuration, *, output_dir: Path, models_root: Path, default_profile: str
) -> list[RenderedProfile]:
    """Write models.ini and pi's model list for every profile whose
    model files are present below models_root, and name those profiles and
    their outdated files."""
    rendered, config = evaluate(configuration, default_profile, models_root)
    models_list = agent_models(rendered)
    write_atomic(output_dir / CONFIG_FILE_NAME, config)
    write_atomic(output_dir / PI_MODEL_LIST, json.dumps(pi_models_json(models_list), indent=2) + "\n")
    loadable = [item.profile.name for item in rendered if item.loadable]
    print(f"Profiles that can load: {', '.join(loadable) or 'none'}.")
    if others := len(rendered) - len(loadable):
        print(
            f"{others} more wait for a download of their weights or a newer llama.cpp build "
            "(bash bin/tokencrate profiles list)."
        )
    warn_outdated(
        (
            (item.profile.weights, model_file)
            for item in rendered
            if item.loadable
            for model_file in profile_files(item.profile, configuration.weights_catalog[item.profile.weights])
        ),
        models_root,
    )
    return rendered


def render_without_models(output_dir: Path) -> None:
    """pi's model list with no provider, for LLM_MODEL_SERVER=false: no
    `tokencrate` entry offers a model that nothing serves. It is a file of
    its own, so the local list stays what `up` rendered."""
    write_atomic(output_dir / PI_CLOUD_ONLY_LIST, json.dumps({"providers": {}}) + "\n")


def rendered_models(output_dir: Path) -> list[dict]:
    """The entries of the rendered pi model list, one per loadable profile in
    pi's spelling (`id`, `contextWindow`); empty when nothing has been
    rendered into output_dir yet."""
    try:
        text = (output_dir / PI_MODEL_LIST).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return json.loads(text)["providers"]["tokencrate"]["models"]


def rendered_model_ids(output_dir: Path) -> set[str]:
    """The model ids rendered as loadable; empty before the first render."""
    return {entry["id"] for entry in rendered_models(output_dir)}


def rendered_slots(output_dir: Path) -> dict[str, int]:
    """Each rendered profile's context per slot (`ctx_size` over `parallel`,
    which the list carries as the context window) by model id; empty before
    the first render."""
    return {entry["id"]: entry["contextWindow"] for entry in rendered_models(output_dir)}
