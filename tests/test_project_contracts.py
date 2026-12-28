"""Repository contracts that need no container engine.

Every test parses the artifact it inspects (the workflows, JSON, TOML,
the Dockerfiles, the Markdown pages) and fails with the rule it enforces.
Behavior is proven elsewhere: the package by the other unit tests, the
images and the running stack by tests/integration.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tomllib
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:
    raise ImportError(
        "the repository contracts need PyYAML: python3 -m pip install -r requirements-dev.txt "
        "(a silent skip would hollow out the gate, so the dependency is mandatory)"
    ) from None

from tokencrate import (
    PROJECT_ROOT,
    allowlists,
    env,
    features,
    services,
    stacks,
)
from tokencrate.cli import USAGE

PIN_KEYS = tuple(env.load_pins(PROJECT_ROOT / "pins.env"))
# The pinned keys come from pins.env; none may grow a duplicate default
# in a Dockerfile. Host-side inputs are not image build inputs.
BUILD_PIN_KEYS = set(PIN_KEYS) - {"CUDA_MIN_DRIVER_MAJOR"}
# Docker's default seccomp profile, which every agent container loads on
# both engines: byte-for-byte seccomp/default.json of
# https://github.com/moby/profiles at tag seccomp/v0.3.0 (Apache-2.0), the
# version Docker Engine 29.10 vendors. A bump must change the hash.
SECCOMP_PROFILE = "services/agents/seccomp.json"
SECCOMP_PROFILE_SHA256 = "6416b47770785a41ac59073cdc77d9fe98517df2799dc83ef207e622de3053f6"
MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\((?P<target>[^)]+)\)")
# Every base image is pulled by the pinned digest, never by the tag alone.
PINNED_FROM_RE = re.compile(r":\$\{[A-Z_]+_TAG\}@sha256:\$\{[A-Z_]+_DIGEST\}")


def read_text(relative: str) -> str:
    return (PROJECT_ROOT / relative).read_text(encoding="utf-8")


def markdown_pages() -> list[Path]:
    """The tracked Markdown files: what ships, not a reviewer's notes or a
    report left in the checkout. A `git archive` extract has no work tree
    (the gate runs there too), so it scans the directory instead."""
    try:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.md"], cwd=PROJECT_ROOT, capture_output=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        skipped = {".git", "data", "local", "build", "reports"}
        return sorted(path for path in PROJECT_ROOT.rglob("*.md") if not skipped & set(path.parts))
    return sorted(path for path in (PROJECT_ROOT / p for p in listed.decode().split("\0") if p) if path.is_file())


def heading_anchors(text: str) -> set[str]:
    """The anchors GitHub derives from a page's headings."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for line in text.splitlines():
        if not line.startswith("#"):
            continue
        title = line.lstrip("#").strip()
        base = "".join(character for character in title.lower() if character.isalnum() or character in " -_")
        base = base.replace(" ", "-")
        count = counts.get(base, 0)
        counts[base] = count + 1
        anchors.add(base if count == 0 else f"{base}-{count}")
    return anchors


class ProjectContractTests(unittest.TestCase):
    def test_yaml_mappings_have_no_duplicate_keys(self) -> None:
        # A duplicate key in a literal YAML mapping silently overwrites the
        # earlier one, so a workflow's `permissions` could vanish without a
        # diff hunk that says so.
        def walk(node: yaml.Node, relative: Path, path: tuple[str, ...] = ()) -> None:
            if isinstance(node, yaml.MappingNode):
                seen: set[str] = set()
                for key_node, value_node in node.value:
                    key = key_node.value if isinstance(key_node, yaml.ScalarNode) else "<complex>"
                    self.assertFalse(
                        key != "<<" and key in seen, f"duplicate YAML key in {relative}: {'.'.join((*path, key))}"
                    )
                    seen.add(key)
                    walk(value_node, relative, (*path, key))
            elif isinstance(node, yaml.SequenceNode):
                for index, item in enumerate(node.value):
                    walk(item, relative, (*path, str(index)))

        for path in sorted((PROJECT_ROOT / ".github" / "workflows").glob("*.yml")):
            node = yaml.compose(path.read_text(encoding="utf-8"))
            if node is not None:
                walk(node, path.relative_to(PROJECT_ROOT))

    def test_the_model_servers_image_starts_the_collector_and_becomes_llama_server(self) -> None:
        # On the image's own python3, which the build asserts for every backend.
        dockerfile = read_text("services/llama/Dockerfile")
        entrypoint = read_text("services/llama/entrypoint.sh")
        self.assertIn("COPY services/llama/entrypoint.sh services/llama/collector.py /opt/tokencrate/", dockerfile)
        self.assertIn(
            "RUN python3 -I -B -c \"import sys; sys.path.insert(0, '/opt/tokencrate'); import collector\"", dockerfile
        )
        self.assertIn("python3 -I /opt/tokencrate/collector.py /var/lib/tokencrate/metrics </dev/null &", entrypoint)
        self.assertTrue(entrypoint.rstrip().endswith('exec "$@"'))

    def test_pins_env_is_the_only_place_a_pinned_value_lives(self) -> None:
        for dockerfile in ("services/llama/Dockerfile", "services/agents/Dockerfile", "services/egress/Dockerfile"):
            text = read_text(dockerfile)
            for key in sorted(BUILD_PIN_KEYS):
                default = re.search(rf"^ARG {re.escape(key)}=.*$", text, re.MULTILINE)
                self.assertIsNone(default, f"pinned ARG {key} has a duplicate default in {dockerfile}")
            for line in text.splitlines():
                if line.startswith("FROM "):
                    self.assertRegex(line, PINNED_FROM_RE, f"{dockerfile} must pin the base image by tag and digest")

    def test_the_session_proxy_installs_the_pinned_squid(self) -> None:
        # squid requires squid-common at its own version or newer, so both
        # are pinned. A Debian revision in the pin would stop the build the
        # day a security fix replaces that revision.
        self.assertIn(
            'squid="${SQUID_VERSION}-*" squid-common="${SQUID_VERSION}-*"', read_text("services/egress/Dockerfile")
        )
        self.assertRegex(env.load_pins(PROJECT_ROOT / "pins.env")["SQUID_VERSION"], r"^[0-9]+\.[0-9]+$")

    def test_the_agents_seccomp_profile_is_dockers(self) -> None:
        # Podman's own profile allows `unshare -Ur`; Docker's refuses it
        # without CAP_SYS_ADMIN.
        profile = PROJECT_ROOT / SECCOMP_PROFILE
        self.assertEqual(hashlib.sha256(profile.read_bytes()).hexdigest(), SECCOMP_PROFILE_SHA256)
        document = json.loads(profile.read_text(encoding="utf-8"))
        self.assertEqual(document["defaultAction"], "SCMP_ACT_ERRNO")
        unshare = [rule for rule in document["syscalls"] if "unshare" in rule["names"]]
        self.assertTrue(unshare and all(rule.get("includes", {}).get("caps") for rule in unshare), unshare)

    def test_the_agent_settings_switch_telemetry_off(self) -> None:
        # The switches docs/privacy.md lists.
        pi_settings = json.loads(read_text("config/agents/pi/settings.json"))
        self.assertIs(
            pi_settings.get("enableAnalytics"),
            False,
            "config/agents/pi/settings.json must set enableAnalytics to false",
        )
        self.assertEqual(
            pi_settings.get("defaultProjectTrust"), "ask", "config/agents/pi/settings.json must set defaultProjectTrust"
        )
        # MCP is pi's built-in extension; the mcp feature brings it back.
        self.assertIn("-builtin:mcp", pi_settings.get("extensions") or [], "pi's MCP extension must be off by default")
        # pi's `idle` default sends cache-refresh requests to a cloud
        # provider for up to 30 minutes after a run.
        self.assertEqual(pi_settings.get("cacheWarming"), "off", "config/agents/pi/settings.json must set cacheWarming")

    def test_a_ui_declares_its_port_once(self) -> None:
        # The wrapper passes the manifest port to the launcher and to the
        # forwarder; a launcher that writes the number itself could drift
        # from the manifest, and the mismatch would show only as the `ui`
        # start timeout.
        manifests = sorted((PROJECT_ROOT / "config" / "uis").glob(f"*/{features.UI_MANIFEST}"))
        self.assertTrue(manifests, "config/uis ships no UI")
        for manifest in manifests:
            entry = features.read_manifest(manifest.parent, f"config/uis/{manifest.parent.name}", "ui")
            launcher = entry.directory / entry.ui.command
            self.assertTrue(launcher.is_file(), f"{entry.name} must ship its launcher {entry.ui.command}")
            self.assertNotIn(
                str(entry.ui.port),
                launcher.read_text(encoding="utf-8"),
                f"{launcher.relative_to(PROJECT_ROOT)} writes the port that {entry.name}'s manifest declares",
            )

    def test_every_npm_feature_and_ui_gets_security_updates(self) -> None:
        # A manifest directory whose package.json is not listed gets no
        # advisory, and nothing else in the tree would say so.
        listed = {
            str(directory).strip("/")
            for entry in yaml.safe_load(read_text(".github/dependabot.yml"))["updates"]
            if entry.get("package-ecosystem") == "npm"
            for directory in entry.get("directories") or ([entry["directory"]] if entry.get("directory") else [])
        }
        present = {
            f"config/{folder}/{path.parent.name}"
            for folder in ("features", "uis")
            for path in (PROJECT_ROOT / "config" / folder).glob("*/package.json")
        }
        self.assertEqual(listed, present, ".github/dependabot.yml must list every feature and UI with a package.json")

    def test_every_shipped_item_is_named_on_its_owner_page(self) -> None:
        # CONTRIBUTING.md asks a maintainer to add the row; this names the
        # page a forgotten one belongs on.
        config = PROJECT_ROOT / "config"
        feature_names = sorted(path.name for path in (config / "features").iterdir() if path.is_dir())
        ui_names = sorted(path.name for path in (config / "uis").iterdir() if path.is_dir())
        owners = (
            ("feature", feature_names, "features"),
            ("UI", ui_names, "features"),
            ("stack", sorted(path.stem for path in (config / "stacks").glob("*.toml")), "features"),
            ("weights", sorted(path.stem for path in (config / "weights").glob("*.toml")), "models"),
            ("profile", sorted(path.stem for path in (config / "profiles").glob("*.toml")), "models"),
            ("setting", sorted(env.parse_env_file(PROJECT_ROOT / ".env.example")), "configuration"),
        )
        for kind, names, page in owners:
            text = read_text(f"docs/{page}.md")
            for name in names:
                self.assertIn(f"`{name}`", text, f"{kind} {name} is not named in docs/{page}.md")

    def test_every_shipped_stack_keeps_the_default_features(self) -> None:
        # A stack replaces LLM_FEATURES, so one without the defaults drops them.
        default = set(env.parse_env_file(PROJECT_ROOT / ".env.example")["LLM_FEATURES"].split(","))
        for name, entry in stacks.stacks(PROJECT_ROOT).items():
            self.assertLessEqual(default, set(entry.features), f"stack {name} drops a default feature")

    def test_the_cloud_keys_template_holds_no_value(self) -> None:
        # Every line is a comment: a copy exports nothing until edited, and
        # the names are pi's, spelled the way the entrypoint accepts them.
        for line in read_text("cloud-keys.env.example").splitlines():
            self.assertTrue(not line.strip() or line.startswith("#"), f"cloud-keys.env.example line: {line}")
        names = re.findall(r"^# ([A-Z][A-Z0-9_]*)=", read_text("cloud-keys.env.example"), re.MULTILINE)
        self.assertIn("ANTHROPIC_API_KEY", names)
        # Every variable a shipped allowlist gives a --cloud session is one
        # the template names.
        for path in sorted((PROJECT_ROOT / "config" / allowlists.ALLOWLISTS_DIR).glob("*.toml")):
            for key in allowlists.read_allowlist(path, "config").keys:
                self.assertIn(key, names, f"allowlist {path.stem} names {key}, which cloud-keys.env.example does not")

    def test_the_git_tokens_template_holds_no_value(self) -> None:
        text = read_text("git-tokens.env.example")
        for line in text.splitlines():
            self.assertTrue(not line.strip() or line.startswith("#"), f"git-tokens.env.example line: {line}")
        names = re.findall(r"^# (GIT_TOKEN_[A-Z0-9_]+)=(.*)$", text, re.MULTILINE)
        self.assertIn(("GIT_TOKEN_GITHUB_COM", ""), names)
        self.assertEqual({value for _, value in names}, {""})

    def test_no_test_builds_its_path_from_a_system_directory(self) -> None:
        # A CI runner installs node, rg, and the tested Python outside
        # /usr/bin and /bin, so a PATH built from them runs another program
        # there, or none; a test names what it runs with support.tool_path.
        system_directory = re.compile(r"(?<![\w.-])/(?:usr/)?bin(?![\w/.-])")
        this_file = Path(__file__).resolve()
        for path in sorted((PROJECT_ROOT / "tests").rglob("*.py")):
            if path.resolve() == this_file:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "PATH" in line and system_directory.search(line):
                    self.fail(
                        f"{path.relative_to(PROJECT_ROOT)}:{number} builds PATH from a system directory; "
                        "name the tools with tests.support.tool_path"
                    )

    def test_the_documentation_links_resolve_and_index_every_page_and_usage_line(self) -> None:
        pages = {path: path.read_text(encoding="utf-8") for path in markdown_pages()}
        for path, text in pages.items():
            for match in MARKDOWN_LINK_RE.finditer(text):
                raw_target = match.group("target").strip().strip("<>")
                target, _, fragment = raw_target.partition("#")
                if "://" in target or target.startswith("mailto:"):
                    continue
                resolved = (path.parent / target).resolve() if target else path
                self.assertTrue(
                    resolved.exists(), f"broken Markdown link in {path.relative_to(PROJECT_ROOT)}: {raw_target}"
                )
                if fragment and resolved.suffix == ".md":
                    anchors = heading_anchors(pages.get(resolved, resolved.read_text(encoding="utf-8")))
                    self.assertIn(
                        fragment, anchors, f"broken heading anchor in {path.relative_to(PROJECT_ROOT)}: {raw_target}"
                    )
        readme = pages[PROJECT_ROOT / "README.md"]
        self.assertIn("## Choose what to do next", readme, "README lost the table that indexes every page")
        index = readme.split("## Choose what to do next", 1)[1].split("\n## ", 1)[0]
        docs = PROJECT_ROOT / "docs"
        for page in [*sorted(docs.glob("*.md")), PROJECT_ROOT / "CONTRIBUTING.md", PROJECT_ROOT / "SECURITY.md"]:
            relative = page.relative_to(PROJECT_ROOT)
            self.assertTrue(
                f"({relative})" in index or f"({relative}#" in index,
                f'README\'s "Choose what to do next" table must link {relative}',
            )
        cli_page = pages[docs / "cli.md"]
        for line in USAGE.splitlines():
            if line.startswith("  bin/tokencrate "):
                self.assertIn(line.strip(), cli_page, f"docs/cli.md must show the usage line verbatim: {line.strip()}")

    def test_no_image_check_ends_the_ones_after_it(self) -> None:
        # The check lines of one manifest form one script, so an `exit` at
        # the end of a line hides the lines below it.
        for manifest in sorted((PROJECT_ROOT / "config").glob("*/*/*.toml")):
            for command in tomllib.loads(manifest.read_text(encoding="utf-8")).get("check", []):
                with self.subTest(manifest=str(manifest.relative_to(PROJECT_ROOT)), check=command[:80]):
                    self.assertNotRegex(command, r"(^|[;&|\s])exit(\s+\S+)?\s*$")

    @unittest.skipUnless(shutil.which("node"), "node is required to run the image checks")
    def test_image_checks_that_drive_a_features_own_code_pass_against_the_tree(self) -> None:
        # An image check that imports a feature's extension, and nothing from
        # node_modules, runs here too, with the feature's directory in place of
        # its path in the image: a change to the extension that breaks the
        # check fails before an image is built.
        features_dir = PROJECT_ROOT / "config" / "features"
        environment = {**os.environ, "TOKENCRATE_JUDGE_URL": services.JUDGE_URL, "TOKENCRATE_JUDGE_TIMEOUT_MS": "5000"}
        ran = []
        for manifest in sorted(features_dir.glob("*/feature.toml")):
            for command in tomllib.loads(manifest.read_text(encoding="utf-8")).get("check", []):
                if 'import("/opt/tokencrate/features/' not in command or "node_modules" in command:
                    continue
                ran.append(manifest.parent.name)
                local = command.replace("/opt/tokencrate/features/", f"{features_dir}/")
                with self.subTest(feature=manifest.parent.name, check=command[:80]):
                    run = subprocess.run(
                        ["bash", "-c", local], capture_output=True, text=True, env=environment, timeout=60, check=False
                    )
                    self.assertEqual(run.returncode, 0, run.stderr[-1500:])
        self.assertGreaterEqual(ran.count("guard"), 2)
        self.assertGreaterEqual(ran.count("judge"), 3)


if __name__ == "__main__":
    unittest.main()
