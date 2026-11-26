"""Features: manifest validation, the rendered Dockerfile stage, and the
files the entrypoint reads."""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path

from tokencrate import PROJECT_ROOT, TokenCrateError, env, features

BASE = "FROM node AS pi\nRUN true\n"
MANIFEST_TEMPLATE = """
schema = 1
description = "A tool"
check = []
apt = ["shellcheck", "python3"]
build = ["install -m 0755 wrapper /usr/local/bin/wrapper", "tool --version"]
pi_packages = ["node_modules/pi-thing"]
note = "tool is installed."

[npm]
omit_peer = true

[[asset]]
url = "https://example.invalid/tool-1.0.tar.gz"
sha256 = "{sha256}"
into = "/opt/tool"
strip = 1

[[asset]]
url = "https://example.invalid/helper"
sha512 = "{sha512}"
into = "/usr/local/bin/helper"
mode = "0755"

[env]
TOOL_HOME = "/opt/tool"
PATH = "/opt/tool/bin"

[pi_lens.lsp.servers.tool]
command = "tool-ls"
"""


class FeatureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="tokencrate-features-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        (self.root / "services" / "agents").mkdir(parents=True)
        (self.root / "services" / "agents" / "Dockerfile").write_text(BASE)

    def write_entry(
        self,
        name: str,
        manifest: str,
        *,
        private: bool = False,
        files: dict[str, str] | None = None,
        kind: str = "feature",
    ) -> Path:
        file_name, folder, _ = features.KINDS[kind]
        directory = self.root / ("local" if private else "config") / folder / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / file_name).write_text(manifest)
        for file_name, content in (files or {}).items():
            (directory / file_name).write_text(content)
        return directory

    def test_the_shipped_features_validate_and_render(self) -> None:
        # The tracked manifests only: a private entry under local/ is not the
        # gate's business.
        catalog = {
            path.parent.name: features.read_manifest(path.parent, f"config/features/{path.parent.name}")
            for path in sorted((PROJECT_ROOT / "config" / "features").glob(f"*/{features.MANIFEST}"))
        }
        uis = {
            path.parent.name: features.read_manifest(path.parent, f"config/uis/{path.parent.name}", "ui")
            for path in sorted((PROJECT_ROOT / "config" / "uis").glob(f"*/{features.UI_MANIFEST}"))
        }
        self.assertEqual(
            uis["pi-web"].ui, features.UiSpec("tokencrate-ui-pi-web", 8504, ".pi-web", 4224, "/?cwd={project}")
        )
        self.assertIsNone(catalog["coding"].ui)
        self.assertFalse(set(catalog) & set(uis), "a feature and a UI never share a name")
        base = (PROJECT_ROOT / "services" / "agents" / "Dockerfile").read_text()
        rendered = features.render_selection(base, [*catalog.values(), *uis.values()])
        for entry in catalog.values():
            self.assertIn(
                f"COPY config/features/{entry.name} /opt/tokencrate/features/{entry.name}\n", rendered.dockerfile
            )
        self.assertIn("COPY config/uis/pi-web /opt/tokencrate/uis/pi-web\n", rendered.dockerfile)
        self.assertIn("/opt/tokencrate/features/coding/node_modules/pi-lens\n", rendered.packages)
        self.assertIn("/opt/tokencrate/features/debug/piex-dap\n", rendered.packages)
        self.assertEqual(json.loads(rendered.pi_lens)["lsp"]["servers"]["ols"]["command"], "ols")
        for tool in ("effective_config", "project_report", "module_report"):
            self.assertIs(json.loads(rendered.pi_lens)["tools"][tool]["enabled"], False, tool)
        self.assertTrue(rendered.note.startswith(features.NOTE_HEADER))

    def test_a_manifest_renders_every_step_kind_in_order(self) -> None:
        self.write_entry(
            "tools",
            MANIFEST_TEMPLATE.format(sha256="ab" * 32, sha512="cd" * 64),
            files={"wrapper": "#!/bin/sh\n", "package.json": "{}", "package-lock.json": "{}"},
        )
        selected = features.select(self.root, "tools")
        rendered = features.render_selection(BASE, selected)
        text = rendered.dockerfile
        self.assertTrue(text.startswith(BASE.rstrip("\n")))
        stage = text[text.index("FROM pi AS agent") :]
        # Variables, packages, and assets come before the feature directory copy,
        # so a note or lockfile edit does not repeat the downloads.
        expected_order = [
            "ENV TOOL_HOME=/opt/tool \\\n    PATH=${PATH}:/opt/tool/bin\n",
            "apt-get install -y --no-install-recommends python3 shellcheck",
            'curl -fsSL -o /tmp/asset.tar.gz "https://example.invalid/tool-1.0.tar.gz"',
            f'echo "{"ab" * 32}  /tmp/asset.tar.gz" | sha256sum -c -',
            "tar -xzf /tmp/asset.tar.gz -C /opt/tool --strip-components=1",
            f'echo "{"cd" * 64}  /tmp/asset" | sha512sum -c -',
            "install -D -m 0755 /tmp/asset /usr/local/bin/helper",
            "COPY config/features/tools /opt/tokencrate/features/tools\n",
            "WORKDIR /opt/tokencrate/features/tools\n",
            # One layer: the build lines can remove what the install brought.
            'RUN ["/bin/bash", "-e", "-o", "pipefail", "-c", '
            '"npm ci --ignore-scripts --omit=peer\\nnpm audit signatures\\nnpm cache clean --force\\n'
            'install -m 0755 wrapper /usr/local/bin/wrapper\\ntool --version"]\n',
            "WORKDIR /\n",
            f"COPY build/agents/pi/{rendered.tag}/pi-packages.txt /opt/tokencrate/pi-packages.txt\n",
        ]
        position = 0
        for snippet in expected_order:
            found = stage.find(snippet, position)
            self.assertNotEqual(found, -1, f"missing or out of order: {snippet!r}")
            position = found + len(snippet)
        self.assertEqual(rendered.packages, "/opt/tokencrate/features/tools/node_modules/pi-thing\n")
        self.assertEqual(rendered.note, f"{features.NOTE_HEADER}\ntool is installed.\n")
        self.assertEqual(json.loads(rendered.pi_lens), {"lsp": {"servers": {"tool": {"command": "tool-ls"}}}})
        # The tag is a digest of the rendered files, so a changed base,
        # manifest, or renderer is a new image, and one tag is one content. A
        # feature's file that no rendered file carries (the wrapper is copied
        # by the build) leaves the tag alone; its content reaches the image through the
        # build context.
        self.assertEqual(rendered.tag, features.render_selection(BASE, selected).tag)
        self.assertNotEqual(rendered.tag, features.render_selection(BASE + "RUN false\n", selected).tag)
        renamed = dataclasses.replace(selected[0], note="tool is installed elsewhere.")
        self.assertNotEqual(rendered.tag, features.render_selection(BASE, [renamed]).tag)

    def test_build_script_preserves_comments_literals_and_failure_boundaries(self) -> None:
        cases = (
            (
                ["value=hello # an inline comment", 'printf "%s:%s\\n" "${#value}" "#literal"', "printf second"],
                0,
                "5:#literal\nsecond",
            ),
            (["false # stop here", "printf skipped"], 1, ""),
            (["false | true # pipefail applies", "printf skipped"], 1, ""),
        )
        for index, (lines, status, output) in enumerate(cases):
            with self.subTest(lines=lines):
                name = f"script-{index}"
                self.write_entry(
                    name, 'schema = 1\ndescription = "build script"\ncheck = []\nbuild = ' + json.dumps(lines)
                )
                rendered = features.render_feature(features.load_feature(self.root, name))
                command = next(line.removeprefix("RUN ") for line in rendered.splitlines() if line.startswith("RUN ["))
                result = subprocess.run(json.loads(command), capture_output=True, text=True)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(result.stdout, output)

    def test_render_writes_the_build_files_and_an_empty_selection_is_plain_pi(self) -> None:
        tag = features.render(self.root, self.root / "build", features.select(self.root, ""))
        output = self.root / "build" / "agents" / "pi" / tag
        self.assertEqual(len(tag), 12)
        self.assertEqual((output / "pi-packages.txt").read_text(), "")
        self.assertEqual((output / "AGENTS.md").read_text(), features.NOTE_HEADER + "\n")
        self.assertEqual((output / "pi-lens.json").read_text(), "{}\n")
        self.assertIn("FROM pi AS agent\n", (output / "Dockerfile").read_text())

    def test_a_rendered_selection_is_complete_or_absent_and_parallel_renders_agree(self) -> None:
        # The directory is renamed into place whole, so a reader never sees
        # a partial render, and a second render of the same selection finds
        # it done. Files the staging left behind are removed.
        selected = features.select(self.root, "")
        build = self.root / "build"
        tags = set()
        errors: list[BaseException] = []

        def render() -> None:
            try:
                tags.add(features.render(self.root, build, selected))
            except BaseException as error:
                errors.append(error)

        workers = [threading.Thread(target=render) for _ in range(8)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(errors, [])
        (tag,) = tags
        output = build / "agents" / "pi" / tag
        self.assertEqual(
            sorted(path.name for path in output.iterdir()),
            ["AGENTS.md", "Dockerfile", "checks", "pi-lens.json", "pi-packages.txt"],
        )
        self.assertEqual(output.stat().st_mode & 0o777, 0o755)
        self.assertEqual([path.name for path in output.parent.iterdir()], [tag])
        # A directory that exists is complete: nothing is rewritten.
        (output / "Dockerfile").write_text("kept\n")
        self.assertEqual(features.render(self.root, build, selected), tag)
        self.assertEqual((output / "Dockerfile").read_text(), "kept\n")
        # Without its Dockerfile the directory is someone's edit: the start
        # names it and deletes nothing; an empty one is rendered over.
        (output / "Dockerfile").unlink()
        with self.assertRaisesRegex(TokenCrateError, f"build/agents/pi/{tag} has no Dockerfile; remove the directory"):
            features.render(self.root, build, selected)
        self.assertEqual((output / "AGENTS.md").read_text(), features.NOTE_HEADER + "\n")
        shutil.rmtree(output)
        output.mkdir()
        self.assertEqual(features.render(self.root, build, selected), tag)
        self.assertIn("FROM pi AS agent\n", (output / "Dockerfile").read_text())

    def test_every_shipped_feature_declares_its_check_lines(self) -> None:
        # `check` is what smoke --agent runs for the feature; a shipped feature says
        # what it probes, or that nothing of it can be probed.
        for manifest in sorted((PROJECT_ROOT / "config" / "features").glob(f"*/{features.MANIFEST}")):
            self.assertIn("check", tomllib.loads(manifest.read_text(encoding="utf-8")), manifest)

    def test_the_pi_web_lockfile_pins_the_image_pi(self) -> None:
        # pi-web pins pi exactly and the UI links the image's pi in place of
        # the copy npm installs, so every pi package it depends on must be
        # PI_VERSION; the build stops on a mismatch, this says so before one.
        pi = env.load_pins(PROJECT_ROOT / "pins.env")["PI_VERSION"]
        lock = json.loads((PROJECT_ROOT / "config/uis/pi-web/package-lock.json").read_text(encoding="utf-8"))
        packages = lock["packages"]
        pins = {
            name: version
            for name, version in packages["node_modules/@agegr/pi-web"]["dependencies"].items()
            if name.startswith("@earendil-works/pi-")
        }
        self.assertIn("@earendil-works/pi-coding-agent", pins)
        self.assertEqual(pins, dict.fromkeys(pins, pi), "pi-web's pins must equal PI_VERSION in pins.env")
        installed = {path: entry["version"] for path, entry in packages.items() if "/@earendil-works/pi-" in path}
        self.assertEqual(installed, {f"node_modules/{name}": pi for name in pins}, "one copy of each, at PI_VERSION")

    def test_selection_names_must_exist_once_and_private_features_are_found(self) -> None:
        self.write_entry(
            "mine", 'schema = 1\ndescription = "private"\ncheck = []\napt = ["shellcheck"]\n', private=True
        )
        [selected] = features.select(self.root, "mine")
        self.assertEqual(selected.source, "local/features/mine")
        with self.assertRaisesRegex(TokenCrateError, "unknown feature: other"):
            features.select(self.root, "mine,other")
        # A hand-edited list: spaces, empty entries, and repeats change nothing.
        self.assertEqual([entry.name for entry in features.select(self.root, " mine,,mine ,")], ["mine"])
        with self.assertRaisesRegex(TokenCrateError, "unsafe feature name: '../x'"):
            features.select(self.root, "mine,../x")
        # Only the named manifests are read: a broken private feature does not
        # block a selection that does not name it.
        self.write_entry("broken", "not toml", private=True)
        self.assertEqual([entry.name for entry in features.select(self.root, "mine")], ["mine"])
        with self.assertRaisesRegex(TokenCrateError, "cannot read the manifest"):
            features.select(self.root, "broken")
        self.write_entry("mine", 'schema = 1\ndescription = "shadow"\ncheck = []\n')
        with self.assertRaisesRegex(TokenCrateError, "exists in both"):
            features.select(self.root, "mine")

    def test_ui_command_names_are_reserved_only_for_uis(self) -> None:
        head = 'schema = 1\ndescription = "private tools"\ncheck = []\n'
        for name in ("list", "stop", "logs"):
            with self.subTest(name=name):
                self.write_entry(name, head, private=True)
                self.assertIsNone(features.load_feature(self.root, name).ui)
                shutil.rmtree(self.root / "local" / "features" / name)
                self.write_entry(
                    name, head + '[ui]\ncommand = "demo-ui"\nport = 8080\nstate = ".demo"\n', private=True, kind="ui"
                )
                with self.assertRaisesRegex(TokenCrateError, f"UI name '{name}' is reserved for a ui command"):
                    features.load_ui(self.root, name)

    def test_a_ui_name_fits_its_container_names(self) -> None:
        head = 'schema = 1\ndescription = "private tools"\ncheck = []\n'
        ui = '[ui]\ncommand = "demo-ui"\nport = 8080\nstate = ".demo"\n'
        for name in ("custom.UI", "Custom", "forward-x", "under_score", "a" * 42):
            with self.subTest(name=name):
                self.write_entry(name, head, private=True)
                self.assertIsNone(features.load_feature(self.root, name).ui)
                shutil.rmtree(self.root / "local" / "features" / name)
                self.write_entry(name, head + ui, private=True, kind="ui")
                with self.assertRaisesRegex(TokenCrateError, "lowercase letters, digits, and hyphens"):
                    features.load_ui(self.root, name)
        self.write_entry("a" * 41, head + ui, private=True, kind="ui")
        self.assertIsNotNone(features.load_ui(self.root, "a" * 41).ui)

    def test_features_and_uis_stay_apart(self) -> None:
        head = 'schema = 1\ndescription = "x"\ncheck = []\n'
        ui = '[ui]\ncommand = "x"\nport = 8080\nstate = ".x"\n'
        self.write_entry("web-ui", head + ui, kind="ui")
        self.write_entry("tool", head)
        with self.assertRaisesRegex(
            TokenCrateError, "web-ui is a UI, not a feature; start it with: bash bin/tokencrate ui web-ui"
        ):
            features.select(self.root, "web-ui")
        with self.assertRaisesRegex(TokenCrateError, "tool is a feature, not a ui; select it with --features"):
            features.load_ui(self.root, "tool")
        with self.assertRaisesRegex(TokenCrateError, "a feature has no \\[ui\\] table"):
            features.read_manifest(self.write_entry("both", head + ui), "config/features/both")
        with self.assertRaisesRegex(TokenCrateError, "a UI needs a \\[ui\\] table"):
            features.read_manifest(self.write_entry("bare", head, kind="ui"), "config/uis/bare", "ui")
        self.write_entry("tool", head + ui, kind="ui")
        with self.assertRaisesRegex(TokenCrateError, "tool names both a feature and a UI"):
            features.load_feature(self.root, "tool")

    def test_manifests_are_validated(self) -> None:
        head = 'schema = 1\ndescription = "x"\ncheck = []\n'
        ui = '[ui]\ncommand = "x"\nport = 8080\nstate = ".x"\n'
        digest = "a" * 64
        tgz = f'[[asset]]\nurl = "https://x/y.tgz"\nsha256 = "{digest}"\ninto = "/opt/y"\n'
        zipped = f'[[asset]]\nurl = "https://x/y.zip"\nsha256 = "{digest}"\ninto = "/opt/y"\n'
        cases = {
            'schema = 2\ndescription = "x"\ncheck = []\n': "schema must be 1",
            "schema = 1\n": "description must be one non-empty line",
            'schema = 1\ndescription = "x\\nRUN evil"\ncheck = []\n': "description must be one non-empty line",
            head + "extra = 1\n": "unknown key",
            head + 'apt = ["Bad Name"]\n': "not a Debian package name",
            head + f'[[asset]]\nurl = "http://x/y.tgz"\nsha256 = "{digest}"\ninto = "/opt/y"\n': "https URL",
            head + f'[[asset]]\nurl = "https://x/y;id"\nsha256 = "{digest}"\ninto = "/opt/y"\n': "plain characters",
            head + '[[asset]]\nurl = "https://x/y.tgz"\ninto = "/opt/y"\n': "exactly one of sha256",
            head + f'[[asset]]\nurl = "https://x/y.tgz"\nsha256 = "{digest}"\ninto = "opt/y"\n': "absolute path",
            head + zipped + "strip = 1\n": "tar.gz assets only",
            head + tgz + 'mode = "0755"\n': "plain files only",
            head + 'pi_packages = ["../escape"]\n': "pi_packages entry must be a relative path",
            head + "pi_lens = 1\n": "pi_lens must be a table",
            head + "[pi_lens]\nsince = 2026-10-20\n": "may not contain TOML dates or times",
            head + '[env]\npath = "/x"\n': "not a variable name",
            head + '[env]\nX = "a b"\n': "may not contain whitespace",
            # An empty value renders `ENV PATH=${PATH}:`, and that trailing
            # entry is the working directory the entrypoint changed into.
            head + '[env]\nPATH = ""\n': "may not contain whitespace",
            head + "[npm]\nomit_peer = true\n": "npm needs package.json",
            head + 'build = ["a\\nb"]\n': "single non-empty shell lines",
            head + 'build = ["# a comment"]\n': "not comments",
            'schema = 1\ndescription = "x"\ncheck = ["# only a comment"]\n': "check lines must be single non-empty",
            head + '[ui]\ncommand = "x"\n': "command, port, and state, and at most host_port",
            head + '[ui]\ncommand = "x"\nport = 8080\n': "command, port, and state",
            head + ui + 'identity = [".x/server-id"]\n': "at most host_port",
            head + '[ui]\ncommand = "/usr/bin/x"\nport = 8080\nstate = ".x"\n': "program name without a path",
            head
            + '[ui]\ncommand = "x"\nport = 80\nstate = ".x"\n': "ui port must be an integer between 1024 and 65535",
            head + '[ui]\ncommand = "x"\nport = true\nstate = ".x"\n': "between 1024 and 65535",
            head + ui + "host_port = 80\n": "ui host_port must be an integer between 1024 and 65535",
            head + ui + 'path = "?cwd={project}"\n': "ui path must start with /",
            head + ui + 'path = "/#{project}"\n': "ui path must start with /",
            head + ui + 'path = "/{dir}"\n': "ui path must start with /",
            head + ui + "path = 1\n": "ui path must start with /",
            head + '[ui]\ncommand = "x"\nport = 8080\nstate = ".pi"\n': "not the agent's own",
            head + '[ui]\ncommand = "x"\nport = 8080\nstate = "a/b"\n': "one directory below the agent home",
            head + '[ui]\ncommand = "x"\nport = 8080\nstate = ""\n': "one directory below the agent home",
        }
        for index, (manifest, message) in enumerate(cases.items()):
            kind = "ui" if "[ui]" in manifest else "feature"
            directory = self.write_entry(f"case{index}", manifest, kind=kind)
            with self.subTest(message=message):
                with self.assertRaisesRegex(TokenCrateError, message):
                    features.read_manifest(directory, f"config/{features.KINDS[kind][1]}/case{index}", kind)

    def test_asset_credentials_are_refused_without_echoing_them(self) -> None:
        for url in ("https://user:secret@host/file", "https://user:secret@host/file?query"):
            with (
                self.subTest(url=url),
                self.assertRaisesRegex(TokenCrateError, "must not contain credentials") as caught,
            ):
                features.read_asset({"url": url}, "fixture")
            self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
