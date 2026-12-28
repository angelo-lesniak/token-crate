"""The host devices the containers get: the one render node of a PCI
vendor (for an agent feature and for a model service on `amd`), AMD's
compute node for ROCm, and the backend a model service runs on its device;
and what `doctor` reads of an AMD GPU: its driver, gfx target, and memory.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from . import TokenCrateError
from .env import Settings

# Where the kernel lists its DRM devices, and where devtmpfs puts their nodes.
DRM_CLASS = Path("/sys/class/drm")
DRI_DIRECTORY = Path("/dev/dri")
# ROCm's compute node, and the kernel's list of the GPUs behind it.
KFD = Path("/dev/kfd")
KFD_TOPOLOGY = Path("/sys/class/kfd/kfd/topology/nodes")
# The PCI vendor ids sysfs reports, by the name a setting or manifest uses.
PCI_VENDORS = {"amd": "0x1002"}
# The gfx targets the pinned ROCm image is built for: ROCM_DOCKER_ARCH in
# llama.cpp's .devops/rocm.Dockerfile at the pinned build. Any other GPU
# (an integrated Radeon 610M is gfx1036) runs Vulkan.
ROCM_GFX_TARGETS = (
    "gfx908",
    "gfx90a",
    "gfx942",
    "gfx1030",
    "gfx1100",
    "gfx1101",
    "gfx1102",
    "gfx1150",
    "gfx1151",
    "gfx1200",
    "gfx1201",
)
# The gfx_target_version the kernel's kfd gives a GPU by its GC IP version
# (kgd2kfd_probe in drivers/gpu/drm/amd/amdkfd/kfd_device.c, checked on
# the kernel's master branch on 2026-11-27), from GC 9.4.1 (CDNA) and
# 10.3.0 (RDNA2) on; a host without kfd has the IP version in sysfs
# (ip_discovery) all the same.
GC_TARGET_VERSIONS = dict(
    entry.split("=")
    for entry in """
    9.4.1=90008 9.4.2=90010 9.4.3=90402 9.4.4=90402 9.5.0=90500 10.3.0=100300 10.3.1=100303
    10.3.2=100301 10.3.3=100305 10.3.4=100302 10.3.5=100304 10.3.6=100306 10.3.7=100306 11.0.0=110000
    11.0.1=110003 11.0.2=110002 11.0.3=110001 11.0.4=110003 11.5.0=110500 11.5.1=110501 11.5.2=110502
    11.5.3=110503 11.5.4=110504 11.5.6=110504 11.7.0=110700 11.7.1=110701 12.0.0=120000 12.0.1=120001
    12.1.0=120500
    """.split()
)
# An integrated GPU's model memory is VRAM and GTT, both taken from system
# memory. kfd reports a discrete card's VRAM as its node's local_mem_size
# and none for an integrated GPU (0 on the Radeon 610M). Without kfd, a
# GPU with less VRAM than this counts as integrated: discrete cards have
# 4 GiB or more, a firmware carve-out is usually 512 MiB to 2 GiB, and a
# Strix Halo set to a larger carve-out then counts as discrete.
DISCRETE_MIN_VRAM = 4 << 30
# How long the judge feature waits for one answer of the judge service, by
# the judge's device: the longest question done.js sends (3,650 tokens) took
# 0.3 s on an RTX 5090, 48 s on the 16 cores of a Ryzen 9 7950X (llama.cpp's
# default of one thread per core), more beside other busy processes, and
# 92 s on its Radeon 610M.
JUDGE_TIMEOUT_MS = {"nvidia": 5000, "cpu": 120000, "amd": 180000}


def vendor_render_node(brand: str, who: str, drm: Path = DRM_CLASS, dri: Path = DRI_DIRECTORY) -> str:
    """The one `renderD*` of `drm` whose PCI vendor is `brand`'s
    (PCI_VENDORS), whose node below `dri` is the character device sysfs
    names, which the calling user can open, and which not only group root
    may open, so a container gets no other GPU, no access the user lacks,
    and never group root (render_group). `who` names what asks for
    it in the refusals."""
    vendor = PCI_VENDORS[brand]
    seen, matching = [], []
    for device in sorted(drm.glob("renderD*")):
        vendor_file = device / "device" / "vendor"
        found = vendor_file.read_text(encoding="utf-8").strip() if vendor_file.is_file() else "no PCI vendor"
        seen.append(f"{device.name} {found}")
        if found == vendor:
            matching.append(device)
    if not matching:
        raise TokenCrateError(
            f"{who} needs the render node of an {brand.upper()} GPU (PCI vendor {vendor}), and {drm} lists none "
            f"({'; '.join(seen) or 'no render node'})"
        )
    if len(matching) > 1:
        raise TokenCrateError(
            f"{who} passes one render node, and {drm} lists several of PCI vendor {vendor} "
            f"({', '.join(device.name for device in matching)})"
        )
    device = matching[0]
    node = dri / device.name
    numbers = device / "dev"
    try:
        major, minor = (int(number) for number in numbers.read_text(encoding="utf-8").strip().split(":"))
    except (OSError, ValueError) as error:
        raise TokenCrateError(f"{who}: {numbers} names no device number: {error}") from None
    try:
        info = os.stat(node)
    except FileNotFoundError:
        raise TokenCrateError(f"{who}: {node} does not exist, although {device} does") from None
    if not stat.S_ISCHR(info.st_mode) or info.st_rdev != os.makedev(major, minor):
        raise TokenCrateError(f"{who}: {node} is not the device {device} names ({major}:{minor})")
    if info.st_mode & 0o006 != 0o006 and info.st_gid == 0:
        raise TokenCrateError(f"{who}: {node} is open to group root only, which no container gets")
    if not os.access(node, os.R_OK | os.W_OK):
        raise TokenCrateError(
            f"{who}: you cannot open {node} for reading and writing; the container gets no access you lack "
            "(when the node is not open to everyone, membership in its group, usually render, grants it)"
        )
    return str(node)


def kfd_problem(kfd: Path = KFD) -> str:
    """Why a container could not open ROCm's compute node, under the rules
    of `vendor_render_node`; empty when it could."""
    try:
        info = os.stat(kfd)
    except FileNotFoundError:
        return f"{kfd} does not exist"
    if not stat.S_ISCHR(info.st_mode):
        return f"{kfd} is not a character device"
    if info.st_mode & 0o006 != 0o006 and info.st_gid == 0:
        return f"{kfd} is open to group root only, which no container gets"
    if not os.access(kfd, os.R_OK | os.W_OK):
        return f"you cannot open {kfd} for reading and writing (membership in its group, usually render, grants it)"
    return ""


def sysfs_device(node: str, drm: Path = DRM_CLASS) -> Path:
    """The sysfs directory of the GPU behind a render node."""
    return drm / Path(node).name / "device"


def kernel_driver(node: str, drm: Path = DRM_CLASS) -> str:
    """The kernel driver bound to the GPU behind a render node (amdgpu);
    empty when none is."""
    driver = sysfs_device(node, drm) / "driver"
    return driver.resolve().name if driver.is_symlink() else ""


def kfd_properties(node: str, topology: Path = KFD_TOPOLOGY) -> dict[str, str]:
    """The kfd topology node of the GPU behind a render node, the one whose
    `drm_render_minor` is the render node's (the number in renderD128), as
    {property: value}; empty when no node is."""
    minor = Path(node).name.removeprefix("renderD")
    for properties in sorted(topology.glob("*/properties")):
        fields = dict(
            line.strip().split(None, 1)
            for line in properties.read_text(encoding="utf-8").splitlines()
            if " " in line.strip()
        )
        if fields.get("drm_render_minor") == minor:
            return fields
    return {}


def gfx_target(node: str, topology: Path = KFD_TOPOLOGY, drm: Path = DRM_CLASS) -> str:
    """The gfx target (gfx1036) of the GPU behind a render node: from its
    kfd topology node, else from the GC IP version in sysfs
    (GC_TARGET_VERSIONS); empty when neither names it."""
    version = int(kfd_properties(node, topology).get("gfx_target_version", "0"))
    if not version:
        gc = sysfs_device(node, drm) / "ip_discovery/die/0/GC/0"
        try:
            parts = [(gc / name).read_text(encoding="utf-8").strip() for name in ("major", "minor", "revision")]
        except OSError:
            return ""
        version = int(GC_TARGET_VERSIONS.get(".".join(parts), "0"))
    return gfx_target_name(version) if version else ""


def gfx_target_name(version: int) -> str:
    """A `gfx_target_version` is major, minor, and stepping in two decimal
    digits each, and the target spells minor and stepping in hexadecimal
    (90010 is gfx90a)."""
    return f"gfx{version // 10000}{version // 100 % 100:x}{version % 100:x}"


@dataclass(frozen=True)
class AmdMemory:
    """amdgpu's memory counters of a GPU, in bytes: VRAM, and GTT, the
    system memory the GPU maps; and whether the GPU is integrated
    (DISCRETE_MIN_VRAM)."""

    vram_total: int
    vram_used: int
    gtt_total: int
    gtt_used: int
    integrated: bool


def amd_memory(node: str, drm: Path = DRM_CLASS, topology: Path = KFD_TOPOLOGY) -> AmdMemory | None:
    """The `mem_info_*` counters of the GPU behind a render node, and
    whether it is integrated: by its kfd node's `local_mem_size`, else by
    its VRAM; None when a counter cannot be read."""
    device = sysfs_device(node, drm)
    try:
        values = [
            int((device / f"mem_info_{pool}_{kind}").read_text(encoding="utf-8"))
            for pool in ("vram", "gtt")
            for kind in ("total", "used")
        ]
    except (OSError, ValueError):
        return None
    local = kfd_properties(node, topology).get("local_mem_size")
    integrated = local == "0" if local is not None else values[0] < DISCRETE_MIN_VRAM
    return AmdMemory(*values, integrated)


def amd_backend(
    setting: str, node: str, kfd: Path = KFD, topology: Path = KFD_TOPOLOGY, drm: Path = DRM_CLASS
) -> tuple[str, str]:
    """The backend of a model service on `amd`, and why: LLM_AMD_BACKEND,
    where `auto` is ROCm when a container can open the compute node and the
    GPU behind `node` is one the ROCm image is built for, else Vulkan."""
    if setting != "auto":
        return setting, f"LLM_AMD_BACKEND={setting}"
    if problem := kfd_problem(kfd):
        return "vulkan", f"LLM_AMD_BACKEND=auto, and {problem}"
    target = gfx_target(node, topology, drm)
    if target in ROCM_GFX_TARGETS:
        return "rocm", f"LLM_AMD_BACKEND=auto, {kfd} is usable, and the ROCm image is built for {target}"
    return "vulkan", f"LLM_AMD_BACKEND=auto, and the ROCm image is not built for {target or 'an unknown gfx target'}"


@dataclass(frozen=True)
class ModelDevice:
    """What a model service runs on: `nvidia`, `amd`, or `cpu`, the llama.cpp
    backend for it, and on `amd` the device nodes its container gets."""

    name: str
    backend: str  # a key of env.LLAMA_TAG_KEYS
    nodes: tuple[str, ...] = ()


def model_device(settings: Settings, key: str) -> ModelDevice:
    """The device the setting `key` (LLM_DEVICE or LLM_JUDGE_DEVICE) names,
    with everything a start reads from this host's GPU."""
    name = settings.device if key == "LLM_DEVICE" else settings.judge_device
    if name != "amd":
        return ModelDevice(name, {"nvidia": "cuda", "cpu": "cpu"}[name])
    node = vendor_render_node("amd", f"{key}=amd", DRM_CLASS, DRI_DIRECTORY)
    backend, _ = amd_backend(settings.amd_backend, node, KFD, KFD_TOPOLOGY, DRM_CLASS)
    if backend != "rocm":
        return ModelDevice(name, backend, (node,))
    if problem := kfd_problem(KFD):
        raise TokenCrateError(f"{key}=amd with the ROCm backend: {problem}; set LLM_AMD_BACKEND=vulkan")
    return ModelDevice(name, backend, (str(KFD), node))


def render_group(engine: str, node: str) -> str:
    """The group a container needs to open a device node, as the engine
    spells it, or empty for a node everyone may read and write. Rootless
    Podman maps no host group into the container; crun's keep-groups keeps
    the caller's own, all of them, for access checks. Docker adds the
    node's group by number (`vendor_render_node` and `kfd_problem` refuse
    group 0)."""
    info = os.stat(node)
    if info.st_mode & 0o006 == 0o006:
        return ""
    return "keep-groups" if engine == "podman" else str(info.st_gid)
