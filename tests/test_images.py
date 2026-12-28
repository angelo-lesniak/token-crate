"""When a start builds an image, from what, and under which name."""

from __future__ import annotations

import contextlib
import io
import re
import stat
import subprocess
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

from tests.support import SOURCE_ROOT, Scratch
from tokencrate import TokenCrateError, env, features, images
from tokencrate.engine import Engine

DOCKERFILE = """\
ARG BASE
FROM example.org/base:${BASE} AS one
# COPY commented/out /x
RUN true \\
    && echo \\
COPY not/an/instruction /x
COPY --chmod=0755 src/tool src/data /opt/
COPY --from=one /opt/tool /opt/again
FROM one AS last
copy src/data \\
    # COPY inside/comment /x
    /srv/data
"""
IMAGE = images.Image("tokencrate/x:1", "services/x/Dockerfile", (("BASE", "1"),), "last")


class FakeStore:
    """`Engine.command` against a store of one image: `image inspect`
    prints the label the last completed build gave it."""

    def __init__(self) -> None:
        self.label: str | None = None
        self.status = 0
        self.builds: list[tuple[str, ...]] = []
        # What a build saw: its Dockerfile, and each path of its context.
        self.dockerfile = ""
        self.context: dict[str, tuple[int, str]] = {}
        self.during: Callable[[], None] = lambda: None

    def command(self, *args: str, capture: bool = False, check: bool = True) -> subprocess.CompletedProcess:
        if args[0] == "image":
            return subprocess.CompletedProcess(args, 1 if self.label is None else 0, f"{self.label}\n", "")
        self.during()
        self.builds.append(args)
        self.dockerfile = Path(args[args.index("--file") + 1]).read_text()
        root = Path(args[-1])
        self.context = {
            str(path.relative_to(root)): (
                stat.S_IMODE(path.lstat().st_mode),
                str(path.readlink()) if path.is_symlink() else path.read_text() if path.is_file() else "",
            )
            for path in sorted(root.rglob("*"))
        }
        if not self.status:
            self.label = args[args.index("--label") + 1].partition("=")[2]
        return subprocess.CompletedProcess(args, self.status)


class BuildTests(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.root = self.scratch.root
        self.write(IMAGE.dockerfile, DOCKERFILE)
        self.write(".dockerignore", "*\n!src/\nsrc/*/node_modules\n")
        self.write("src/tool", "#!/bin/sh\n").chmod(0o755)
        self.write("src/data/a.txt", "a")
        self.write("src/data/deep/b.txt", "b")
        self.write("src/data/node_modules/left/over.js", "x")
        (self.root / "src/data/link").symlink_to("a.txt")
        (self.root / "src/data/empty").mkdir()
        self.engine = Engine("docker", env.load(self.root, self.scratch.environment()))
        self.store = FakeStore()
        self.engine.command = self.store.command

    def write(self, name: str, text: str) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def builds(self, image: images.Image = IMAGE) -> bool:
        """Whether a start builds now."""
        before = len(self.store.builds)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            images.build(self.engine, image)
        built = len(self.store.builds) > before
        self.assertEqual(out.getvalue(), f"Building the image {image.name}.\n" if built else "")
        return built

    def test_the_first_start_builds_and_the_next_one_does_not(self) -> None:
        self.assertTrue(self.builds())
        [words] = self.store.builds
        directory = Path(words[-1]).parent
        self.assertEqual(
            words,
            (
                "build",
                *("--file", str(directory / "Dockerfile"), "--tag", "tokencrate/x:1"),
                *("--label", f"{images.INPUTS_LABEL}={self.store.label}"),
                *("--build-arg", "BASE=1", "--target", "last"),
                str(directory / "context"),
            ),
        )
        self.assertRegex(self.store.label, "^[0-9a-f]{64}$")
        self.assertFalse(directory.exists(), "the build's copy of the context stayed")
        self.assertFalse(self.builds())

    def test_the_engine_gets_exactly_what_the_digest_covers(self) -> None:
        self.write("src/other", "not copied by the Dockerfile")
        self.builds()
        self.assertEqual(self.store.dockerfile, DOCKERFILE)
        files = {name: text for name, (_mode, text) in self.store.context.items() if text}
        self.assertEqual(
            files,
            {
                "src/tool": "#!/bin/sh\n",
                "src/data/a.txt": "a",
                "src/data/deep/b.txt": "b",
                "src/data/link": "a.txt",
            },
        )
        self.assertEqual(self.store.context["src/tool"][0], 0o755)
        self.assertIn("src/data/empty", self.store.context)

    def test_the_sources_are_those_of_the_instructions_that_read_the_context(self) -> None:
        self.assertEqual(images.copied(DOCKERFILE), ["src/tool", "src/data", "src/data"])
        self.assertEqual(images.copied("COPY ./src/ ../../etc /x"), ["src", "etc"])

    def test_every_input_rebuilds(self) -> None:
        data = self.root / "src/data"
        changes = {
            "the Dockerfile": lambda: self.write(IMAGE.dockerfile, DOCKERFILE + "RUN true\n"),
            "a copied file": lambda: self.write("src/tool", "#!/bin/bash\n"),
            "a file of a copied directory": lambda: self.write("src/data/deep/b.txt", "c"),
            "a new file": lambda: self.write("src/data/new", ""),
            "a renamed file": lambda: (data / "new").rename(data / "newer"),
            "a removed file": lambda: (data / "newer").unlink(),
            "a file's permissions": lambda: (data / "a.txt").chmod(0o755),
            "a link's target": lambda: ((data / "link").unlink(), (data / "link").symlink_to("deep")),
            "an empty directory": lambda: (data / "empty").rmdir(),
            "what .dockerignore lets in": lambda: self.write(".dockerignore", "*\n!src/\n"),
        }
        self.builds()
        for name, change in changes.items():
            with self.subTest(change=name):
                self.assertFalse(self.builds())
                change()
                self.assertTrue(self.builds())
        for image in (
            images.Image(IMAGE.name, IMAGE.dockerfile, (("BASE", "2"),), IMAGE.target),
            images.Image(IMAGE.name, IMAGE.dockerfile, IMAGE.arguments, "one"),
        ):
            with self.subTest(image=image):
                self.assertTrue(self.builds(image))
                self.assertTrue(self.builds())

    def test_what_reaches_no_image_does_not_rebuild(self) -> None:
        self.builds()
        self.write("src/data/node_modules/left/over.js", "y")
        self.write("src/other", "not copied by the Dockerfile")
        self.write("services/x/README", "beside the Dockerfile")
        (self.root / "src/data/a.txt").touch()
        self.assertFalse(self.builds())

    def test_the_modes_of_an_image_do_not_depend_on_the_umask_of_the_checkout(self) -> None:
        source = self.root / "src"
        paths = [path for path in (source, *source.rglob("*")) if not path.is_symlink()]
        for path in paths:
            path.chmod(path.stat().st_mode & 0o700)
        self.builds()
        modes = {name: mode for name, (mode, _text) in self.store.context.items() if name != "src/data/link"}
        plain = ("src/data/a.txt", "src/data/deep/b.txt")
        self.assertEqual(modes, {name: 0o644 if name in plain else 0o755 for name in modes})
        for path in paths:
            path.chmod(0o755 if path.stat().st_mode & 0o100 else 0o644)
        self.assertFalse(self.builds())

    def test_a_failed_or_interrupted_build_is_tried_again(self) -> None:
        self.store.status = 125
        for _ in range(2):
            with (
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(TokenCrateError, r"^building the image tokencrate/x:1 failed \(status 125\)$"),
            ):
                images.build(self.engine, IMAGE)
        self.assertEqual(len(self.store.builds), 2)
        self.store.status = 0
        with (
            mock.patch.object(self.store, "during", side_effect=KeyboardInterrupt),
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            images.build(self.engine, IMAGE)
        self.assertTrue(self.builds())

    def test_an_image_without_the_label_is_built(self) -> None:
        # Docker and Podman print an empty line for a label an image lacks.
        self.store.label = ""
        self.assertTrue(self.builds())

    def test_an_edit_during_a_build_reaches_the_next_image(self) -> None:
        # The build gets the text the label names, so the edit is a change
        # to the next start, and its undo is none.
        self.store.during = lambda: self.write("src/tool", "edited")
        self.assertTrue(self.builds())
        self.assertEqual(self.store.context["src/tool"][1], "#!/bin/sh\n")
        self.store.during = lambda: None
        self.write("src/tool", "#!/bin/sh\n")
        self.assertFalse(self.builds())
        self.write("src/tool", "edited")
        self.assertTrue(self.builds())

    def test_a_source_that_is_no_file_is_refused(self) -> None:
        # By its own reason, also where .dockerignore would leave it out.
        for source, named in (
            ("src/*.txt /x", "src/*.txt"),
            ("https://example.org/x /x", "https://example.org/x"),
            ("${WHERE} /x", "${WHERE}"),
            ('["src/tool", "/x"]', '["src/tool",'),
            ('--chmod=0755 ["src/tool","/x"]', '["src/tool","/x"]'),
            ("<<EOF /x\ntext\nEOF", "<<EOF"),
        ):
            with self.subTest(source=source):
                self.write(IMAGE.dockerfile, f"FROM base\nADD {source}\n")
                with self.assertRaises(TokenCrateError) as refused:
                    images.build(self.engine, IMAGE)
                self.assertEqual(
                    str(refused.exception), f"an image cannot copy {named}: only a plain path is supported"
                )
        self.write(".dockerignore", "*\n!src/\nsrc/data\n")
        for source in (".", "src/data", "services"):
            with self.subTest(source=source):
                self.write(IMAGE.dockerfile, f"FROM base\nCOPY {source} /x\n")
                with self.assertRaisesRegex(TokenCrateError, f"^an image cannot copy {source}: .dockerignore leaves"):
                    images.build(self.engine, IMAGE)
        self.assertEqual(self.store.builds, [])

    def test_an_unreadable_input_is_refused_by_name(self) -> None:
        def refused(path: str) -> None:
            with self.assertRaisesRegex(
                TokenCrateError, rf"^cannot read what the image tokencrate/x:1 is built from: .*{path} \("
            ):
                images.build(self.engine, IMAGE)

        (self.root / "src/tool").unlink()
        refused("src/tool")
        with mock.patch.object(images, "ignore_rule", side_effect=PermissionError(13, "denied", ".dockerignore")):
            refused(".dockerignore")
        (self.root / IMAGE.dockerfile).unlink()
        refused(IMAGE.dockerfile)
        self.assertEqual(self.store.builds, [])

    def test_an_ignore_pattern_outside_the_rules_is_refused(self) -> None:
        for pattern in ("src/[ab]", "!src/\\*"):
            with self.subTest(pattern=pattern):
                self.write(".dockerignore", f"*\n{pattern}\n")
                with self.assertRaisesRegex(TokenCrateError, "^.dockerignore: character classes and escapes are not"):
                    images.build(self.engine, IMAGE)

    def test_another_option_of_the_build_rebuilds(self) -> None:
        self.builds()
        shipped = images.build_arguments
        with mock.patch.object(images, "build_arguments", lambda *args: [*shipped(*args), "--squash"]):
            self.assertTrue(self.builds())
            self.assertEqual(self.store.builds[-1][-1], "--squash")
            self.assertFalse(self.builds())
        self.assertTrue(self.builds())

    def test_podman_keeps_the_dockerfiles_shell(self) -> None:
        self.engine.name = "podman"
        self.builds()
        self.assertEqual(self.store.builds[0][:3], ("build", "--format", "docker"))


class ImageTests(unittest.TestCase):
    """The four images of the checkout."""

    def setUp(self) -> None:
        self.scratch = Scratch()
        self.addCleanup(self.scratch.close)
        self.pins = env.load_pins(SOURCE_ROOT / "pins.env")

    def settings(self, **overrides: str) -> env.Settings:
        return env.load(self.scratch.root, self.scratch.environment(**overrides))

    def shipped(self) -> list[images.Image]:
        settings = self.settings()
        everything = [
            *features.select(settings.root, ",".join(features.catalog(settings.root))),
            features.load_ui(settings.root, "pi-web"),
        ]
        tag = features.render(settings.root, settings.build_dir, everything)
        return [
            images.llama(settings, "cuda"),
            images.llama(settings, "cpu"),
            images.agent(settings, tag),
            images.session_proxy(settings),
        ]

    def test_each_backend_has_the_image_of_its_pins(self) -> None:
        for backend in ("cuda", "vulkan", "rocm", "cpu"):
            with self.subTest(backend=backend):
                image = images.llama(self.settings(), backend)
                tag, digest = (self.pins[f"LLAMA_CPP_{backend.upper()}_{kind}"] for kind in ("TAG", "DIGEST"))
                self.assertEqual(image.name, f"tokencrate/llama:{tag}")
                self.assertEqual(image.arguments, (("LLAMA_CPP_TAG", tag), ("LLAMA_CPP_DIGEST", digest)))

    def test_a_pin_is_read_from_pins_env_alone(self) -> None:
        # Neither the shell nor .env can put another version into an image.
        (self.scratch.root / ".env").write_text("SQUID_VERSION=from-file\n")
        with contextlib.redirect_stderr(io.StringIO()):
            settings = self.settings(PI_VERSION="from-shell", NODE_TAG="from-shell", LLAMA_CPP_CPU_TAG="from-shell")
        for image in (images.llama(settings, "cpu"), images.agent(settings, "TAG"), images.session_proxy(settings)):
            self.assertNotIn("from-", str(image))
            for key, value in image.arguments:
                self.assertIn(value, self.pins.values(), key)

    def test_a_missing_pin_is_refused_by_name(self) -> None:
        path = self.scratch.root / "pins.env"
        path.write_text(re.sub(r"(?m)^SQUID_VERSION=.*\n", "", path.read_text()))
        with self.assertRaisesRegex(TokenCrateError, "^pins file must define SQUID_VERSION: "):
            images.session_proxy(self.settings())

    def test_every_build_argument_a_dockerfile_takes_is_passed(self) -> None:
        for image in self.shipped():
            with self.subTest(image=image.name):
                text = (self.scratch.root / image.dockerfile).read_text()
                self.assertEqual({key for key, _ in image.arguments}, set(re.findall(r"(?m)^ARG (\w+)$", text)))

    def test_every_shipped_context_is_readable_and_let_in(self) -> None:
        # The scratch checkout has no .dockerignore, so an image's sources
        # are read there whole; the shipped rules must drop none of them.
        ignored = images.ignore_rule((SOURCE_ROOT / images.IGNORE_FILE).read_text())
        for image in self.shipped():
            with self.subTest(image=image.name):
                sources = images.copied((self.scratch.root / image.dockerfile).read_text())
                self.assertTrue(sources)
                entries = images.read_context(self.scratch.root, sources)
                self.assertEqual([name for name in entries if ignored(name)], [])
        for path in (
            ".env",
            "README.md",
            "config/profiles/x.toml",
            "config/features/browser/node_modules",
            "config/features/browser/node_modules/playwright/index.js",
            "local/uis/mine/node_modules/x",
            "build/agents/pi/.staging-0123-x/Dockerfile",
            "build/models.ini",
        ):
            self.assertTrue(ignored(path), path)


if __name__ == "__main__":
    unittest.main()
