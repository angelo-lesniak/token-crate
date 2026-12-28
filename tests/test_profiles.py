"""Tests for the profile renderer against the shipped configuration and temporary inputs."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import shipped
from tokencrate import PROJECT_ROOT, TokenCrateError, agentmodels, files, models, profiles, services
from tokencrate.models import library

CONFIG = PROJECT_ROOT / "config"
GPT_OSS_20B_WEIGHTS = "ggml-org/gpt-oss-20b-GGUF/gpt-oss-20b-MXFP4.gguf"
QWEN_Q4_WEIGHTS = "unsloth/Qwen3.8-27B-GGUF/Qwen3.8-27B-UD-Q4_K_XL.gguf"
QWEN_Q4_PROJECTOR = "unsloth/Qwen3.8-27B-GGUF/mmproj-F16.gguf"
SHIPPED_WEIGHTS = shipped("weights")
SHIPPED_PROFILES = shipped("profiles")
# A profile whose weights wait for a llama.cpp build the pin has not
# reached, or one no release carries, never reaches the router. The tests
# pass the build number they compare against (10920) themselves, which
# gates both GLM weights.
_CONFIGURATION = profiles.load(CONFIG, 10920)
_WEIGHTS, _PROFILES = _CONFIGURATION.weights_catalog, _CONFIGURATION.profiles
UNRELEASED_WAIT = "waits for an unreleased llama.cpp build (pinned: b10920)"


def expected_wait(llama_build: str) -> str:
    if llama_build == models.UNRELEASED_BUILD:
        return UNRELEASED_WAIT
    if llama_build and int(llama_build[1:]) > 10920:
        return f"waits for llama.cpp build {llama_build} (pinned: b10920)"
    return ""


WAITS = {p.name: expected_wait(_WEIGHTS[p.weights].llama_build) for p in _PROFILES}
GATED_PROFILES = [name for name, wait in WAITS.items() if wait]
LOADABLE_PROFILES = [name for name in SHIPPED_PROFILES if name not in GATED_PROFILES]
# Every profile of the gpt-oss weights: the tests that gate them or leave
# only their file on disk expect all of them, not one.
GPT_OSS_PROFILES = [p.name for p in _PROFILES if p.weights == "gpt-oss-20b-mxfp4"]
VALIDATED = f"Validated {len(SHIPPED_PROFILES)} profile(s) against {len(SHIPPED_WEIGHTS)} weights manifest(s)."
# Every profile states the keys the renderer has no fallback for.
PROFILE_HEAD = (
    'schema = 1\ndescription = "case"\nweights = "qwen3.8-27b-ud-q4-k-xl"\n'
    "[server]\nctx_size = 8192\nn_predict = 16384\ngpu_layers = 99\n"
    'flash_attn = "auto"\ncache_type_k = "f16"\ncache_type_v = "f16"\n'
)


def replace_restated_keys(body: str) -> str:
    """A case appends its own line for a key PROFILE_HEAD already sets; the
    later line wins, so the profile stays valid TOML."""
    lines = body.splitlines()
    last: dict[str, int] = {}
    for index, line in enumerate(lines):
        if "=" in line and not line.startswith("["):
            last[line.split("=", 1)[0].strip()] = index
    keep = set(last.values())
    return (
        "\n".join(line for index, line in enumerate(lines) if index in keep or "=" not in line or line.startswith("["))
        + "\n"
    )


def differing(first: dict, second: dict) -> set[str]:
    """The keys whose values differ between two models.ini sections, either side's keys included."""
    return {key for key in first.keys() | second.keys() if first.get(key) != second.get(key)}


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def read_ini(path: Path) -> dict[str, dict[str, str]]:
    """models.ini as {section: {key: value}}, in file order."""
    sections: dict[str, dict[str, str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("["):
            current = sections.setdefault(line[1:-1], {})
        elif line:
            key, _, value = line.partition(" = ")
            current[key] = value
    return sections


class ProfileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.weights_catalog = models.catalog(CONFIG)

    def workdir(self) -> Path:
        path = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, path, True)
        return path

    def render(self, config_dir: Path = CONFIG, **overrides):
        """Render into a temporary directory; return the rendered profiles, stdout, and the output directory."""
        workdir = self.workdir()
        models_root = workdir / "models"
        models_root.mkdir()
        # Every shipped weight exists unless the test names the files itself.
        for relative in overrides.pop(
            "models", [file.destination for s in self.weights_catalog.values() for file in s.files]
        ):
            path = models_root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"gguf")
        output = workdir / "build"
        arguments = {
            "output_dir": output,
            "models_root": models_root,
            "default_profile": "qwen3.8-27b-q4-mtp-2x128k",
        }
        pinned_build = overrides.pop("pinned_build", 10920)
        # `check` selects the sibling that writes nothing, which takes
        # neither an output directory nor a models root.
        check = overrides.pop("check", False)
        arguments.update(overrides)
        configuration = profiles.load(config_dir, pinned_build)
        # The stand-in files above are outdated by their size.
        with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
            if check:
                rendered = profiles.validate(configuration, default_profile=arguments["default_profile"])
            else:
                rendered = profiles.render(configuration, **arguments)
        return rendered, stdout.getvalue(), output

    def config_with_cases(self, **cases: str) -> Path:
        """A copy of the shipped configuration plus one profile per case."""
        config_dir = self.workdir() / "config"
        shutil.copytree(CONFIG, config_dir)
        for name, body in cases.items():
            (config_dir / "profiles" / f"{name}.toml").write_text(replace_restated_keys(body), encoding="utf-8")
        return config_dir

    def test_every_shipped_profile_renders_and_the_router_file_keeps_its_shape(self):
        # The shipped values live in the profile files and are gated by the
        # bench rule; this proves the shape and what holds between profiles.
        rendered, stdout, output = self.render()
        text = (output / "models.ini").read_text(encoding="utf-8")
        config = read_ini(output / "models.ini")
        self.assertEqual(list(config), ["*", *LOADABLE_PROFILES])
        # Every child inherits the shared section; the router adds host, port,
        # and alias itself, so no section names them.
        self.assertEqual(
            config["*"],
            {
                "jinja": "true",
                "metrics": "true",
                "no-slots": "true",
                "ui-config-file": "/etc/tokencrate/ui-config.json",
            },
        )
        for forbidden in ("host", "port", "alias"):
            self.assertNotIn(forbidden, text)
        # Only the default profile loads at start; the file is plain `key = value` lines.
        self.assertEqual(text.count("load-on-startup = true"), 1)
        self.assertIn("\n[qwen3.8-27b-q4-mtp-2x128k]\nmodel = /models/", text)
        records = {item.profile.name: item for item in rendered}
        self.assertEqual(list(records), SHIPPED_PROFILES)
        for name in LOADABLE_PROFILES:
            self.assertTrue(records[name].loadable, name)
            self.assertEqual(records[name].missing, [], name)
        for name in GATED_PROFILES:
            self.assertEqual((records[name].loadable, records[name].wait), (False, WAITS[name]))
        self.assertEqual(stdout.splitlines()[0], f"Profiles that can load: {', '.join(LOADABLE_PROFILES)}.")
        self.assertTrue(stdout.splitlines()[1].startswith(f"{len(GATED_PROFILES)} more wait for a download"), stdout)
        self.assertEqual(profiles.rendered_model_ids(output), set(LOADABLE_PROFILES))
        # The MTP variants differ from the 160K profile in a few keys: the f16
        # one in the KV cache type, the uncensored one in the
        # model file and its projector (with the same patched template), and
        # the 256K one in the slot; the uncensored 256K profile is the 256K
        # one on the abliterated file.
        variants = ("mtp-160k", "mtp-f16kv-160k", "uncensored-mtp-160k", "mtp-256k", "uncensored-mtp-256k")
        mtp, f16kv, uncensored, mtp_256k, uncensored_256k = (config[f"qwen3.8-27b-q4-{name}"] for name in variants)
        self.assertEqual(differing(mtp, f16kv), {"cache-type-k", "cache-type-v"})
        self.assertEqual(differing(mtp, uncensored), {"model", "mmproj"})
        self.assertEqual(differing(mtp, mtp_256k), {"ctx-size", "ctx-checkpoints"})
        self.assertEqual(differing(mtp_256k, uncensored_256k), {"model", "mmproj"})
        # The iGPU test profile is gpt-oss-20b-32k with the batches and the
        # effort measured on a Radeon 610M.
        igpu = config["gpt-oss-20b-igpu-32k"]
        self.assertEqual(
            {key: igpu[key] for key in differing(config["gpt-oss-20b-32k"], igpu)},
            {"batch-size": "512", "ubatch-size": "512", "chat-template-kwargs": igpu["chat-template-kwargs"]},
        )
        self.assertIn('"reasoning_effort":"low"', igpu["chat-template-kwargs"].replace(" ", ""))
        # Every profile on weights with a projector loads it, except the
        # ones that opt out; the Q6 weights share the Q4 projector file.
        text_only = {"qwen3.8-27b-q4-mtp-3x56k"}
        for record in rendered:
            if record.loadable:
                weights = self.weights_catalog[record.profile.weights]
                expected = weights.mmproj is not None and record.profile.name not in text_only
                self.assertEqual("mmproj" in config[record.profile.name], expected, record.profile.name)
        self.assertEqual(mtp["mmproj"], f"/models/{QWEN_Q4_PROJECTOR}")
        self.assertEqual(config["qwen3.8-27b-q6-mtp-96k"]["mmproj"], mtp["mmproj"])
        # The Flash-Next profiles reuse the 27B's patched template, which
        # their file embeds, and never draft with MTP.
        flash = config["qwen3.8-flash-next-q4-128k"]
        self.assertEqual(flash["chat-template-file"], config["qwen3.8-27b-q4-mtp-2x128k"]["chat-template-file"])
        self.assertNotIn("spec-type", flash)
        # One entry per loadable profile in pi's list, no per-effort
        # entries: pi switches effort per turn.
        pi_models = read_json(output / "agents" / "pi" / "models.json")
        self.assertEqual(pi_models["providers"]["tokencrate"]["api"], "openai-completions")
        self.assertEqual(pi_models["providers"]["tokencrate"]["baseUrl"], f"http://llama:{services.MODEL_PORT}/v1")
        ids = [model["id"] for model in pi_models["providers"]["tokencrate"]["models"]]
        self.assertEqual(ids, LOADABLE_PROFILES)
        self.assertEqual(sorted(path.name for path in (output / "agents").iterdir()), ["pi"])

    def test_the_renderer_maps_every_profile_key_to_its_router_option(self):
        # One profile that sets every typed key: its section holds each key's
        # router spelling and value, the weights' file and template, and
        # no start-up load (it is not the default).
        case = PROFILE_HEAD + (
            'parallel = 1\nspec_type = "draft-mtp"\nspec_draft_n_max = 3\nn_cpu_moe = 38\nmmproj = true\n'
            "batch_size = 2048\nubatch_size = 2048\nctx_checkpoints = 8\n"
            'reasoning_effort = "xhigh"\nreasoning_efforts = ["low", "xhigh"]\n'
            "[sampling]\ntemperature = 1.0\ntop_p = 0.95\ntop_k = 20\nmin_p = 0.0\npresence_penalty = 0.0\n"
            "[requires]\nvram_gib = 24\nram_gib = 96\n"
        )
        rendered, _, output = self.render(self.config_with_cases(case=case))
        config = read_ini(output / "models.ini")
        section = config["case"]
        sibling = config["qwen3.8-27b-q4-mtp-2x128k"]
        self.assertEqual(
            (section["model"], section["chat-template-file"]), (sibling["model"], sibling["chat-template-file"])
        )
        self.assertNotIn("load-on-startup", section)
        for key, value in {
            "ctx-size": "8192",
            "n-predict": "16384",
            "parallel": "1",
            "gpu-layers": "99",
            "flash-attn": "auto",
            "cache-type-k": "f16",
            "cache-type-v": "f16",
            "spec-type": "draft-mtp",
            "spec-draft-n-max": "3",
            "n-cpu-moe": "38",
            "batch-size": "2048",
            "ubatch-size": "2048",
            "ctx-checkpoints": "8",
            "mmproj": f"/models/{QWEN_Q4_PROJECTOR}",
            "chat-template-kwargs": '{"reasoning_effort":"xhigh"}',
            "temperature": "1.0",
            "top-p": "0.95",
            "top-k": "20",
            "min-p": "0.0",
            "presence-penalty": "0.0",
        }.items():
            self.assertEqual(section.get(key), value, key)
        record = {item.profile.name: item for item in rendered}["case"]
        self.assertEqual(record.profile.requires, {"vram_gib": 24, "ram_gib": 96})
        self.assertEqual(record.profile.reasoning_efforts, ["low", "xhigh"])
        self.assertEqual(record.profile.description, "case")

    def test_the_model_list_dialects_follow_the_thinking_shape(self):
        # A profile whose template takes the thinking toggle and one that
        # switches it off: each agent's list spells the two shapes its own way.
        think = PROFILE_HEAD + 'reasoning_effort = "xhigh"\nreasoning_efforts = ["low", "medium", "xhigh"]\n'
        plain = PROFILE_HEAD.replace("qwen3.8-27b-ud-q4-k-xl", "gpt-oss-20b-mxfp4") + (
            'reasoning_effort = "medium"\nreasoning_efforts = ["low", "medium", "high"]\nthinking_toggle = false\n'
        )
        _, _, output = self.render(self.config_with_cases(think=think, plain=plain, switch=PROFILE_HEAD))
        pi_models = read_json(output / "agents" / "pi" / "models.json")
        pi_entries = {model["id"]: model for model in pi_models["providers"]["tokencrate"]["models"]}
        self.assertNotIn("think:low", pi_entries)
        think_entry = pi_entries["think"]
        # The Q4 weights carry a projector, which the profile loads.
        self.assertEqual(think_entry["input"], ["text", "image"])
        self.assertEqual(think_entry["compat"]["thinkingFormat"], "chat-template")
        self.assertEqual(think_entry["compat"]["thinkingTokenBudgetField"], "thinking_budget_tokens")
        self.assertEqual(think_entry["compat"]["chatTemplateKwargs"]["enable_thinking"], {"$var": "thinking.enabled"})
        self.assertEqual(
            think_entry["compat"]["chatTemplateKwargs"]["reasoning_effort"],
            {"$var": "thinking.effort", "omitWhenOff": True},
        )
        self.assertEqual(
            think_entry["thinkingLevelMap"], {"minimal": None, "high": None, "xhigh": "xhigh", "max": None}
        )
        # A template with the switch alone still gets it.
        self.assertEqual(
            pi_entries["switch"]["compat"]["chatTemplateKwargs"], {"enable_thinking": {"$var": "thinking.enabled"}}
        )
        plain_entry = pi_entries["plain"]
        self.assertNotIn("enable_thinking", plain_entry["compat"]["chatTemplateKwargs"])
        self.assertEqual(plain_entry["thinkingLevelMap"], {"off": None, "minimal": None, "xhigh": None, "max": None})

    def test_require_files_skips_profiles_whose_files_are_missing(self):
        rendered, stdout, output = self.render(models=[GPT_OSS_20B_WEIGHTS])
        config = read_ini(output / "models.ini")
        self.assertEqual(list(config), ["*", *GPT_OSS_PROFILES])
        self.assertNotIn("load-on-startup", (output / "models.ini").read_text(encoding="utf-8"))
        states = {item.profile.name: item for item in rendered}
        self.assertFalse(states["qwen3.8-27b-q4-mtp-2x128k"].loadable)
        self.assertEqual(states["qwen3.8-27b-q4-mtp-2x128k"].missing, [QWEN_Q4_WEIGHTS, QWEN_Q4_PROJECTOR])
        self.assertTrue(states["gpt-oss-20b-2x128k"].loadable)
        waiting = len(SHIPPED_PROFILES) - len(GPT_OSS_PROFILES)
        self.assertEqual(
            stdout,
            f"Profiles that can load: {', '.join(GPT_OSS_PROFILES)}.\n{waiting} more wait for a download of their "
            "weights or a newer llama.cpp build (bash bin/tokencrate profiles list).\n",
        )
        self.assertEqual(profiles.rendered_model_ids(output), set(GPT_OSS_PROFILES))
        pi_models = read_json(output / "agents" / "pi" / "models.json")
        self.assertEqual([model["id"] for model in pi_models["providers"]["tokencrate"]["models"]], GPT_OSS_PROFILES)

    def test_a_render_names_each_outdated_file_once_and_reads_no_model_file(self):
        workdir = self.workdir()
        weights = self.weights_catalog["gpt-oss-20b-mxfp4"]
        pinned = weights.main
        path = workdir / pinned.destination
        path.parent.mkdir(parents=True)

        def warnings(size: int, sha256: str = "", *, touched: bool = False) -> str:
            """What a render says about a file of this size, with a stamp of this checksum."""
            path.unlink(missing_ok=True)
            library.stamp_path(path).unlink(missing_ok=True)
            path.touch()
            os.truncate(path, size)
            path.chmod(0)  # Opening it fails.
            if sha256:
                library.write_stamp(path, path.stat(), sha256)
            if touched:
                os.utime(path, (1, 1))
            configuration = profiles.load(CONFIG, 10920)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as stderr:
                rendered = profiles.render(
                    configuration, output_dir=workdir / "build", models_root=workdir, default_profile=""
                )
            self.assertEqual([item.profile.name for item in rendered if item.loadable], GPT_OSS_PROFILES)
            return stderr.getvalue()

        outdated = (
            f"TokenCrate: {path} is not the pinned version; it is still served. To update, "
            "move it aside, run: bash bin/tokencrate weights fetch gpt-oss-20b-mxfp4 "
            f"({pinned.size / 1e9:.1f} GB), then down and up\n"
        )
        self.assertEqual(warnings(pinned.size, "0" * 64), outdated)
        self.assertEqual(warnings(pinned.size, pinned.sha256), "")
        self.assertEqual(warnings(pinned.size), "")
        # A stamp left behind by the file that was here before says nothing.
        self.assertEqual(warnings(pinned.size, "0" * 64, touched=True), "")
        self.assertEqual(warnings(pinned.size - 1), outdated)

    def test_a_profile_loads_its_weights_projector_unless_it_opts_out(self):
        gpt = PROFILE_HEAD.replace('weights = "qwen3.8-27b-ud-q4-k-xl"', 'weights = "gpt-oss-20b-mxfp4"')
        cases = {
            "default": PROFILE_HEAD,
            "stated": PROFILE_HEAD + "mmproj = true\n",
            "text": PROFILE_HEAD + "mmproj = false\n",
            "gpt": gpt,
            "gpt-text": gpt + "mmproj = false\n",
        }
        _, _, output = self.render(self.config_with_cases(**cases))
        config = read_ini(output / "models.ini")
        for name in ("default", "stated"):
            self.assertEqual(config[name]["mmproj"], f"/models/{QWEN_Q4_PROJECTOR}", name)
        for name in ("text", "gpt", "gpt-text"):
            self.assertNotIn("mmproj", config[name], name)
        entries = {
            model["id"]: model
            for model in read_json(output / "agents" / "pi" / "models.json")["providers"]["tokencrate"]["models"]
        }
        for name in cases:
            expected = ["text", "image"] if name in ("default", "stated") else ["text"]
            self.assertEqual(entries[name]["input"], expected, name)
        # Only a profile that loads the projector waits for its file.
        rendered, _, _ = self.render(
            self.config_with_cases(default=PROFILE_HEAD, text=cases["text"]), models=[QWEN_Q4_WEIGHTS]
        )
        states = {item.profile.name: item for item in rendered}
        self.assertEqual(states["default"].missing, [QWEN_Q4_PROJECTOR])
        self.assertTrue(states["text"].loadable)
        self.assertTrue(states["qwen3.8-27b-q4-mtp-3x56k"].loadable)
        self.profile_error(gpt + "mmproj = true\n", 'mmproj needs weights with a file of role = "mmproj"')
        self.profile_error(PROFILE_HEAD + 'mmproj = "yes"\n', "mmproj must be true or false")
        self.profile_error(PROFILE_HEAD + '[server.extra]\nmmproj = "/models/x.gguf"\n', "cannot set mmproj")

    def test_check_mode_writes_nothing(self):
        rendered, stdout, output = self.render(check=True)
        self.assertFalse(output.exists())
        self.assertEqual(len(rendered), len(SHIPPED_PROFILES))
        self.assertIn(f"{VALIDATED}\n", stdout)
        self.assertEqual(profiles.rendered_model_ids(output), set())

    def test_write_atomic_replaces_the_file_whole_or_not_at_all(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "agents" / "pi" / "models.json"
            files.write_atomic(path, "first\n")
            self.assertEqual(path.read_text(encoding="utf-8"), "first\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)

            with (
                mock.patch("os.replace", side_effect=PermissionError("read-only")),
                self.assertRaises(PermissionError),
            ):
                files.write_atomic(path, "second\n")
            # The previous file stands and the temporary file is gone.
            self.assertEqual(path.read_text(encoding="utf-8"), "first\n")
            self.assertEqual(os.listdir(path.parent), [path.name])

    def test_profiles_check_validates_the_shipped_configuration(self):
        output = self.workdir() / "build"
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            rendered = profiles.validate(profiles.load(CONFIG, 10920), default_profile="")
        lines = stdout.getvalue().splitlines()
        self.assertEqual(
            lines[:-1],
            [f"{name}: {WAITS[name] or 'valid'}" for name in SHIPPED_PROFILES],
        )
        self.assertEqual(lines[-1], VALIDATED)
        self.assertEqual([item.profile.name for item in rendered], SHIPPED_PROFILES)
        self.assertFalse(output.exists())

    def test_a_shipped_description_follows_the_name_scheme_and_its_profile(self):
        # pi-web's model menu shows the description alone, so it names the
        # weights, the slots, the flags, and the memory (models.md#included-profiles).
        scheme = re.compile(
            r"(?P<model>\S+) (?P<quant>Q\d|MXFP4)(?P<uncensored> uncensored)? · (?P<slots>\d+)x(?P<context>\d+)K"
            r"(?: · (?P<flags>[^~]+))? ~ \[(?P<vram>\d+)G(?:\+(?P<ram>\d+)G)?\]"
        )
        quantized_kv = {profile.weights for profile in _PROFILES if profile.server["cache_type_k"] != "f16"}
        for profile in _PROFILES:
            with self.subTest(profile=profile.name):
                match = scheme.fullmatch(profile.description)
                self.assertIsNotNone(match, profile.description)
                self.assertTrue(profile.weights.startswith(match["model"].lower()), profile.weights)
                self.assertIn(match["quant"].lower(), profile.weights)
                abliterated = any(word in profile.weights for word in ("abliterated", "uncensored"))
                self.assertEqual(bool(match["uncensored"]), abliterated)
                slots = (int(match["slots"]), int(match["context"]) * 1024)
                self.assertEqual(slots, (profile.parallel, profile.context_per_slot))
                flags = (match["flags"] or "").split(" ")
                derived = [
                    flag
                    for flag, applies in (
                        ("MTP", profile.server.get("spec_type") == "draft-mtp"),
                        ("vision", profile.mmproj),
                        ("f16KV", profile.server["cache_type_k"] == "f16" and profile.weights in quantized_kv),
                    )
                    if applies
                ]
                self.assertEqual([flag for flag in flags if flag in ("MTP", "vision", "f16KV")], derived)
                self.assertLessEqual(set(flags) - set(derived), {"", "iGPU", "test", "unverified"})
                self.assertEqual(int(match["vram"]), profile.requires["vram_gib"])
                self.assertEqual(match["ram"] and int(match["ram"]), profile.requires.get("ram_gib"))

    def test_load_reads_the_shipped_configuration(self):
        weights_catalog, loaded = _WEIGHTS, _PROFILES
        self.assertEqual(sorted(weights_catalog), sorted(SHIPPED_WEIGHTS))
        self.assertEqual([profile.name for profile in loaded], SHIPPED_PROFILES)
        for profile in loaded:
            self.assertIn(profile.weights, weights_catalog)
        self.assertTrue(weights_catalog["qwen3.8-27b-ud-q4-k-xl"].mtp)
        glm = weights_catalog["glm-5.3-flash-ud-q2-k-xl"]
        self.assertEqual((glm.llama_build, len(glm.splits), glm.mtp), ("b11474", 3, True))
        uncensored = weights_catalog["glm-5.3-flash-orcarouter-uncensored-q2-k"]
        self.assertEqual((uncensored.llama_build, len(uncensored.splits)), ("unreleased", 2))
        self.assertEqual(sorted(GATED_PROFILES), ["glm-5.3-flash-q2-128k", "glm-5.3-flash-q2-uncensored-64k"])
        flash = weights_catalog["qwen3.8-flash-next-ud-q4-k-xl"]
        self.assertEqual(
            (flash.llama_build, flash.mtp, len(flash.splits), flash.chat_template_file),
            ("", False, 3, "qwen3.8-27b-agent.jinja"),
        )

    def test_glm_efforts_map_onto_pis_thinking_levels(self):
        # The GLM template takes low, high, and max with no thinking switch;
        # the profiles are gated, so the maps are checked on the entries the
        # renderer would write once the gate opens.
        glm = next(profile for profile in _PROFILES if profile.name == "glm-5.3-flash-q2-128k")
        self.assertEqual((glm.reasoning_efforts, glm.server["reasoning_effort"]), (["low", "high", "max"], "high"))
        [model] = profiles.agent_models([profiles.RenderedProfile(glm, True)])
        self.assertEqual((model["thinking_toggle"], model["reasoning"], model["context"]), (False, True, 131072))
        pi_entry = agentmodels.pi_model_entry(model)
        self.assertNotIn("enable_thinking", pi_entry["compat"]["chatTemplateKwargs"])
        self.assertEqual(
            pi_entry["thinkingLevelMap"], {"off": None, "minimal": None, "medium": None, "xhigh": None, "max": "max"}
        )

    def gated_config(self, llama_build: str) -> Path:
        """A copy of the shipped configuration whose gpt-oss weights require a build."""
        config_dir = self.workdir() / "config"
        shutil.copytree(CONFIG, config_dir)
        with (config_dir / "weights" / "gpt-oss-20b-mxfp4.toml").open("a", encoding="utf-8") as handle:
            handle.write(f'\n[requires]\nllama_build = "{llama_build}"\n')
        return config_dir

    def test_weights_that_need_a_newer_build_keep_their_profiles_out_of_the_router(self):
        # The pinned build cannot load the weights: its profile is validated and
        # listed as waiting, and left out of the router and the agent lists
        # in both modes, so nothing can pick a profile that would crash the
        # child server on an unknown architecture.
        wait = "waits for an unreleased llama.cpp build (pinned: b10920)"
        config_dir = self.gated_config("unreleased")
        rendered, _, output = self.render(config_dir)
        states = {item.profile.name: item for item in rendered}
        self.assertEqual((states["gpt-oss-20b-2x128k"].loadable, states["gpt-oss-20b-2x128k"].wait), (False, wait))
        self.assertTrue(states["qwen3.8-27b-q4-mtp-2x128k"].loadable)
        self.assertNotIn("gpt-oss-20b-2x128k", profiles.rendered_model_ids(output))
        pi_models = read_json(output / "agents" / "pi" / "models.json")
        self.assertNotIn(
            "gpt-oss-20b-2x128k", [model["id"] for model in pi_models["providers"]["tokencrate"]["models"]]
        )
        rendered, stdout, output = self.render(config_dir, check=True)
        self.assertFalse(output.exists())
        self.assertIn(f"gpt-oss-20b-2x128k: {wait}\n", stdout)
        self.assertIn(f"{VALIDATED}\n", stdout)
        # The default profile cannot be a waiting one.
        with self.assertRaises(TokenCrateError) as caught:
            self.render(config_dir, default_profile="gpt-oss-20b-2x128k")
        self.assertEqual(
            str(caught.exception),
            f"profile gpt-oss-20b-2x128k {wait}; bash bin/tokencrate profiles list shows the others",
        )
        # A build number gates until the pin reaches it.
        gpt_oss = models.catalog(self.gated_config("b10921"))["gpt-oss-20b-mxfp4"]
        self.assertEqual(profiles.build_wait(gpt_oss, 10920), "waits for llama.cpp build b10921 (pinned: b10920)")
        self.assertEqual(profiles.build_wait(gpt_oss, 10921), "")
        rendered, _, _ = self.render(self.gated_config("b10920"))
        self.assertTrue({item.profile.name: item for item in rendered}["gpt-oss-20b-2x128k"].loadable)
        self.assertEqual(profiles.build_wait(self.weights_catalog["gpt-oss-20b-mxfp4"], 1), "")

    def test_load_rejects_a_missing_chat_template(self):
        config_dir = self.workdir() / "config"
        shutil.copytree(CONFIG / "weights", config_dir / "weights")
        shutil.copytree(CONFIG / "profiles", config_dir / "profiles")
        (config_dir / "chat-templates").mkdir()
        with self.assertRaises(TokenCrateError) as caught:
            profiles.load(config_dir, 10920)
        self.assertIn("references a missing chat template: qwen3.8-27b-agent.jinja", str(caught.exception))

    def test_load_profiles_requires_at_least_one_profile(self):
        empty = self.workdir()
        with self.assertRaises(TokenCrateError) as caught:
            profiles.load_profiles(empty, self.weights_catalog)
        self.assertEqual(str(caught.exception), f"no profiles found in {empty}")

    def test_unknown_default_profile_is_rejected(self):
        with self.assertRaises(TokenCrateError) as caught:
            self.render(default_profile="nope")
        self.assertEqual(str(caught.exception), "unknown profile: nope (run: bash bin/tokencrate profiles list)")

    def profile_error(self, body: str, message: str, filename: str = "case.toml"):
        path = self.workdir() / filename
        path.write_text(replace_restated_keys(body), encoding="utf-8")
        with self.assertRaises(TokenCrateError) as caught:
            profiles.read_profile(path, self.weights_catalog)
        self.assertIn(message, str(caught.exception))

    def test_profile_validation_rules(self):
        head = PROFILE_HEAD
        self.profile_error(head + "cache_reuse = 256\n", "unknown [server] key(s): cache_reuse")
        self.profile_error(head + 'extra = ["--verbose"]\n', "must be a table")
        self.profile_error(head + "[server.extra]\nverbose = [1]\n", "must be a string, number, or boolean")
        # Only the listed options pass through: not the ones that tie a
        # profile to the container and the router, download model files,
        # run tools, proxy MCP servers, or spell a typed key, and not an
        # option the list does not know.
        for key in ("host", "m", "api-key", "ctx-size", "hf-repo", "docker-repo", "rpc", "tools", "agent", "min-p"):
            self.profile_error(head + f'[server.extra]\n{key} = "x"\n', f"cannot set {key}; it takes only")
        self.profile_error(
            head.replace('flash_attn = "auto"', 'flash_attn = "off"').replace(
                'cache_type_v = "f16"', 'cache_type_v = "q8_0"'
            ),
            "quantized cache_type_v",
        )
        self.profile_error(head + 'reasoning_efforts = ["low"]\n', "needs a default reasoning_effort")
        self.profile_error(
            head + 'reasoning_effort = "brief"\nreasoning_efforts = ["brief"]\n', "agent thinking level names"
        )
        self.profile_error(head + 'reasoning_effort = "low"\nreasoning_efforts = ["low", "low"]\n', "must not repeat")
        # The default is written for every request that names no effort, so
        # it must be a declared level: neither a word alone nor one outside
        # the list.
        self.profile_error(
            head + 'reasoning_effort = "brief"\n', "reasoning_effort must be one of reasoning_efforts (none declared)"
        )
        self.profile_error(
            head + 'reasoning_effort = "xhigh"\nreasoning_efforts = ["low", "high"]\n',
            "reasoning_effort must be one of reasoning_efforts (low, high)",
        )
        self.profile_error(head.replace("ctx_size = 8192", "ctx_size = 1000"), "at least 1024")
        self.profile_error(head.replace("ctx_size = 8192\n", ""), "[server] ctx_size is required")
        self.profile_error(head + "parallel = 3\n", "divisible by parallel")
        self.profile_error(head + 'flash_attn = "maybe"\n', "flash_attn must be one of")
        self.profile_error(head + 'cache_type_k = "q4_0"\n', "cache_type_k must be one of f16, bf16, q8_0")
        self.profile_error(head + 'spec_type = "ngram-simple"\n', "spec_type must be one of none, draft-mtp")
        self.profile_error(head + "[sampling]\nrepeat_penalty = 1.1\n", "unknown [sampling] key(s): repeat_penalty")
        self.profile_error(head + "[sampling]\ntemperature = true\n", "temperature must be a number")
        self.profile_error(head + "[sampling]\ntemperature = nan\n", "temperature must be a number")
        self.profile_error(head + "[sampling]\ntop_k = 20.5\n", "top_k must be an integer")
        self.profile_error(head + "n_cpu_moe = 99999999999\n", "n_cpu_moe must be between -2147483647 and 2147483647")
        self.profile_error(head + "[sampling]\ntop_k = -99999999999\n", "top_k must be between")
        self.profile_error(head + f"[sampling]\ntemperature = 1{'0' * 400}\n", "temperature must be a number")
        self.profile_error(head + "[requires]\nvram_gib = 0\n", "vram_gib must be at least 1")
        self.profile_error(head + "[requires]\nram_gib = 0\n", "ram_gib must be at least 1")
        self.profile_error(head + "n_cpu_moe = -1\n", "n_cpu_moe must be at least 0")
        self.profile_error(head.replace("schema = 1", "schema = 2"), "schema must be 1")
        self.profile_error(head.replace('"case"', '"' + "x" * 121 + '"'), "description must be at most 120 characters")
        self.profile_error(head + "unexpected = 1\n", "unknown [server] key(s): unexpected")
        self.profile_error("extra = 1\n" + head, "unknown key(s): extra")
        self.profile_error(head, "unsafe profile filename", filename="Bad_Name.toml")
        self.profile_error(
            'schema = 1\ndescription = "case"\nweights = "missing"\n[server]\nctx_size = 8192\n',
            "weights must name",
        )
        gpt = PROFILE_HEAD.replace('weights = "qwen3.8-27b-ud-q4-k-xl"', 'weights = "gpt-oss-20b-mxfp4"')
        self.profile_error(gpt + 'spec_type = "draft-mtp"\nspec_draft_n_max = 3\n', "mtp = true")

    def test_mtp_with_several_slots_keeps_one_kv_cache_per_slot(self):
        # llama-server unifies the KV cache only for an automatic slot count,
        # and MTP fails with a unified cache and several slots: the section
        # states the slot count, and no profile can ask for the unified cache.
        case = PROFILE_HEAD + 'parallel = 2\nspec_type = "draft-mtp"\nspec_draft_n_max = 3\n'
        _, _, output = self.render(self.config_with_cases(case=case))
        section = read_ini(output / "models.ini")["case"]
        self.assertEqual((section["parallel"], section["spec-type"]), ("2", "draft-mtp"))
        self.assertNotIn("kv-unified", section)
        self.profile_error(case + "[server.extra]\nkv-unified = true\n", "cannot set kv-unified")

    def test_extra_options_become_ini_lines(self):
        # Booleans, numbers, and strings are written as the router reads them,
        # after the typed keys (the router keeps the last value of a key).
        path = self.workdir() / "extra.toml"
        path.write_text(
            PROFILE_HEAD + 'reasoning_effort = "low"\nreasoning_efforts = ["low"]\nenable_thinking = false\n'
            '[server.extra]\nverbose = true\nload-mode = "none"\n'
            'override-kv = "a=int:1"\nlog-prompts-dir = "/tmp/prompts"\n',
            encoding="utf-8",
        )
        profile = profiles.read_profile(path, self.weights_catalog)
        section = profiles.profile_section(profile, self.weights_catalog["qwen3.8-27b-ud-q4-k-xl"], startup=False)
        self.assertEqual(section[0], "[extra]")
        self.assertEqual(
            section[-4:],
            ["verbose = true", "load-mode = none", "override-kv = a=int:1", "log-prompts-dir = /tmp/prompts"],
        )
        self.assertIn('chat-template-kwargs = {"enable_thinking":false,"reasoning_effort":"low"}', section)
        self.assertNotIn("load-on-startup = true", section)

    def test_expert_offload_and_system_memory_reach_the_profile_file_and_the_record(self):
        # The first N layers keep their expert weights in system memory; the
        # option is written only when set, and the RAM requirement travels
        # with the profile for doctor and profiles list.
        path = self.workdir() / "offload.toml"
        path.write_text(PROFILE_HEAD + "n_cpu_moe = 21\n[requires]\nvram_gib = 24\nram_gib = 64\n", encoding="utf-8")
        profile = profiles.read_profile(path, self.weights_catalog)
        self.assertEqual(profile.requires, {"vram_gib": 24, "ram_gib": 64})
        section = profiles.profile_section(profile, self.weights_catalog["qwen3.8-27b-ud-q4-k-xl"], startup=False)
        self.assertIn("n-cpu-moe = 21", section)
        path.write_text(PROFILE_HEAD + "n_cpu_moe = 0\n", encoding="utf-8")
        profile = profiles.read_profile(path, self.weights_catalog)
        section = profiles.profile_section(profile, self.weights_catalog["qwen3.8-27b-ud-q4-k-xl"], startup=False)
        self.assertFalse(any(line.startswith("n-cpu-moe") for line in section))

    def test_values_the_router_would_truncate_are_refused(self):
        # The router reads a value up to the first ; or #, so a model file or
        # option value with either would silently load something else.
        for value in ("a;b", "x #1", "", "two\nlines"):
            with self.assertRaises(TokenCrateError) as caught:
                profiles.ini_line("lora", value)
            self.assertIn("cannot be written to models.ini", str(caught.exception))
        self.assertEqual(profiles.ini_line("fit", "off"), "fit = off")
        self.assertEqual(profiles.ini_line("min-p", 1e-07), "min-p = 1e-07")
        config_dir = self.workdir() / "config"
        shutil.copytree(CONFIG, config_dir)
        # A model file name with such a character never reaches the renderer:
        # the manifest's path rule refuses it first.
        manifest = config_dir / "weights" / "qwen3.8-27b-ud-q4-k-xl.toml"
        manifest.write_text(
            manifest.read_text().replace("Qwen3.8-27B-UD-Q4_K_XL.gguf", "Qwen#1.gguf"), encoding="utf-8"
        )
        with self.assertRaises(TokenCrateError) as caught:
            self.render(config_dir, check=True)
        self.assertIn("source must be a relative path", str(caught.exception))

    def test_the_pi_model_list_is_read_back_for_ids_and_slots(self):
        # Nothing rendered yet: both readers answer empty.
        output = self.workdir() / "build"
        self.assertEqual(profiles.rendered_model_ids(output), set())
        self.assertEqual(profiles.rendered_slots(output), {})
        # After a render, the ids and the slots (ctx-size over parallel) agree
        # with the router file, which llama-server alone reads: removing it
        # changes neither answer.
        _, _, output = self.render()
        config = read_ini(output / "models.ini")
        sections = {name: section for name, section in config.items() if name != "*"}
        expected = {name: int(s["ctx-size"]) // int(s["parallel"]) for name, s in sections.items()}
        self.assertEqual(set(expected), set(LOADABLE_PROFILES))
        self.assertEqual(profiles.rendered_model_ids(output), set(expected))
        self.assertEqual(profiles.rendered_slots(output), expected)
        (output / "models.ini").unlink()
        self.assertEqual(profiles.rendered_slots(output), expected)


if __name__ == "__main__":
    unittest.main()
