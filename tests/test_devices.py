"""The host devices of the model services: AMD's compute node, gfx target,
driver, and memory from sysfs fixtures (the render-node lookup is tested
through its callers in test_agents and test_engine)."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from tokencrate import devices


class DevicesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def topology(self, *nodes: tuple[int, int]) -> Path:
        """A kfd topology with one node per (gfx_target_version,
        drm_render_minor), after the CPU node the kernel lists first."""
        root = self.tmp / "nodes"
        (root / "0").mkdir(parents=True)
        (root / "0" / "properties").write_text("cpu_cores_count 16\ngfx_target_version 0\ndrm_render_minor 0\n")
        for index, (version, minor) in enumerate(nodes, start=1):
            (root / str(index)).mkdir()
            (root / str(index) / "properties").write_text(
                f"simd_count 4\ngfx_target_version {version}\ndrm_render_minor {minor}\n"
            )
        return root

    def amd_device(self, name: str = "renderD128", **files: str) -> Path:
        """A sysfs DRM directory whose `name` device has `files` (keys with
        `/` spelled `__`), bound to amdgpu."""
        device = self.tmp / "drm" / name / "device"
        device.mkdir(parents=True)
        (self.tmp / "drivers" / "amdgpu").mkdir(parents=True, exist_ok=True)
        (device / "driver").symlink_to(self.tmp / "drivers" / "amdgpu")
        for key, value in files.items():
            path = device / key.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{value}\n")
        return self.tmp / "drm"

    def test_the_gfx_target_spells_minor_and_stepping_in_hexadecimal(self) -> None:
        topology = self.topology((100306, 128), (90010, 129), (110501, 130))
        self.assertEqual(devices.gfx_target("/dev/dri/renderD128", topology, self.tmp), "gfx1036")
        self.assertEqual(devices.gfx_target("/dev/dri/renderD129", topology, self.tmp), "gfx90a")
        self.assertEqual(devices.gfx_target("/dev/dri/renderD130", topology, self.tmp), "gfx1151")
        # A render node the topology does not list, or no kfd at all, and no sysfs IP version.
        self.assertEqual(devices.gfx_target("/dev/dri/renderD131", topology, self.tmp), "")
        self.assertEqual(devices.gfx_target("/dev/dri/renderD128", self.tmp / "absent", self.tmp), "")
        # The integrated Radeon 610M is not a ROCm target; a discrete RDNA3 card is.
        self.assertNotIn("gfx1036", devices.ROCM_GFX_TARGETS)
        self.assertIn("gfx1100", devices.ROCM_GFX_TARGETS)

    def test_without_kfd_the_gfx_target_comes_from_the_gc_ip_version(self) -> None:
        # The kernel's own mapping: GC 10.3.6 is gfx1036 (the 610M), 11.0.3
        # is gfx1101, and 9.4.2 is gfx90a; an IP version it does not list
        # names no target.
        for version, target in (
            ("10 3 6", "gfx1036"),
            ("11 0 3", "gfx1101"),
            ("9 4 2", "gfx90a"),
            ("12 1 0", "gfx1250"),
            ("9 0 1", ""),
        ):
            with self.subTest(version=version):
                shutil.rmtree(self.tmp / "drm", ignore_errors=True)
                gc = dict(zip(("major", "minor", "revision"), version.split(), strict=True))
                drm = self.amd_device(**{f"ip_discovery__die__0__GC__0__{key}": value for key, value in gc.items()})
                self.assertEqual(devices.gfx_target("/dev/dri/renderD128", self.tmp / "absent", drm), target)
        # The topology wins where it names the node.
        topology = self.topology((110000, 128))
        self.assertEqual(devices.gfx_target("/dev/dri/renderD128", topology, drm), "gfx1100")
        # Every ROCm target has its IP version in the table.
        targets = {devices.gfx_target_name(int(value)) for value in devices.GC_TARGET_VERSIONS.values()}
        self.assertLessEqual(set(devices.ROCM_GFX_TARGETS), targets)

    def test_amdgpu_memory_and_the_integrated_classification(self) -> None:
        # The Radeon 610M of the validation host: a 512 MiB carve-out and
        # 46.7 GiB of GTT; kfd gives it no local memory.
        counters = {
            "mem_info_vram_total": 536870912,
            "mem_info_vram_used": 493326336,
            "mem_info_gtt_total": 50115932160,
            "mem_info_gtt_used": 417116160,
        }
        drm = self.amd_device(**counters)
        root = self.topology((100306, 128))
        properties = root / "1" / "properties"
        properties.write_text(properties.read_text() + "local_mem_size 0\n")
        memory = devices.amd_memory("/dev/dri/renderD128", drm, root)
        self.assertEqual(memory, devices.AmdMemory(536870912, 493326336, 50115932160, 417116160, True))
        self.assertEqual(devices.kernel_driver("/dev/dri/renderD128", drm), "amdgpu")
        # With kfd, its local memory decides, whatever the VRAM counter says.
        for local, vram, integrated in ((0, 96 << 30, True), (16 << 30, 16 << 30, False), (4 << 30, 2 << 30, False)):
            with self.subTest(local=local, vram=vram):
                properties.write_text(f"gfx_target_version 110000\ndrm_render_minor 128\nlocal_mem_size {local}\n")
                (drm / "renderD128" / "device" / "mem_info_vram_total").write_text(f"{vram}\n")
                self.assertIs(devices.amd_memory("/dev/dri/renderD128", drm, root).integrated, integrated)
        # Without kfd, VRAM below 4 GiB counts as integrated.
        for vram, integrated in ((512 << 20, True), ((4 << 30) - 1, True), (4 << 30, False)):
            with self.subTest(vram=vram):
                (drm / "renderD128" / "device" / "mem_info_vram_total").write_text(f"{vram}\n")
                memory = devices.amd_memory("/dev/dri/renderD128", drm, self.tmp / "absent")
                self.assertIs(memory.integrated, integrated)
        # A counter that is missing or not a number gives no memory; no driver link gives no driver.
        (drm / "renderD128" / "device" / "mem_info_gtt_used").write_text("n/a\n")
        self.assertIsNone(devices.amd_memory("/dev/dri/renderD128", drm, root))
        self.assertIsNone(devices.amd_memory("/dev/dri/renderD129", drm, root))
        self.assertEqual(devices.kernel_driver("/dev/dri/renderD129", drm), "")

    def test_the_compute_node_must_exist_as_a_character_device(self) -> None:
        self.assertEqual(devices.kfd_problem(self.tmp / "kfd"), f"{self.tmp / 'kfd'} does not exist")
        (self.tmp / "kfd").touch()
        self.assertEqual(devices.kfd_problem(self.tmp / "kfd"), f"{self.tmp / 'kfd'} is not a character device")
        # /dev/null stands in for a node everyone may open.
        self.assertEqual(devices.kfd_problem(Path("/dev/null")), "")

    def test_the_backend_comes_with_its_reason(self) -> None:
        for backend in ("vulkan", "rocm"):
            self.assertEqual(
                devices.amd_backend(backend, "/nonexistent", self.tmp / "kfd", self.tmp, self.tmp),
                (backend, f"LLM_AMD_BACKEND={backend}"),
            )
        self.assertEqual(
            devices.amd_backend("auto", "/dev/dri/renderD128", self.tmp / "kfd", self.tmp, self.tmp),
            ("vulkan", f"LLM_AMD_BACKEND=auto, and {self.tmp / 'kfd'} does not exist"),
        )
        # /dev/null stands in for a usable compute node.
        kfd, topology = Path("/dev/null"), self.topology((110000, 128), (100306, 129))
        self.assertEqual(
            devices.amd_backend("auto", "/dev/dri/renderD128", kfd, topology, self.tmp),
            ("rocm", "LLM_AMD_BACKEND=auto, /dev/null is usable, and the ROCm image is built for gfx1100"),
        )
        self.assertEqual(
            devices.amd_backend("auto", "/dev/dri/renderD129", kfd, topology, self.tmp),
            ("vulkan", "LLM_AMD_BACKEND=auto, and the ROCm image is not built for gfx1036"),
        )
        self.assertEqual(
            devices.amd_backend("auto", "/dev/dri/renderD130", kfd, topology, self.tmp)[1],
            "LLM_AMD_BACKEND=auto, and the ROCm image is not built for an unknown gfx target",
        )


if __name__ == "__main__":
    unittest.main()
