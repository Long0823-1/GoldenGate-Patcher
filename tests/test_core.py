import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from ggpatcher import gpu, plan as plan_mod, preflight  # noqa: E402
from ggpatcher.cli import kit_supports_partition_target  # noqa: E402

ROOT = Path(__file__).parent.parent


class GpuTest(unittest.TestCase):
    def test_uhd620_kaby_lake_r(self):
        g = gpu.classify(0x8086, 0x5917)
        self.assertEqual(g.family, "intel-kbl")
        self.assertFalse(g.proven)

    def test_uhd620_comet_lake(self):
        self.assertEqual(gpu.classify(0x8086, 0x3EA0).family, "intel-cfl")

    def test_hd4000_is_the_only_proven(self):
        self.assertTrue(gpu.classify(0x8086, 0x0166).proven)

    def test_rx570(self):
        self.assertEqual(gpu.classify(0x1002, 0x67DF).family, "amd-polaris")

    def test_unknown_falls_back_never_guesses(self):
        self.assertEqual(gpu.classify(0x10DE, 0x2484).family,
                         "generic-software")

    def test_every_family_has_a_pack_file(self):
        for family in gpu.FAMILIES:
            data = json.loads((ROOT / "packs/gpu" / f"{family}.json").read_text())
            self.assertEqual(data["family"], family)


class PlanTest(unittest.TestCase):
    def disk(self, **kw):
        base = dict(whole_disk="disk0", tahoe_container="disk0s2",
                    tahoe_container_bytes=240 * plan_mod.GIB,
                    tahoe_free_bytes=120 * plan_mod.GIB)
        base.update(kw)
        return plan_mod.DiskState(**base)

    def test_shrink_then_add_partition(self):
        p = plan_mod.make_plan(self.disk(), 80)
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(p.commands[0][:3],
                         ["diskutil", "apfs", "resizeContainer"])
        self.assertEqual(p.commands[1][:2], ["diskutil", "addPartition"])
        # Tahoe is shrunk, never erased: no erase/partitionDisk anywhere.
        flat = " ".join(sum(p.commands, []))
        self.assertNotIn("erase", flat)
        self.assertNotIn("partitionDisk", flat)

    def test_unallocated_space_skips_resize(self):
        p = plan_mod.make_plan(
            self.disk(unallocated_bytes=100 * plan_mod.GIB), 80)
        self.assertTrue(p.ok)
        self.assertEqual(len(p.commands), 1)

    def test_too_small_refused(self):
        self.assertFalse(plan_mod.make_plan(self.disk(), 30).ok)

    def test_no_room_refused(self):
        p = plan_mod.make_plan(self.disk(
            tahoe_container_bytes=100 * plan_mod.GIB,
            tahoe_free_bytes=10 * plan_mod.GIB), 80)
        self.assertFalse(p.ok)


class PreflightTest(unittest.TestCase):
    def test_tahoe_version(self):
        v = preflight.parse_sw_vers("ProductName:\tmacOS\nProductVersion:\t26.7.3\n")
        self.assertEqual(v, (26, 7, 3))
        self.assertTrue(preflight.is_tahoe(v))
        self.assertFalse(preflight.is_tahoe((27, 2, 1)))

    def test_csrutil(self):
        self.assertTrue(preflight.parse_csrutil(
            "Filesystem Protections: disabled"))
        self.assertFalse(preflight.parse_csrutil(
            "System Integrity Protection status: enabled."))

    def test_boot_args(self):
        args = preflight.parse_boot_args("-v amfi_get_out_of_my_way=1")
        self.assertEqual(args["amfi_get_out_of_my_way"], "1")


class GateTest(unittest.TestCase):
    def test_kit_without_capability_is_refused(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            Path(d, "kit.json").write_text("{}")
            self.assertFalse(kit_supports_partition_target(Path(d)))
            Path(d, "kit.json").write_text(json.dumps(
                {"capabilities": {"partition_target": True}}))
            self.assertTrue(kit_supports_partition_target(Path(d)))


if __name__ == "__main__":
    unittest.main()
