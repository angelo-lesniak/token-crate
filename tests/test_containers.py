"""The arguments a container and a volume are started with, whole, on both
engines; and that no description of a container leaves the hardening out."""

from __future__ import annotations

import unittest
from dataclasses import fields, replace

from tokencrate.containers import (
    PROXY_VARIABLES,
    Container,
    Host,
    Mount,
    Tmpfs,
    Volume,
    run_arguments,
    spec_digest,
    volume_arguments,
    volume_options,
)

PODMAN = Host("podman", "crate", 1001, 1002)
DOCKER = Host("docker", "crate", 1001, 1002)
MINIMAL = Container(name="crate-llama", image="tokencrate/llama:b1", role="llama")
FULL = Container(
    name="tokencrate-publish-x",
    image="docker.io/library/node:1@sha256:abc",
    role="publish",
    built=False,
    entrypoint="/bin/sh",
    command=("-c", "exec node"),
    network="publish",
    ports=((4300, 80), (4301, 8080)),
    environment=(("HOME", "/tmp"), ("EMPTY", "")),
    mounts=(
        Mount("/src/a.js", "/etc/a.js"),
        Mount("/src/a, b:c", "/project", read_only=False),
        Mount("crate-x-in", "/run/tc/in", volume=True),
        Mount("crate-x-proxy", "/run/tc/proxy", read_only=False, volume=True),
    ),
    tmpfs=(Tmpfs("/tmp", "16m"), Tmpfs("/home/agent", "256m", mode="0750", exec=True, owned=True)),
    labels=(("io.tokencrate.session", "x"),),
    pids_limit=512,
    memory="8g",
    seccomp="/src/seccomp.json",
    sysctls=("net.ipv4.ip_unprivileged_port_start=0",),
    devices=("nvidia.com/gpu=all",),
    groups=("keep-groups",),
    restart="unless-stopped",
    stop_timeout=60,
    workdir="/project",
    hostname="localhost",
)


def full_arguments(host: Host, identity: list[str], network: str, owner: str, unset: tuple[str, ...]) -> list[str]:
    """FULL's whole argument list, given the four parts the engines spell apart."""
    return [
        *("run", "--detach", "--rm", "--tty", "--interactive"),
        *("--label", f"io.tokencrate.spec={spec_digest(host, FULL, 'sha256:1')}"),
        *("--name", "tokencrate-publish-x"),
        *("--init", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges"),
        *("--security-opt", "label=disable"),
        *("--user", "1001:1002", *identity),
        *("--security-opt", "seccomp=/src/seccomp.json"),
        *("--pull", "missing", "--restart", "unless-stopped"),
        *("--pids-limit", "512", "--memory", "8g", "--stop-timeout", "60"),
        *("--network", network, "--publish", "127.0.0.1:4300:80", "--publish", "127.0.0.1:4301:8080"),
        *("--sysctl", "net.ipv4.ip_unprivileged_port_start=0"),
        *("--device", "nvidia.com/gpu=all", "--group-add", "keep-groups"),
        *("--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777,size=16m"),
        *("--tmpfs", f"/home/agent:rw,exec,nosuid,nodev,mode=0750,{owner},size=256m"),
        *("--mount", "type=bind,source=/src/a.js,target=/etc/a.js,readonly"),
        *("--mount", 'type=bind,"source=/src/a, b:c",target=/project'),
        *("--volume", "crate-x-in:/run/tc/in:ro", "--volume", "crate-x-proxy:/run/tc/proxy:rw"),
        *(argument for name in unset for argument in ("--env", f"{name}=")),
        *("--env", "HOME=/tmp", "--env", "EMPTY="),
        *("--label", "io.tokencrate.session=x"),
        *("--label", "io.tokencrate.project=crate", "--label", "io.tokencrate.role=publish"),
        *("--workdir", "/project", "--hostname", "localhost", "--entrypoint", "/bin/sh"),
        *("docker.io/library/node:1@sha256:abc", "-c", "exec node"),
    ]


def values(arguments: list[str], flag: str) -> list[str]:
    return [after for argument, after in zip(arguments, arguments[1:], strict=False) if argument == flag]


class RunArgumentsTests(unittest.TestCase):
    maxDiff = None

    def test_a_container_that_uses_every_field(self) -> None:
        # A new field has to join FULL, and so the lists below.
        for field in fields(Container):
            self.assertNotEqual(getattr(FULL, field.name), field.default, field.name)
        started = {"detach": True, "remove": True, "tty": True, "stdin": True}
        self.assertEqual(
            run_arguments(PODMAN, FULL, "sha256:1", **started),
            full_arguments(
                PODMAN,
                ["--userns", "keep-id:uid=1001,gid=1002", "--sdnotify", "ignore", "--http-proxy=false"],
                "pasta",
                "U",
                (),
            ),
        )
        self.assertEqual(
            run_arguments(DOCKER, FULL, "sha256:1", **started),
            full_arguments(DOCKER, [], "crate_pub", "uid=1001,gid=1002", PROXY_VARIABLES),
        )

    def test_no_field_removes_the_hardening(self) -> None:
        for host in (PODMAN, DOCKER):
            for field in fields(Container):
                container = replace(MINIMAL, **{field.name: getattr(FULL, field.name)})
                arguments = run_arguments(host, container, "")
                with self.subTest(engine=host.engine, field=field.name):
                    self.assertIn("--init", arguments)
                    self.assertIn("--read-only", arguments)
                    self.assertEqual(values(arguments, "--cap-drop"), ["ALL"])
                    self.assertEqual(values(arguments, "--user"), ["1001:1002"])
                    self.assertIn("no-new-privileges", values(arguments, "--security-opt"))
                    self.assertEqual(len(values(arguments, "--pids-limit")), 1)
                    for option in values(arguments, "--security-opt"):
                        fixed = ("no-new-privileges", "label=disable")
                        self.assertTrue(option in fixed or option.startswith("seccomp=/"), option)

    def test_docker_adds_no_proxy_of_the_users(self) -> None:
        # A value the container sets itself stays, once.
        proxied = replace(MINIMAL, environment=(("HTTPS_PROXY", "http://127.0.0.1:3128"),))
        found = values(run_arguments(DOCKER, proxied, ""), "--env")
        self.assertEqual(len(found), 10)
        self.assertEqual([value for value in found if not value.endswith("=")], ["HTTPS_PROXY=http://127.0.0.1:3128"])

    def test_a_built_image_is_never_pulled(self) -> None:
        for host in (PODMAN, DOCKER):
            self.assertEqual(values(run_arguments(host, MINIMAL, ""), "--pull"), ["never"])

    def test_the_network_of_each_kind(self) -> None:
        for host, expected in ((PODMAN, ["none", "pasta", "pasta"]), (DOCKER, ["none", "crate_pub", "crate_out"])):
            found = [
                values(run_arguments(host, replace(MINIMAL, network=network), ""), "--network")[0]
                for network in ("none", "publish", "out")
            ]
            self.assertEqual(found, expected)
        self.assertEqual(MINIMAL.network, "none")
        for host in (PODMAN, DOCKER):
            with self.assertRaises(KeyError):
                run_arguments(host, replace(MINIMAL, network="host"), "")

    def test_a_value_that_would_undo_a_promise_is_refused(self) -> None:
        refused = {
            "seccomp": ("unconfined", "seccomp.json"),
            "pids_limit": (0, -1),
            "labels": tuple(
                ((f"io.tokencrate.{name}", "other"),) for name in ("project", "role", "spec", "spec=other")
            ),
            "mounts": tuple((Mount(source, "/x", volume=True),) for source in ("/etc", "./a", "../a", "a:/b", "")),
        }
        for field, given in refused.items():
            for value in given:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    replace(MINIMAL, **{field: value})

    def test_the_spec_changes_with_the_container_and_its_image_only(self) -> None:
        spec = spec_digest(PODMAN, MINIMAL, "sha256:1")
        self.assertEqual(spec, spec_digest(PODMAN, replace(MINIMAL), "sha256:1"))
        for flag in ("detach", "remove", "tty", "stdin"):
            self.assertIn(
                f"io.tokencrate.spec={spec}", run_arguments(PODMAN, MINIMAL, "sha256:1", **{flag: True}), flag
            )
        self.assertNotEqual(spec, spec_digest(PODMAN, MINIMAL, "sha256:2"))
        for field in fields(Container):
            changed = replace(MINIMAL, **{field.name: getattr(FULL, field.name)})
            self.assertNotEqual(spec, spec_digest(PODMAN, changed, "sha256:1"), field.name)


class VolumeArgumentsTests(unittest.TestCase):
    def test_a_volume_is_a_small_private_tmpfs_of_the_host_user(self) -> None:
        volume = Volume("crate-x-in", labels=(("io.tokencrate.session", "x"),))
        for host, owner in ((PODMAN, "uid=0,gid=0"), (DOCKER, "uid=1001,gid=1002")):
            options = f"{owner},mode=0700,size=1m,nosuid,nodev,noexec"
            self.assertEqual(
                volume_arguments(host, volume),
                [
                    *("volume", "create", "--label", "io.tokencrate.session=x"),
                    *("--label", "io.tokencrate.project=crate"),
                    *("--opt", "type=tmpfs", "--opt", "device=tmpfs", "--opt", f"o={options}", "crate-x-in"),
                ],
            )
            self.assertEqual(volume_options(host), {"type": "tmpfs", "device": "tmpfs", "o": options})


if __name__ == "__main__":
    unittest.main()
