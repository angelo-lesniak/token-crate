"""Unit tests for the host doctor: the judgement on hand-built facts, the
report of run(), and gather() against a controlled PATH with fake tools."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import os
import shutil
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import SOURCE_ROOT, free_port
from tokencrate import TokenCrateError, devices, doctor, env, features, keyfiles
from tokencrate.doctor import AmdFacts, Finding, HostFacts, NvidiaFacts, SetProblem, StorageFact
from tokencrate.engine import Engine, EngineFacts, Selection
from tokencrate.env import HostPath

MIN_DRIVER_MAJOR = 580
DEVICE = "nvidia.com/gpu=all"
NOTE = "       CDI checks read configuration only; the first up and bash bin/tokencrate smoke prove device resolution."
MODELS = HostPath("the weights directory", Path("/srv/models"), writable=True)
AGENTS = HostPath("the agents directory", Path("/srv/agents"), writable=True)
SKILLS = HostPath("the skills directory", Path("/srv/skills"), writable=True)
LOCAL_SKILLS = HostPath("the private skills directory", Path("/srv/local-skills"))
STORAGE = [StorageFact(place, True, True) for place in (MODELS, AGENTS, SKILLS, LOCAL_SKILLS)]


def podman_facts(**changes: object) -> EngineFacts:
    facts = EngineFacts(
        name="podman",
        present=True,
        version_line="podman version 6.1.0-fake",
        reachable=True,
        provider="podman-compose version 1.6.0-fake",
        rootless="true",
        runtime="crun",
        keeps_cdi=True,
    )
    return dataclasses.replace(facts, **changes)


def docker_facts(**changes: object) -> EngineFacts:
    facts = EngineFacts(
        name="docker",
        present=True,
        version_line="Docker version 29.0.0-fake",
        reachable=True,
        provider="Docker Compose version v2.40.0-fake",
        server_version="29.0.0",
    )
    return dataclasses.replace(facts, **changes)


def healthy_facts(**changes: object) -> HostFacts:
    """The host of the healthy case: rootless Podman with crun and
    podman-compose, a 32 GB card on a new driver, CDI in place."""
    facts = HostFacts(
        git_present=True,
        uname="Linux x86_64",
        engine=podman_facts(),
        nvidia=NvidiaFacts("610.57.04", 32607, 31000, "Fake RTX 5090"),
        nvidia_ctk_present=True,
        cdi_devices=[DEVICE],
        cdi_spec_driver=None,
        ram_kb=65832904,
        storage=list(STORAGE),
        port="4208",
        port_in_use=False,
        own_container_holds_port=False,
    )
    return dataclasses.replace(facts, **changes)


MIB = 1 << 20
# The validation host's Radeon 610M (amd-facts-20261127T152218Z): a 512 MiB
# carve-out and 46.7 GiB of GTT, idle; and a 16 GB discrete card.
RADEON_610M = devices.AmdMemory(512 * MIB, 470 * MIB, 47794 * MIB, 397 * MIB, True)
DISCRETE = devices.AmdMemory(16368 * MIB, 600 * MIB, 32768 * MIB, 50 * MIB, False)
VULKAN_REASON = "LLM_AMD_BACKEND=auto, and the ROCm image is not built for gfx1036"


def amd_facts(**changes: object) -> AmdFacts:
    facts = AmdFacts(
        node="/dev/dri/renderD128",
        driver="amdgpu",
        gfx_target="gfx1036",
        memory=RADEON_610M,
        backend="vulkan",
        reason=VULKAN_REASON,
    )
    return dataclasses.replace(facts, **changes)


def amd_host(**changes: object) -> HostFacts:
    """The healthy host without its NVIDIA card, as the validation host
    reports its memory (93.35 GiB, 64 GiB available), with the 610M."""
    defaults = {
        "nvidia": None,
        "nvidia_ctk_present": False,
        "cdi_devices": [],
        "ram_kb": 97883376,
        "ram_available_kb": 65563 * 1024,
        "amd": amd_facts(),
    }
    return healthy_facts(**(defaults | changes))


def evaluate(
    facts: HostFacts,
    *,
    llama: str = "nvidia",
    judge: str = "nvidia",
    min_driver_major: int = MIN_DRIVER_MAJOR,
    required_vram_gib: int | None = None,
    required_ram_gib: int | None = None,
    profile: str | None = None,
    build_wait: str | None = None,
    device: str = DEVICE,
) -> list[str]:
    """The findings rendered the way run() prints them."""
    findings = doctor.evaluate(
        facts,
        devices={"llama": llama, "judge": judge},
        min_driver_major=min_driver_major,
        required_vram_gib=required_vram_gib,
        required_ram_gib=required_ram_gib,
        profile=profile,
        build_wait=build_wait,
        device=device,
    )
    return [doctor.format_finding(finding) for finding in findings]


def failures(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("[fail] ")]


def warnings(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("[warn] ")]


class EvaluateTests(unittest.TestCase):
    def test_healthy_podman_host_passes_every_check(self) -> None:
        lines = evaluate(healthy_facts(), required_vram_gib=24, required_ram_gib=1)
        self.assertEqual(failures(lines), [])
        self.assertEqual(warnings(lines), [])
        self.assertEqual(lines[0], "[ok] devices: llama on nvidia")
        for expected in (
            "[ok] git is available",
            "[ok] Linux on x86-64",
            "[ok] podman version 6.1.0-fake",
            "[ok] podman engine is reachable",
            "[ok] podman-compose version 1.6.0-fake",
            "[ok] Podman 6 meets the validated minimum (6)",
            "[ok] Podman engine is rootless",
            "[ok] Podman uses crun",
            "[ok] the Podman compose provider keeps CDI device requests",
            "[ok] NVIDIA GPU: Fake RTX 5090, driver 610.57.04, 32607 MiB",
            "[ok] NVIDIA driver 610.57.04 satisfies the pinned minimum major 580",
            "[ok] GPU memory 32 GiB covers the profile requirement of 24 GiB",
            "[ok] system memory 63 GiB covers the profile requirement of 1 GiB",
            "[ok] the CDI configuration lists the requested NVIDIA device: nvidia.com/gpu=all",
            NOTE,
            "[ok] the weights directory exists: /srv/models",
            "[ok] the private skills directory exists: /srv/local-skills",
        ):
            self.assertIn(expected, lines)

    def test_findings_follow_the_report_order(self) -> None:
        lines = evaluate(healthy_facts(), profile="qwen3.8-27b-q4-mtp-2x128k", required_vram_gib=24, required_ram_gib=1)
        order = [
            "[ok] devices: llama on nvidia",
            "[ok] checking host requirements of profile qwen3.8-27b-q4-mtp-2x128k",
            "[ok] git is available",
            "[ok] podman version 6.1.0-fake",
            "[ok] NVIDIA GPU: Fake RTX 5090, driver 610.57.04, 32607 MiB",
            "[ok] system memory 63 GiB covers the profile requirement of 1 GiB",
            "[ok] the CDI configuration lists the requested NVIDIA device: nvidia.com/gpu=all",
            NOTE,
            "[ok] the weights directory exists: /srv/models",
        ]
        self.assertEqual([line for line in lines if line in order], order)

    def test_a_profile_that_waits_for_a_newer_build_warns_after_its_line(self) -> None:
        wait = "waits for an unreleased llama.cpp build (pinned: b10920)"
        lines = evaluate(healthy_facts(), profile="glm", required_vram_gib=24, build_wait=wait)
        self.assertEqual(failures(lines), [])
        self.assertEqual(warnings(lines), [f"[warn] profile glm {wait}; up leaves it out of the router"])
        self.assertEqual(
            lines.index(warnings(lines)[0]), lines.index("[ok] checking host requirements of profile glm") + 1
        )

    def test_the_profile_line_is_absent_without_a_profile(self) -> None:
        lines = evaluate(healthy_facts())
        self.assertFalse(any("checking host requirements" in line for line in lines))
        self.assertFalse(any("profile requirement" in line for line in lines))

    def test_docker_compose_plugin_under_podman_fails_when_the_gpu_is_wanted(self) -> None:
        facts = healthy_facts(engine=podman_facts(provider="Docker Compose version v2.40.0-fake", keeps_cdi=False))
        lines = evaluate(facts)
        self.assertEqual(
            failures(lines),
            [
                "[fail] the Podman compose provider is the Docker Compose plugin, which drops CDI GPU devices; "
                "install podman-compose, or set LLM_DEVICE (and LLM_JUDGE_DEVICE with the judge server) to amd or cpu"
            ],
        )

    def test_docker_compose_plugin_under_podman_warns_when_the_gpu_is_off(self) -> None:
        facts = healthy_facts(engine=podman_facts(provider="Docker Compose version v2.40.0-fake", keeps_cdi=False))
        lines = evaluate(facts, llama="cpu", judge="cpu")
        self.assertEqual(failures(lines), [])
        self.assertEqual(
            warnings(lines),
            [
                "[warn] the Podman compose provider is the Docker Compose plugin, which drops CDI GPU devices "
                "(no model service runs on nvidia, so this only matters later)",
            ],
        )

    def test_rootful_podman_fails(self) -> None:
        lines = evaluate(healthy_facts(engine=podman_facts(rootless="false")))
        self.assertEqual(failures(lines), ["[fail] the supported Podman path requires a rootless engine"])

    def test_podman_without_crun_fails_and_names_the_runtime(self) -> None:
        lines = evaluate(healthy_facts(engine=podman_facts(runtime="runc")))
        self.assertEqual(failures(lines), ["[fail] rootless Podman with keep-id requires crun (detected: runc)"])
        lines = evaluate(healthy_facts(engine=podman_facts(rootless="", runtime="")))
        self.assertIn("[fail] rootless Podman with keep-id requires crun (detected: unknown)", lines)

    def test_podman_6_2_0_fails_on_the_gpu_path_only(self) -> None:
        broken = podman_facts(version_line="podman version 6.2.0")
        self.assertEqual(
            failures(evaluate(healthy_facts(engine=broken))),
            [
                "[fail] Podman 6.2.0 cannot start a rootless container with an NVIDIA CDI device "
                "(crun: mount_setattr: Operation not permitted); use Podman 6.1 or 6.2.1"
            ],
        )
        self.assertEqual(failures(evaluate(healthy_facts(engine=broken, nvidia=None), llama="cpu", judge="cpu")), [])
        fixed = podman_facts(version_line="podman version 6.2.1")
        self.assertEqual(failures(evaluate(healthy_facts(engine=fixed))), [])

    def test_docker_skips_the_podman_only_checks(self) -> None:
        lines = evaluate(healthy_facts(engine=docker_facts()))
        self.assertEqual(failures(lines), [])
        self.assertIn("[ok] Docker version 29.0.0-fake", lines)
        self.assertIn("[ok] docker engine is reachable", lines)
        self.assertIn("[ok] Docker Compose version v2.40.0-fake", lines)
        self.assertIn(
            "[ok] Docker Engine 29.0.0 meets the validated minimum (29)",
            lines,
        )
        self.assertFalse(any("Podman" in line for line in lines))

    def test_docker_older_than_29_warns(self) -> None:
        for version in ("28.5.1", ""):
            lines = evaluate(healthy_facts(engine=docker_facts(server_version=version)))
            self.assertEqual(failures(lines), [])
            self.assertIn(
                f"[warn] Docker Engine {version or 'unknown'} is older than 29, "
                "which is the oldest version TokenCrate is validated on",
                lines,
            )

    def test_engine_block_stops_at_the_first_missing_piece(self) -> None:
        lines = evaluate(healthy_facts(engine=podman_facts(present=False)))
        self.assertEqual(failures(lines), ["[fail] podman was not found"])
        self.assertNotIn("[ok] podman version 6.1.0-fake", lines)

        lines = evaluate(healthy_facts(engine=podman_facts(reachable=False)))
        self.assertEqual(failures(lines), ["[fail] podman engine is not reachable"])
        # The cause the engine gave is the difference between a dead end and a fix.
        lines = evaluate(healthy_facts(engine=podman_facts(reachable=False, error="cannot connect to Podman")))
        self.assertEqual(failures(lines), ["[fail] podman engine is not reachable: cannot connect to Podman"])
        self.assertIn("[ok] podman version 6.1.0-fake", lines)

        lines = evaluate(healthy_facts(engine=podman_facts(provider="")))
        self.assertEqual(failures(lines), ["[fail] podman has no working Compose provider"])
        self.assertIn("[ok] podman engine is reachable", lines)
        self.assertNotIn("[ok] Podman engine is rootless", lines)

    def test_no_usable_engine_reports_every_present_candidate(self) -> None:
        candidates = [podman_facts(reachable=False), docker_facts(provider="")]
        lines = evaluate(healthy_facts(engine=None, candidates=candidates))
        self.assertEqual(
            failures(lines),
            [
                "[fail] neither Podman nor Docker has both a reachable engine and Compose provider",
                "[fail] podman engine is not reachable",
                "[fail] docker has no working Compose provider",
            ],
        )
        self.assertIn("[ok] Docker version 29.0.0-fake", lines)
        self.assertIn("[ok] docker engine is reachable", lines)

    def test_unsupported_container_engine_fails(self) -> None:
        lines = evaluate(healthy_facts(engine=None, unsupported_engine="containerd", cdi_spec_driver="600.00.01"))
        self.assertEqual(failures(lines), ["[fail] unsupported CONTAINER_ENGINE=containerd"])
        self.assertFalse(any("CDI spec references" in line for line in lines))

    def test_auto_detected_engine_is_reported_as_reachable(self) -> None:
        lines = evaluate(healthy_facts(engine=podman_facts()), required_vram_gib=24)
        self.assertEqual(failures(lines), [])
        self.assertIn("[ok] podman engine is reachable", lines)
        self.assertIn("[ok] Podman uses crun", lines)

    def test_old_driver_fails_against_the_pinned_minimum(self) -> None:
        lines = evaluate(
            healthy_facts(nvidia=NvidiaFacts("570.12", 32607, 31000, "Fake RTX 5090")), min_driver_major=580
        )
        self.assertEqual(
            failures(lines),
            ["[fail] NVIDIA driver 570.12 is older than the pinned minimum major 580 (CUDA_MIN_DRIVER_MAJOR)"],
        )

    def test_unparseable_driver_version_counts_as_too_old(self) -> None:
        lines = evaluate(healthy_facts(nvidia=NvidiaFacts("N/A", 32607, 31000, "Fake")))
        self.assertIn(
            "[fail] NVIDIA driver N/A is older than the pinned minimum major 580 (CUDA_MIN_DRIVER_MAJOR)", lines
        )

    def test_a_24_gb_card_covers_a_24_gib_profile(self) -> None:
        # The card reports 24564 MiB; half a GiB of slack makes it cover 24 GiB.
        # The free-memory check also leaves room for the driver and the desktop.
        lines = evaluate(
            healthy_facts(nvidia=NvidiaFacts("610.57.04", 24564, 22000, "Fake RTX 4090")), required_vram_gib=24
        )
        self.assertEqual(failures(lines), [])
        self.assertIn("[ok] GPU memory 24 GiB covers the profile requirement of 24 GiB", lines)
        self.assertEqual(
            warnings(lines),
            [
                "[warn] only 21 GiB of GPU memory is free right now, below the profile requirement of 24 GiB "
                "(close other GPU programs)"
            ],
        )
        lines = evaluate(
            healthy_facts(nvidia=NvidiaFacts("610.57.04", 24564, 23200, "Fake RTX 4090")), required_vram_gib=24
        )
        self.assertEqual(warnings(lines), [])

    def test_small_gpu_fails_and_blames_no_other_program(self) -> None:
        lines = evaluate(
            healthy_facts(nvidia=NvidiaFacts("610.57.04", 16384, 16000, "Fake RTX 5070")), required_vram_gib=24
        )
        self.assertEqual(
            failures(lines),
            ["[fail] GPU memory 16 GiB is below the profile requirement of 24 GiB; choose a smaller profile"],
        )
        self.assertEqual(warnings(lines), [])

    def test_an_idle_card_does_not_warn_about_free_memory(self) -> None:
        # A 32 GB card with only the driver and a desktop on it has 31025 to
        # 31374 MiB free, less than a profile that takes the whole card asks for.
        for free in (31025, 31374):
            idle = NvidiaFacts("610.57.04", 32607, free, "Fake RTX 5090")
            for judge, vram in ((True, 28), (False, 31), (False, 32)):
                with self.subTest(free=free, judge=judge, vram=vram):
                    lines = evaluate(healthy_facts(nvidia=idle, judge_server=judge), required_vram_gib=vram)
                    self.assertEqual((failures(lines), warnings(lines)), ([], []))

    def test_the_free_memory_warning_starts_where_another_program_matters(self) -> None:
        # A profile that takes the whole card warns once more than 2 GiB is
        # taken; a smaller one only when its own requirement is not free.
        for judge, vram, limit in ((True, 28, 32607 - 2048), (False, 32, 32607 - 2048), (False, 24, 24064)):
            for free, warned in ((limit - 1, 1), (limit, 0)):
                with self.subTest(judge=judge, vram=vram, free=free):
                    gpu = NvidiaFacts("610.57.04", 32607, free, "Fake RTX 5090")
                    lines = evaluate(healthy_facts(nvidia=gpu, judge_server=judge), required_vram_gib=vram)
                    self.assertEqual(len(warnings(lines)), warned)

    def test_the_judge_server_adds_its_memory_to_the_profile_requirement(self) -> None:
        # A 32 GB card: 28 GiB fits with the judge's 4 GiB, 29 GiB does not.
        lines = evaluate(healthy_facts(judge_server=True), required_vram_gib=28)
        self.assertEqual(failures(lines), [])
        self.assertIn(
            "[ok] GPU memory 32 GiB covers the profile requirement of 28 GiB plus 4 GiB for the judge server", lines
        )
        lines = evaluate(healthy_facts(judge_server=True), required_vram_gib=29)
        self.assertEqual(
            failures(lines),
            [
                "[fail] GPU memory 32 GiB is below the profile requirement of 29 GiB plus 4 GiB for the judge "
                "server; choose a profile of 28 GiB or less or set LLM_JUDGE_DEVICE=cpu or LLM_JUDGE_SERVER=false"
            ],
        )
        self.assertEqual(failures(evaluate(healthy_facts(judge_server=False), required_vram_gib=29)), [])

    def test_a_judge_on_another_device_leaves_the_card_to_the_profile(self) -> None:
        lines = evaluate(healthy_facts(judge_server=True), judge="cpu", required_vram_gib=31)
        self.assertEqual(failures(lines), [])
        self.assertEqual(lines[0], "[ok] devices: llama on nvidia, judge on cpu")
        self.assertIn("[ok] GPU memory 32 GiB covers the profile requirement of 31 GiB", lines)
        # A judge alone on the card is checked against its own memory, and
        # the profile on the CPU needs none of it.
        lines = evaluate(healthy_facts(judge_server=True), llama="cpu", required_vram_gib=31)
        self.assertEqual(failures(lines), [])
        self.assertEqual(lines[0], "[ok] devices: llama on cpu, judge on nvidia")
        self.assertIn("[ok] GPU memory 32 GiB covers the judge server's 4 GiB", lines)
        small = NvidiaFacts("610.57.04", 3072, 3072, "Fake small card")
        lines = evaluate(healthy_facts(nvidia=small, judge_server=True), llama="cpu")
        self.assertEqual(
            failures(lines),
            [
                "[fail] GPU memory 3 GiB is below the judge server's 4 GiB; "
                "set LLM_JUDGE_DEVICE=cpu or LLM_JUDGE_SERVER=false"
            ],
        )
        # The judge counts only when its service is on.
        lines = evaluate(healthy_facts(nvidia=None, nvidia_ctk_present=False, cdi_devices=[]), llama="cpu")
        self.assertEqual((failures(lines), lines[0]), ([], "[ok] devices: llama on cpu; the NVIDIA checks are skipped"))

    def test_busy_gpu_warns_but_passes(self) -> None:
        lines = evaluate(
            healthy_facts(nvidia=NvidiaFacts("610.57.04", 32607, 8000, "Fake RTX 5090")), required_vram_gib=24
        )
        self.assertEqual(failures(lines), [])
        self.assertEqual(
            warnings(lines),
            [
                "[warn] only 8 GiB of GPU memory is free right now, below the profile requirement of 24 GiB "
                "(close other GPU programs)"
            ],
        )
        # The stack's own model holds that memory: an `up` on a running stack
        # does not warn about it, and the total still has to cover the profile.
        busy = NvidiaFacts("610.57.04", 32607, 8000, "Fake RTX 5090")
        self.assertEqual(
            warnings(evaluate(healthy_facts(nvidia=busy, own_model_service_running=True), required_vram_gib=24)), []
        )
        lines = evaluate(healthy_facts(nvidia=busy, own_model_service_running=True), required_vram_gib=33)
        self.assertEqual(
            failures(lines),
            ["[fail] GPU memory 32 GiB is below the profile requirement of 33 GiB; choose a smaller profile"],
        )

    def test_unknown_gpu_memory_skips_the_memory_checks(self) -> None:
        lines = evaluate(healthy_facts(nvidia=NvidiaFacts("610.57.04", None, None, "Fake")), required_vram_gib=24)
        self.assertIn("[ok] NVIDIA GPU: Fake, driver 610.57.04, memory unknown", lines)
        self.assertFalse(any("GPU memory" in line for line in lines))

    def test_missing_gpu_stack_fails_when_the_gpu_is_wanted(self) -> None:
        # The line keeps what nvidia-smi said, the way the engine lines do.
        cause = "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver."
        facts = healthy_facts(nvidia=None, nvidia_error=cause, nvidia_ctk_present=False, cdi_devices=[])
        lines = evaluate(facts)
        self.assertEqual(
            failures(lines),
            [
                f"[fail] nvidia-smi found no NVIDIA GPU: {cause}; the supported GPU path is unavailable; "
                "to run pi on cloud models only, set LLM_MODEL_SERVER=false in .env and start it with --cloud and the "
                "provider's allowlist (--cloud anthropic)",
                "[fail] nvidia-ctk was not found; install the NVIDIA Container Toolkit and generate CDI devices",
            ],
        )

    def test_the_gpu_and_cdi_checks_are_skipped_when_the_gpu_is_off(self) -> None:
        lines = evaluate(healthy_facts(nvidia=None, nvidia_ctk_present=False, cdi_devices=[]), llama="cpu", judge="cpu")
        self.assertEqual(failures(lines), [])
        self.assertEqual(warnings(lines), [])
        self.assertEqual(lines[0], "[ok] devices: llama on cpu; the NVIDIA checks are skipped")
        self.assertFalse(any("nvidia" in line.lower() or "CDI configuration" in line for line in lines[1:]))

    def test_without_the_model_server_the_llama_device_and_port_are_not_checked(self) -> None:
        facts = healthy_facts(
            model_server=False, nvidia=None, nvidia_ctk_present=False, cdi_devices=[], port_in_use=True
        )
        lines = evaluate(facts)
        self.assertEqual((failures(lines), warnings(lines)), ([], []))
        self.assertEqual(
            lines[0], "[ok] no model service (LLM_MODEL_SERVER=false); the GPU and port checks are skipped"
        )
        self.assertFalse(any("nvidia" in line.lower() or "memory" in line for line in lines[1:]))
        self.assertIn("[ok] the agents directory exists: /srv/agents", lines)

    def test_missing_cdi_device_names_the_requested_device(self) -> None:
        lines = evaluate(healthy_facts(cdi_devices=["nvidia.com/gpu=0"]), device="nvidia.com/gpu=1")
        self.assertEqual(
            failures(lines),
            [
                "[fail] the CDI configuration does not list nvidia.com/gpu=1; "
                "run: sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml"
            ],
        )
        lines = evaluate(healthy_facts(cdi_devices=["nvidia.com/gpu=0", "nvidia.com/gpu=1"]), device="nvidia.com/gpu=1")
        self.assertIn("[ok] the CDI configuration lists the requested NVIDIA device: nvidia.com/gpu=1", lines)

    def test_stale_cdi_spec_warns_under_podman_only(self) -> None:
        stale = healthy_facts(cdi_spec_driver="600.00.01")
        self.assertEqual(
            warnings(evaluate(stale)),
            [
                "[warn] the CDI spec references driver 600.00.01 but the host runs 610.57.04; "
                "regenerate it: sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml"
            ],
        )
        self.assertEqual(warnings(evaluate(healthy_facts(cdi_spec_driver="610.57.04"))), [])
        self.assertEqual(warnings(evaluate(dataclasses.replace(stale, engine=docker_facts()))), [])
        self.assertEqual(warnings(evaluate(dataclasses.replace(stale, engine=None))), [])

    def test_the_cdi_note_is_a_plain_line_between_the_cdi_and_storage_findings(self) -> None:
        findings = doctor.evaluate(
            healthy_facts(),
            devices={"llama": "nvidia", "judge": "nvidia"},
            min_driver_major=MIN_DRIVER_MAJOR,
            required_vram_gib=None,
            required_ram_gib=None,
            profile=None,
            build_wait=None,
            device=DEVICE,
        )
        index = findings.index(Finding("note", NOTE))
        self.assertEqual(
            findings[index - 1].message, f"the CDI configuration lists the requested NVIDIA device: {DEVICE}"
        )
        self.assertEqual(findings[index + 1].message, "the weights directory exists: /srv/models")
        self.assertEqual(doctor.format_finding(findings[index]), NOTE)

    def test_system_memory_allows_five_percent_slack(self) -> None:
        # 65832904 kB is what a 64 GB machine reports: 62.8 GiB, printed as 63.
        lines = evaluate(healthy_facts(ram_kb=65832904), required_ram_gib=64)
        self.assertIn("[ok] system memory 63 GiB covers the profile requirement of 64 GiB", lines)
        lines = evaluate(healthy_facts(ram_kb=65832904), required_ram_gib=96)
        self.assertEqual(failures(lines), ["[fail] system memory 63 GiB is below the profile requirement of 96 GiB"])
        # A 128 GB machine reports about 125.6 GiB; a profile that asks for
        # 128 must pass there, which is what the slack is for.
        lines = evaluate(healthy_facts(ram_kb=131700000), required_ram_gib=128)
        self.assertIn("[ok] system memory 126 GiB covers the profile requirement of 128 GiB", lines)
        # The 96 GB validation host reports 97883376 kB (93.35 GiB, 97.2
        # percent of the installed size); 3 percent of slack passed it by
        # 0.2 GiB, which a firmware reservation would have turned into a
        # failure, so the slack is 5 percent (91.2 GiB for 96).
        lines = evaluate(healthy_facts(ram_kb=97883376), required_ram_gib=96)
        self.assertIn("[ok] system memory 93 GiB covers the profile requirement of 96 GiB", lines)
        lines = evaluate(healthy_facts(ram_kb=96 * 1048576 * 95 // 100 - 1), required_ram_gib=96)
        self.assertEqual(failures(lines), ["[fail] system memory 91 GiB is below the profile requirement of 96 GiB"])
        lines = evaluate(healthy_facts(ram_kb=None), required_ram_gib=1)
        self.assertEqual(failures(lines), ["[fail] system memory could not be read from /proc/meminfo"])
        # The check does not depend on the GPU path.
        lines = evaluate(healthy_facts(ram_kb=65832904), llama="cpu", judge="cpu", required_ram_gib=96)
        self.assertEqual(failures(lines), ["[fail] system memory 63 GiB is below the profile requirement of 96 GiB"])

    def test_missing_tools_and_platform_warn(self) -> None:
        # up runs the checks and needs neither to start the stack.
        lines = evaluate(healthy_facts(git_present=False, uname="Darwin arm64"))
        self.assertEqual(failures(lines), [])
        self.assertEqual(
            warnings(lines),
            [
                "[warn] git is required by skills fetch",
                "[warn] TokenCrate supports Linux on x86-64 (uname reports: Darwin arm64)",
            ],
        )

    def test_selinux_enforcing_fails_as_not_supported_yet(self) -> None:
        lines = evaluate(healthy_facts(selinux_enforcing=True))
        self.assertEqual(
            failures(lines),
            [
                "[fail] SELinux is enforcing, which is not supported yet: TokenCrate's container mounts carry no "
                "SELinux labels"
            ],
        )
        self.assertEqual(lines.index(failures(lines)[0]), lines.index("[ok] Linux on x86-64") + 1)
        self.assertFalse([line for line in evaluate(healthy_facts()) if "SELinux" in line])

    def test_podman_older_than_6_warns(self) -> None:
        lines = evaluate(healthy_facts(engine=podman_facts(version_line="podman version 5.4.2")))
        self.assertEqual(failures(lines), [])
        self.assertIn(
            "[warn] Podman podman version 5.4.2 is older than 6, "
            "which is the oldest version TokenCrate is validated on",
            lines,
        )

    def test_storage_directories_are_reported_per_label(self) -> None:
        # A read-only mount (the private skills) needs to be readable only.
        storage = [
            StorageFact(MODELS, False, False),
            StorageFact(AGENTS, True, False),
            StorageFact(SKILLS, True, True),
            StorageFact(LOCAL_SKILLS, True, False),
        ]
        lines = evaluate(healthy_facts(storage=storage))
        self.assertEqual(
            warnings(lines),
            ["[warn] the weights directory does not exist yet: /srv/models (bin/tokencrate init creates it)"],
        )
        self.assertEqual(
            failures(lines),
            [
                "[fail] the agents directory is not writable: /srv/agents",
                "[fail] the private skills directory is not readable: /srv/local-skills",
            ],
        )
        self.assertIn("[ok] the skills directory exists: /srv/skills", lines)

    def test_a_list_setting_that_names_no_set_warns(self) -> None:
        # A stale .env (LLM_FEATURES=profile) passes every host check;
        # the first agent start would refuse it, doctor says so first.
        problems = [
            SetProblem("LLM_FEATURES", "unknown feature: profile (run: bash bin/tokencrate features list)"),
            SetProblem("LLM_SKILL_SETS", "unsafe skill set name: 'a b'"),
        ]
        lines = evaluate(healthy_facts(set_problems=problems))
        self.assertEqual(
            warnings(lines),
            [
                "[warn] LLM_FEATURES unknown feature: profile (run: bash bin/tokencrate features list)",
                "[warn] LLM_SKILL_SETS unsafe skill set name: 'a b'",
            ],
        )
        self.assertEqual(failures(lines), [])
        # Every start with an allowlist would refuse a catalogue that does not load.
        lines = evaluate(healthy_facts(allowlist_problem="allowlist corp: class must be one of: downloads"))
        self.assertEqual(
            warnings(lines), ["[warn] the allowlists do not load (allowlist corp: class must be one of: downloads)"]
        )
        # A start that reads a key file group or others may open refuses it.
        problem = "the Git tokens file /k/t.env is open to group or others (mode 0644); run: chmod 600 /k/t.env"
        lines = evaluate(healthy_facts(key_file_problems=[problem]))
        self.assertEqual(warnings(lines), [f"[warn] {problem}"])
        self.assertEqual(failures(lines), [])

    def test_port_in_use_fails_unless_our_own_llama_container_holds_it(self) -> None:
        lines = evaluate(healthy_facts(port="4300", port_in_use=True, own_container_holds_port=False))
        self.assertEqual(failures(lines), ["[fail] host port 4300 is already in use"])
        lines = evaluate(healthy_facts(port="4300", port_in_use=True, own_container_holds_port=True))
        self.assertEqual(warnings(lines), [])
        self.assertEqual(failures(lines), [])

    def test_an_integrated_amd_gpu_counts_vram_gtt_and_system_memory(self) -> None:
        lines = evaluate(amd_host(), llama="amd", profile="gpt-oss-20b-igpu-32k", required_vram_gib=14)
        self.assertEqual((failures(lines), warnings(lines)), ([], []))
        expected = [
            "[ok] devices: llama on amd; the NVIDIA checks are skipped",
            "[ok] checking host requirements of profile gpt-oss-20b-igpu-32k",
            "[ok] AMD GPU: /dev/dri/renderD128, gfx1036, integrated, 512 MiB VRAM and 47794 MiB GTT",
            "[ok] the AMD GPU runs the amdgpu driver",
            f"[ok] AMD backend vulkan: {VULKAN_REASON}",
            "[ok] AMD GPU memory 47 GiB covers the profile requirement of 14 GiB",
            "[ok] system memory 93 GiB covers the profile requirement of 14 GiB (vram_gib, on the integrated AMD GPU)",
        ]
        self.assertEqual([line for line in lines if line in expected], expected)
        self.assertFalse(any("NVIDIA GPU" in line or "CDI configuration" in line or "kfd" in line for line in lines))
        # A laptop's GTT is half its memory; the profile does not fit it.
        small = devices.AmdMemory(512 * MIB, 400 * MIB, 7680 * MIB, 300 * MIB, True)
        lines = evaluate(amd_host(amd=amd_facts(memory=small)), llama="amd", required_vram_gib=14)
        self.assertEqual(
            failures(lines),
            ["[fail] AMD GPU memory 8 GiB is below the profile requirement of 14 GiB; choose a smaller profile"],
        )
        # What other programs hold of GTT and of system memory warns.
        busy = dataclasses.replace(RADEON_610M, gtt_used=40960 * MIB)
        lines = evaluate(
            amd_host(amd=amd_facts(memory=busy), ram_available_kb=10 * 1048576), llama="amd", required_vram_gib=14
        )
        self.assertEqual(
            warnings(lines),
            [
                "[warn] only 7 GiB of AMD GPU memory is free right now, below the profile requirement of 14 GiB "
                "(close other GPU programs)",
                "[warn] only 10 GiB of system memory is available right now, below the 14 GiB taken by llama on amd "
                "(close other programs)",
            ],
        )
        # Not while the stack's own model holds that memory.
        running = amd_host(amd=amd_facts(memory=busy), ram_available_kb=10 * 1048576, own_model_service_running=True)
        self.assertEqual(warnings(evaluate(running, llama="amd", required_vram_gib=14)), [])

    def test_a_discrete_amd_card_counts_its_vram_alone(self) -> None:
        rocm = "LLM_AMD_BACKEND=auto, /dev/kfd is usable, and the ROCm image is built for gfx1101"
        facts = amd_host(amd=amd_facts(gfx_target="gfx1101", memory=DISCRETE, backend="rocm", reason=rocm))
        lines = evaluate(facts, llama="amd", required_vram_gib=15)
        self.assertEqual(failures(lines), [])
        self.assertEqual(warnings(lines), [f"[warn] {doctor.UNVERIFIED_ROCM}"])
        for expected in (
            "[ok] AMD GPU: /dev/dri/renderD128, gfx1101, discrete, 16368 MiB VRAM",
            f"[ok] AMD backend rocm: {rocm}",
            "[ok] /dev/kfd is usable for ROCm",
            "[ok] the ROCm image is built for gfx1101",
            "[ok] AMD GPU memory 16 GiB covers the profile requirement of 15 GiB",
        ):
            self.assertIn(expected, lines)
        self.assertFalse(any(line.startswith("[ok] system memory") for line in lines))
        # The judge on the same card adds its 5 GiB.
        lines = evaluate(dataclasses.replace(facts, judge_server=True), llama="amd", judge="amd", required_vram_gib=15)
        self.assertEqual(
            failures(lines),
            [
                "[fail] AMD GPU memory 16 GiB is below the profile requirement of 15 GiB plus 5 GiB for the judge "
                "server; choose a profile of 11 GiB or less or set LLM_JUDGE_DEVICE=cpu or LLM_JUDGE_SERVER=false"
            ],
        )

    def test_rocm_needs_the_compute_node_and_a_listed_gfx_target(self) -> None:
        explicit = {"backend": "rocm", "reason": "LLM_AMD_BACKEND=rocm"}
        lines = evaluate(
            amd_host(amd=amd_facts(gfx_target="gfx1100", kfd_problem="/dev/kfd does not exist", **explicit)),
            llama="amd",
        )
        self.assertEqual(
            failures(lines),
            ["[fail] the ROCm backend needs /dev/kfd: /dev/kfd does not exist; set LLM_AMD_BACKEND=vulkan"],
        )
        self.assertEqual(warnings(lines), [f"[warn] {doctor.UNVERIFIED_ROCM}"])
        self.assertIn("docs/validation.md#known-gaps", doctor.UNVERIFIED_ROCM)
        lines = evaluate(amd_host(amd=amd_facts(**explicit)), llama="amd")
        self.assertEqual(
            failures(lines), ["[fail] the ROCm image is not built for gfx1036; set LLM_AMD_BACKEND=vulkan"]
        )
        # With Vulkan neither is checked.
        lines = evaluate(amd_host(amd=amd_facts(kfd_problem="/dev/kfd does not exist")), llama="amd")
        self.assertEqual((failures(lines), warnings(lines)), ([], []))

    def test_an_amd_device_without_its_gpu_or_driver_fails(self) -> None:
        refusal = (
            "LLM_DEVICE=amd needs the render node of an AMD GPU (PCI vendor 0x1002), and /sys/class/drm lists none"
        )
        lines = evaluate(amd_host(amd=AmdFacts(problem=refusal)), llama="amd", required_vram_gib=14)
        self.assertEqual(failures(lines), [f"[fail] {refusal}"])
        self.assertFalse(any("AMD GPU memory" in line or "system memory" in line for line in lines))
        lines = evaluate(amd_host(amd=amd_facts(driver="radeon", memory=None)), llama="amd", required_vram_gib=14)
        self.assertEqual(
            failures(lines),
            ["[fail] the AMD GPU runs radeon, not amdgpu, which Vulkan (RADV) and ROCm need"],
        )
        self.assertIn("[ok] AMD GPU: /dev/dri/renderD128, gfx1036, memory unknown", lines)

    def test_model_services_on_cpu_add_their_memory_to_system_memory(self) -> None:
        facts = amd_host(amd=None, judge_server=True)
        lines = evaluate(facts, llama="cpu", judge="cpu", required_vram_gib=15)
        self.assertIn(
            "[ok] system memory 93 GiB covers the profile requirement of 15 GiB (vram_gib, on cpu) "
            "plus 6 GiB for the judge server",
            lines,
        )
        self.assertIn(doctor.CPU_NOTE, lines)
        lines = evaluate(facts, llama="cpu", judge="cpu", required_vram_gib=15, required_ram_gib=64)
        self.assertIn(
            "[ok] system memory 93 GiB covers the profile requirement of 79 GiB (ram_gib 64 plus vram_gib 15, on cpu) "
            "plus 6 GiB for the judge server",
            lines,
        )
        lines = evaluate(facts, llama="cpu", judge="cpu", required_vram_gib=15, required_ram_gib=96)
        self.assertEqual(
            failures(lines),
            [
                "[fail] system memory 93 GiB is below the profile requirement of 111 GiB (ram_gib 96 plus vram_gib "
                "15, on cpu) plus 6 GiB for the judge server; choose a smaller profile or set LLM_JUDGE_SERVER=false"
            ],
        )
        # Only the services that add memory are named: llama on cpu
        # without a profile requirement adds none.
        lines = evaluate(dataclasses.replace(facts, ram_available_kb=4 * 1048576), llama="cpu", judge="cpu")
        self.assertIn(
            "[warn] only 4 GiB of system memory is available right now, below the 6 GiB taken by judge on cpu "
            "(close other programs)",
            lines,
        )
        # Expert weights are file pages the kernel drops and reads again:
        # MemAvailable is not compared with ram_gib.
        lines = evaluate(healthy_facts(ram_kb=97883376, ram_available_kb=60 * 1048576), required_ram_gib=96)
        self.assertEqual((failures(lines), warnings(lines)), ([], []))
        self.assertNotIn(doctor.CPU_NOTE, lines)

    def test_each_service_counts_on_its_own_pool(self) -> None:
        # The judge on the 610M frees the card for a 31 GiB profile; its
        # 5 GiB count against the iGPU and system memory.
        facts = amd_host(nvidia=NvidiaFacts("610.57.04", 32607, 31374, "Fake RTX 5090"), judge_server=True)
        facts.nvidia_ctk_present, facts.cdi_devices = True, [DEVICE]
        lines = evaluate(facts, llama="nvidia", judge="amd", required_vram_gib=31)
        self.assertEqual((failures(lines), warnings(lines)), ([], []))
        order = [
            "[ok] devices: llama on nvidia, judge on amd",
            "[ok] GPU memory 32 GiB covers the profile requirement of 31 GiB",
            "[ok] AMD GPU memory 47 GiB covers the judge server's 5 GiB",
            "[ok] system memory 93 GiB covers the judge server's 5 GiB",
            f"[ok] the CDI configuration lists the requested NVIDIA device: {DEVICE}",
        ]
        self.assertEqual([line for line in lines if line in order], order)
        # On the CPU it counts against system memory alone.
        lines = evaluate(facts, llama="nvidia", judge="cpu", required_vram_gib=31)
        self.assertIn("[ok] system memory 93 GiB covers the judge server's 6 GiB", lines)
        self.assertFalse(any(line.startswith("[ok] AMD") for line in lines))


class RunTests(unittest.TestCase):
    def run_doctor(self, facts: HostFacts, environ: dict[str, str]) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(SOURCE_ROOT / ".env.example", tmp)
            settings = env.load(Path(tmp), environ=environ)
        with (
            mock.patch("tokencrate.doctor.gather", return_value=facts) as gather,
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            status = doctor.run(
                settings,
                min_driver_major=MIN_DRIVER_MAJOR,
                profile="qwen3.8-27b-q4-mtp-2x128k",
                required_vram_gib=24,
                required_ram_gib=1,
            )
        gather.assert_called_once_with(settings)
        return status, stdout.getvalue()

    def test_gathered_facts_are_taken_as_given(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(SOURCE_ROOT / ".env.example", tmp)
            settings = env.load(Path(tmp), environ={"LLM_DEVICE": "cpu"})
        with (
            mock.patch("tokencrate.doctor.gather") as gather,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            status = doctor.run(
                settings,
                min_driver_major=MIN_DRIVER_MAJOR,
                profile=None,
                required_vram_gib=None,
                required_ram_gib=None,
                facts=healthy_facts(),
            )
        gather.assert_not_called()
        self.assertEqual(status, 0)

    def test_a_feature_skill_that_names_no_skill_is_a_feature_problem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(SOURCE_ROOT / ".env.example", root)
            shutil.copytree(SOURCE_ROOT / "config" / "skill-sources", root / "config" / "skill-sources")
            fixture = root / "local" / "features" / "fixture"
            fixture.mkdir(parents=True)
            (fixture / "feature.toml").write_text('schema = 1\ndescription = "x"\nskills = ["pocock/nothing"]\n')

            def problems(skills_value: str) -> list[SetProblem]:
                environ = {"LLM_FEATURES": "fixture", "LLM_SKILLS": skills_value, "LLM_SKILL_SETS": ""}
                return doctor._set_problems(env.load(root, environ=environ))

            self.assertEqual(
                problems(""),
                [
                    SetProblem(
                        "LLM_FEATURES",
                        "feature fixture: skill source pocock pins no skill nothing "
                        "(run: bash bin/tokencrate skills list)",
                    )
                ],
            )
            # A setting that fails on its own is named alone, under its own label.
            self.assertEqual(
                problems("absent"),
                [
                    SetProblem(
                        "LLM_SKILLS and LLM_SKILL_SETS", "unknown skill: absent (run: bash bin/tokencrate skills list)"
                    )
                ],
            )

    def test_healthy_report_exits_zero(self) -> None:
        status, output = self.run_doctor(healthy_facts(), {"LLM_DEVICE": "nvidia"})
        self.assertEqual(status, 0)
        lines = output.splitlines()
        self.assertEqual(lines[0], "== TokenCrate host doctor ==")
        self.assertEqual(lines[1], "[ok] devices: llama on nvidia")
        self.assertEqual(lines[2], "[ok] checking host requirements of profile qwen3.8-27b-q4-mtp-2x128k")
        self.assertIn(NOTE, lines)
        self.assertEqual(lines[-2], "")
        self.assertEqual(lines[-1], "Doctor completed with 0 failure(s) and 0 warning(s).")

    def test_failures_set_the_exit_status(self) -> None:
        facts = healthy_facts(nvidia=None, nvidia_ctk_present=False, cdi_devices=[], port_in_use=True)
        status, output = self.run_doctor(facts, {"LLM_DEVICE": "nvidia"})
        self.assertEqual(status, 1)
        self.assertTrue(output.endswith("\nDoctor completed with 3 failure(s) and 0 warning(s).\n"))
        self.assertIn("[fail] host port 4208 is already in use\n", output)

    def test_a_cpu_device_skips_the_gpu_checks(self) -> None:
        facts = healthy_facts(nvidia=None, nvidia_ctk_present=False, cdi_devices=[])
        status, output = self.run_doctor(facts, {"LLM_DEVICE": "cpu"})
        self.assertEqual(status, 0)
        self.assertIn("[ok] devices: llama on cpu; the NVIDIA checks are skipped\n", output)
        self.assertTrue(output.endswith("\nDoctor completed with 0 failure(s) and 0 warning(s).\n"))

    def test_the_requested_gpu_device_comes_from_the_settings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(SOURCE_ROOT / ".env.example", tmp)
            Path(tmp, ".env").write_text("GPU_DEVICE=nvidia.com/gpu=1\n", encoding="utf-8")
            Path(tmp, ".env").chmod(0o600)
            settings = env.load(Path(tmp), environ={})
        facts = healthy_facts(cdi_devices=["nvidia.com/gpu=1"])
        with (
            mock.patch("tokencrate.doctor.gather", return_value=facts),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
        ):
            status = doctor.run(
                settings, min_driver_major=580, profile=None, required_vram_gib=None, required_ram_gib=None
            )
        self.assertEqual(status, 0)
        self.assertIn(
            "[ok] the CDI configuration lists the requested NVIDIA device: nvidia.com/gpu=1\n", stdout.getvalue()
        )


FAKE_NVIDIA_SMI = """\
import sys

if "--query-gpu=driver_version,memory.total,memory.free,name" not in sys.argv:
    sys.exit(1)
print("610.57.04, 32607, 31000, Fake RTX 5090 Ti")
"""

# What nvidia-smi prints on a host whose driver is not loaded.
FAKE_NVIDIA_SMI_FAILING = """\
import sys

print("NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.", file=sys.stderr)
print("Make sure that the latest NVIDIA driver is installed and running.", file=sys.stderr)
sys.exit(9)
"""

# Answers like the real engine: --version, info, the combined rootless/runtime
# format, `compose version` with the provider's line last, and `ps`.
FAKE_PODMAN = """\
import json
import os
import sys

args = sys.argv[1:]
if args[:1] == ["--version"]:
    print("podman version 6.1.0-fake")
elif args[:1] == ["info"]:
    if os.environ.get("FAKE_PODMAN_INFO") == "fail":
        sys.exit(125)
    print("true/crun" if args[1:2] == ["--format"] else "fake podman info")
elif args[:2] == ["compose", "version"]:
    print("podman version 6.1.0-fake")
    print("podman-compose version 1.6.0-fake")
elif args[:2] == ["container", "ls"]:
    # Only the filter that names this version's label finds them.
    if "label=io.tokencrate.project=tokencrate" in args:
        print("0123456789ab")
        print("ba9876543210")
elif args[:2] == ["container", "inspect"]:
    for name in args[4:]:
        # llama, and its publisher.
        publisher = name == "ba9876543210"
        print(json.dumps({
            "Config": {"Labels": {
                "io.tokencrate.project": "tokencrate",
                "io.tokencrate.role": "model-publish" if publisher else "llama",
            }},
            "State": {"Status": "running"},
            "NetworkSettings": {
                "Ports": {"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4207"}]} if publisher else {}
            }
        }))
else:
    sys.exit(1)
"""


class GatherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        self.root.mkdir()
        shutil.copy(SOURCE_ROOT / ".env.example", self.root)
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()

    def fake(self, name: str, body: str) -> None:
        # The interpreter's own path in the shebang keeps the fake independent
        # of PATH, which the tests restrict to the fake directory.
        path = self.bin_dir / name
        path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        path.chmod(0o755)

    def settings(self, **environ: str) -> env.Settings:
        return env.load(self.root, environ={"PATH": str(self.bin_dir), **environ})

    def test_gather_parses_the_gpu_query_from_a_fake_nvidia_smi(self) -> None:
        # No engine on the restricted PATH: neither candidate is present.
        self.fake("nvidia-smi", FAKE_NVIDIA_SMI)
        facts = doctor.gather(self.settings(LLM_DEVICE="nvidia"))
        self.assertEqual(facts.nvidia, NvidiaFacts("610.57.04", 32607, 31000, "Fake RTX 5090 Ti"))
        self.assertEqual(facts.nvidia_error, "")
        # MemTotal is read on every host; this one reports whatever it has.
        self.assertIsInstance(facts.ram_kb, int)
        self.assertIsNone(facts.engine)
        self.assertEqual(facts.candidates, [])
        self.assertFalse(facts.own_container_holds_port)
        self.assertFalse(facts.nvidia_ctk_present)
        self.assertEqual(facts.cdi_devices, [])
        self.assertFalse(facts.git_present)
        self.assertEqual(facts.uname, "")
        self.assertIsInstance(facts.port_in_use, bool)
        self.assertEqual(facts.port, "4207")
        # The mounted entries of the storage map, in its order.
        self.assertEqual(
            [fact.place.key for fact in facts.storage],
            ["LLM_WEIGHTS_DIR", "LLM_AGENTS_DIR", "LLM_SKILLS_DIR", "LLM_LOCAL_SKILLS_DIR"],
        )
        first = facts.storage[0]
        self.assertEqual(
            (first.place.path, first.exists, first.accessible), (self.root / "data" / "weights", False, False)
        )

    def test_gather_keeps_the_first_line_nvidia_smi_gave_when_it_fails(self) -> None:
        self.fake("nvidia-smi", FAKE_NVIDIA_SMI_FAILING)
        facts = doctor.gather(self.settings(LLM_DEVICE="nvidia"))
        self.assertIsNone(facts.nvidia)
        self.assertEqual(
            facts.nvidia_error, "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver."
        )
        facts = doctor.gather(self.settings(LLM_DEVICE="nvidia", PATH=str(self.tmp / "nowhere")))
        self.assertEqual((facts.nvidia, facts.nvidia_error), (None, "nvidia-smi was not found"))

    def test_gather_words_a_set_problem_as_the_start_refuses_it(self) -> None:
        settings = self.settings(LLM_FEATURES="profile", LLM_SKILL_SETS="a b")
        with self.assertRaises(TokenCrateError) as refused:
            features.select(self.root, "profile")
        self.assertEqual(
            doctor.gather(settings).set_problems,
            [
                SetProblem("LLM_FEATURES", str(refused.exception)),
                SetProblem("LLM_SKILL_SETS", "unsafe skill set name: 'a b'"),
            ],
        )

    def test_gather_words_a_ui_in_the_feature_list_as_the_start_does(self) -> None:
        settings = self.settings(LLM_FEATURES="pi-web")
        (self.root / "config" / "uis" / "pi-web").mkdir(parents=True)
        (self.root / "config" / "uis" / "pi-web" / "ui.toml").write_text(
            'schema = 1\ndescription = "x"\ncheck = []\n[ui]\ncommand = "x"\nport = 8080\nstate = ".x"\n'
        )
        [problem] = [item for item in doctor.gather(settings).set_problems if item.setting == "LLM_FEATURES"]
        self.assertEqual(problem.message, "pi-web is a UI, not a feature; start it with: bash bin/tokencrate ui pi-web")

    def test_gather_words_a_key_file_mode_as_the_start_refuses_it(self) -> None:
        keys = self.tmp / "keys" / "cloud-keys.env"
        tokens = self.tmp / "keys" / "git-tokens.env"
        settings = self.settings(LLM_CLOUD_KEYS_FILE=str(keys), LLM_GIT_TOKENS_FILE=str(tokens))
        self.assertEqual(doctor.gather(settings).key_file_problems, [])
        keys.parent.mkdir()
        for path, text in ((keys, "OPENAI_API_KEY=sk\n"), (tokens, "GIT_TOKEN_GITHUB_COM=dummy\n")):
            path.write_text(text)
            path.chmod(0o640)
        problems = doctor.gather(settings).key_file_problems
        # The start refuses the mode when it reads the file's lines.
        for check, path in ((keyfiles.cloud_keys, keys), (keyfiles.git_tokens, tokens)):
            with self.assertRaises(TokenCrateError) as refused:
                check(path)
            self.assertIn(str(refused.exception), problems)
        self.assertEqual(len(problems), 2)
        keys.chmod(0o600)
        tokens.chmod(0o600)
        self.assertEqual(doctor.gather(settings).key_file_problems, [])

    def test_gather_judges_the_port_with_the_bind_the_start_makes(self) -> None:
        # A loopback listener occupies the port the way a service would;
        # once it is gone, the same port is free. No `ss` is consulted.
        port = str(free_port())
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", int(port)))
            listener.listen(1)
            self.assertTrue(doctor.gather(self.settings(LLM_PORT=port)).port_in_use)
        self.assertFalse(doctor.gather(self.settings(LLM_PORT=port)).port_in_use)

    def test_gather_skips_the_gpu_probes_when_the_gpu_is_off(self) -> None:
        self.fake("nvidia-smi", FAKE_NVIDIA_SMI)
        facts = doctor.gather(self.settings(LLM_DEVICE="cpu", LLM_JUDGE_SERVER="true"))
        self.assertTrue(facts.judge_server)
        self.assertIsNone(facts.nvidia)
        self.assertFalse(facts.nvidia_ctk_present)
        self.assertEqual(facts.cdi_devices, [])

    def amd_sysfs(self, gfx_target_version: int) -> None:
        """One AMD render node (renderD128, /dev/null standing in for the
        device and for a usable /dev/kfd) bound to amdgpu, with the 610M's
        memory, in a kfd topology that gives it `gfx_target_version`."""
        device = self.tmp / "drm" / "renderD128" / "device"
        device.mkdir(parents=True)
        (device / "vendor").write_text("0x1002\n")
        (device.parent / "dev").write_text("1:3\n")
        (self.tmp / "amdgpu").mkdir()
        (device / "driver").symlink_to(self.tmp / "amdgpu")
        for name, value in (("vram_total", 512), ("vram_used", 470), ("gtt_total", 47794), ("gtt_used", 397)):
            (device / f"mem_info_{name}").write_text(f"{value * MIB}\n")
        (self.tmp / "dri").mkdir()
        (self.tmp / "dri" / "renderD128").symlink_to("/dev/null")
        (self.tmp / "nodes" / "1").mkdir(parents=True)
        (self.tmp / "nodes" / "1" / "properties").write_text(
            f"gfx_target_version {gfx_target_version}\ndrm_render_minor 128\nlocal_mem_size 0\n"
        )
        for name, value in (
            ("DRM_CLASS", self.tmp / "drm"),
            ("DRI_DIRECTORY", self.tmp / "dri"),
            ("KFD", Path("/dev/null")),
            ("KFD_TOPOLOGY", self.tmp / "nodes"),
        ):
            patcher = mock.patch.object(devices, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_gather_reads_the_amd_gpu_and_resolves_auto_as_up_does(self) -> None:
        self.amd_sysfs(100306)
        facts = doctor.gather(self.settings(LLM_DEVICE="amd"))
        self.assertEqual(
            facts.amd,
            AmdFacts(
                node=str(self.tmp / "dri" / "renderD128"),
                driver="amdgpu",
                gfx_target="gfx1036",
                memory=RADEON_610M,
                backend="vulkan",
                reason=VULKAN_REASON,
            ),
        )
        self.assertIsNone(facts.nvidia)
        # A listed gfx target with a usable compute node runs ROCm.
        (self.tmp / "nodes" / "1" / "properties").write_text("gfx_target_version 110001\ndrm_render_minor 128\n")
        amd = doctor.gather(self.settings(LLM_DEVICE="amd")).amd
        self.assertEqual((amd.backend, amd.gfx_target), ("rocm", "gfx1101"))
        # The judge alone on amd asks under its own setting, and with no AMD
        # node the refusal up would print is the fact.
        (self.tmp / "dri" / "renderD128").unlink()
        amd = doctor.gather(self.settings(LLM_DEVICE="cpu", LLM_JUDGE_SERVER="true", LLM_JUDGE_DEVICE="amd")).amd
        self.assertRegex(amd.problem, r"^LLM_JUDGE_DEVICE=amd: .*renderD128 does not exist")
        self.assertIsNone(doctor.gather(self.settings(LLM_DEVICE="cpu", LLM_JUDGE_DEVICE="amd")).amd)

    def test_gather_auto_detects_a_usable_podman_and_sees_its_llama_container(self) -> None:
        self.fake("podman", FAKE_PODMAN)
        facts = doctor.gather(self.settings())
        self.assertEqual(
            facts.engine,
            EngineFacts(
                name="podman",
                present=True,
                version_line="podman version 6.1.0-fake",
                reachable=True,
                provider="podman-compose version 1.6.0-fake",
                rootless="true",
                runtime="crun",
                keeps_cdi=True,
            ),
        )
        self.assertEqual(facts.candidates, [])
        self.assertTrue(facts.own_container_holds_port)
        self.assertTrue(facts.own_model_service_running)
        self.assertFalse(doctor.gather(self.settings(LLM_PORT="4307")).own_container_holds_port)
        self.assertIsNone(facts.nvidia)

    def test_gather_lists_present_candidates_when_none_is_usable(self) -> None:
        self.fake("podman", FAKE_PODMAN)
        facts = doctor.gather(self.settings(FAKE_PODMAN_INFO="fail"))
        self.assertIsNone(facts.engine)
        self.assertEqual(
            facts.candidates,
            [
                EngineFacts(
                    name="podman",
                    present=True,
                    version_line="podman version 6.1.0-fake",
                    reachable=False,
                    error="exit status 125",
                )
            ],
        )
        self.assertFalse(facts.own_container_holds_port)

    def test_gather_honours_the_requested_engine(self) -> None:
        self.fake("podman", FAKE_PODMAN)
        facts = doctor.gather(self.settings(CONTAINER_ENGINE="docker"))
        self.assertEqual(facts.engine, EngineFacts(name="docker"))
        facts = doctor.gather(self.settings(CONTAINER_ENGINE="containerd"))
        self.assertIsNone(facts.engine)
        self.assertEqual(facts.unsupported_engine, "containerd")
        facts = doctor.gather(self.settings(CONTAINER_ENGINE="podman"))
        assert facts.engine is not None
        self.assertTrue(facts.engine.reachable)

    def test_gather_follows_the_stack_record_the_way_detect_does(self) -> None:
        self.fake("podman", FAKE_PODMAN)
        Engine("docker", self.settings()).record_stack()
        # Docker is absent on this PATH; the record still names it.
        facts = doctor.gather(self.settings())
        self.assertEqual(facts.engine, EngineFacts(name="docker"))
        with self.assertRaisesRegex(TokenCrateError, "the containers run on docker, not podman"):
            doctor.gather(self.settings(CONTAINER_ENGINE="podman"))
        self.assertEqual(facts.selection, Selection(chosen=EngineFacts(name="docker")))
        self.assertEqual(
            healthy_facts(engine=None, candidates=[podman_facts()], unsupported_engine="lxc").selection,
            Selection(candidates=(podman_facts(),), unsupported="lxc"),
        )

    def test_storage_facts_reflect_the_directories(self) -> None:
        (self.root / "data" / "weights").mkdir(parents=True)
        (self.root / "local" / "skills").mkdir(parents=True)
        (self.root / "local" / "skills").chmod(0o000)
        self.addCleanup((self.root / "local" / "skills").chmod, 0o755)
        facts = doctor.gather(self.settings())
        by_key = {fact.place.key: (fact.exists, fact.accessible) for fact in facts.storage}
        self.assertEqual(by_key["LLM_WEIGHTS_DIR"], (True, True))
        self.assertEqual(by_key["LLM_AGENTS_DIR"], (False, False))
        if os.getuid() != 0:
            self.assertEqual(by_key["LLM_LOCAL_SKILLS_DIR"], (True, False))


class HelperTests(unittest.TestCase):
    def test_parse_gpu_query_keeps_the_full_name_and_drops_non_numeric_memory(self) -> None:
        self.assertEqual(
            doctor.parse_gpu_query("580.65.06, 24564, 24000, NVIDIA GeForce RTX 4090\nignored second line\n"),
            NvidiaFacts("580.65.06", 24564, 24000, "NVIDIA GeForce RTX 4090"),
        )
        self.assertEqual(
            doctor.parse_gpu_query("580.65.06, [N/A], [N/A], Fake\n"), NvidiaFacts("580.65.06", None, None, "Fake")
        )
        self.assertIsNone(doctor.parse_gpu_query("\n"))

    def test_cdi_spec_driver_reads_the_first_libcuda_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cdi = Path(tmp, "cdi")
            cdi.mkdir()
            Path(cdi, "nvidia.yaml").write_text(
                "containerEdits:\n  mounts:\n  - hostPath: /usr/lib/libcuda.so.610.57.04\n", encoding="utf-8"
            )
            missing = str(Path(tmp, "missing"))
            self.assertEqual(doctor.cdi_spec_driver((missing, str(cdi))), "610.57.04")
            self.assertIsNone(doctor.cdi_spec_driver((missing,)))

    def test_selinux_enforcing_reads_selinuxfs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            enforce = Path(tmp, "enforce")
            enforce.write_text("1", encoding="ascii")
            self.assertTrue(doctor.selinux_enforcing(enforce))
            enforce.write_text("0", encoding="ascii")
            self.assertFalse(doctor.selinux_enforcing(enforce))
            self.assertFalse(doctor.selinux_enforcing(Path(tmp, "absent")))


if __name__ == "__main__":
    unittest.main()
