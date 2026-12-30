import plistlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ggpatcher import import_tahoe


def make_efi(root: Path) -> Path:
    efi = root / "EFI"
    tahoe = {
        "Kernel": {"Add": [
            {"BundlePath": "Lilu.kext", "Enabled": True,
             "ExecutablePath": "Contents/MacOS/Lilu",
             "PlistPath": "Contents/Info.plist"},
            {"BundlePath": "ForbiddenItlwm.kext", "Enabled": True,
             "MinKernel": "25.0.0",
             "ExecutablePath": "Contents/MacOS/ForbiddenItlwm",
             "PlistPath": "Contents/Info.plist"},
            {"BundlePath": "AppleIntelCPUPowerManagement.kext",
             "Enabled": True},
            {"BundlePath": "VirtualSMC.kext", "Enabled": True},
            {"BundlePath": "Old.kext", "Enabled": True,
             "MaxKernel": "24.0.0"},
            {"BundlePath": "VoodooI2C.kext/Contents/PlugIns/"
                           "VoodooGPIO.kext", "Enabled": True},
            {"BundlePath": "VoodooI2C.kext", "Enabled": True},
        ]},
        "ACPI": {"Add": [
            {"Path": "SSDT-TPD0.aml", "Enabled": True},
            {"Path": "SSDT-PRT1.aml", "Enabled": False},
        ]},
    }
    gg = {
        "Kernel": {"Add": [
            {"BundlePath": "HaoExec.kext", "Enabled": True},
            {"BundlePath": "VirtualSMC.kext", "Enabled": True},
            {"BundlePath": "ForbiddenItlwm.kext", "Enabled": False},
        ]},
        "ACPI": {"Add": []},
    }
    for name, config in (("OC", tahoe), ("OC-GoldenGate", gg)):
        d = efi / name
        (d / "Kexts").mkdir(parents=True)
        (d / "ACPI").mkdir()
        (d / "config.plist").write_bytes(plistlib.dumps(config))
    for bundle, size in (("Lilu.kext", 100),
                         ("ForbiddenItlwm.kext", 16000),
                         ("VirtualSMC.kext", 100),
                         ("VoodooI2C.kext", 500)):
        p = efi / "OC" / "Kexts" / bundle / "Contents" / "MacOS"
        p.mkdir(parents=True)
        (p / "bin").write_bytes(b"x" * size)
    (efi / "OC" / "ACPI" / "SSDT-TPD0.aml").write_bytes(b"a" * 50)
    (efi / "OC" / "ACPI" / "SSDT-PRT1.aml").write_bytes(b"a" * 10)
    # GG tree already has VirtualSMC.
    p = efi / "OC-GoldenGate" / "Kexts" / "VirtualSMC.kext"
    p.mkdir(parents=True)
    return efi


class ImportTahoeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.efi = make_efi(Path(self.tmp.name))
        self.inv = import_tahoe.inventory(self.efi)

    def tearDown(self):
        self.tmp.cleanup()

    def test_inventory_and_wifi_inference(self):
        self.assertEqual(self.inv.wifi_inferred, "ForbiddenItlwm.kext")
        self.assertIn("有効", self.inv.wifi_reason)
        labels = [c["label"] for c in self.inv.wifi_candidates]
        self.assertIn("AirportItlwm", labels)
        self.assertIn("Wi-Fi kextなし", labels)
        by = {k.bundle: k for k in self.inv.kexts}
        self.assertTrue(by["ForbiddenItlwm.kext"].wifi)
        self.assertIn("AICPM",
                      by["AppleIntelCPUPowerManagement.kext"]
                      .excluded_reason)
        self.assertIn("MaxKernel", by["Old.kext"].excluded_reason)
        self.assertIn("必須", by["VirtualSMC.kext"].excluded_reason)

    def test_plan_default_selection_and_space(self):
        kexts, acpi = import_tahoe.default_selection(self.inv)
        self.assertNotIn("ForbiddenItlwm.kext", kexts)
        plan = import_tahoe.plan_import(
            self.inv, kexts, acpi, self.inv.wifi_inferred,
            esp_free_bytes=1024 * 1024)
        self.assertTrue(plan.fits)
        self.assertIn("ForbiddenItlwm.kext", plan.copy_kexts)
        self.assertIn("SSDT-TPD0.aml", plan.copy_acpi)
        # Plugin entry rides along with its top bundle.
        self.assertIn("VoodooI2C.kext/Contents/PlugIns/VoodooGPIO.kext",
                      plan.enable_kexts)
        # Standard automatic ESP ensuring: priority trimming drops
        # Wi-Fi (tier 3) first and names it; essential/GPU-input fit.
        small = import_tahoe.plan_import(
            self.inv, kexts, acpi, "ForbiddenItlwm.kext",
            esp_free_bytes=1000)
        self.assertTrue(small.fits)
        self.assertTrue(any("ForbiddenItlwm" in d
                            for d in small.dropped))
        self.assertNotIn("ForbiddenItlwm.kext", small.copy_kexts)
        # Opting out of auto-trim keeps refuse-on-shortfall.
        refused = import_tahoe.plan_import(
            self.inv, kexts, acpi, "ForbiddenItlwm.kext",
            esp_free_bytes=1000, auto_trim=False)
        self.assertFalse(refused.fits)
        self.assertGreater(refused.shortfall, 0)

    def test_plan_wifi_none_and_conflicts(self):
        plan = import_tahoe.plan_import(
            self.inv, ["Lilu.kext", "Old.kext"], [], "none",
            esp_free_bytes=1024 * 1024)
        self.assertNotIn("ForbiddenItlwm.kext", plan.copy_kexts)
        self.assertTrue(any("Old.kext" in c for c in plan.conflicts))
        missing = import_tahoe.plan_import(
            self.inv, [], [], "AirportItlwm.kext",
            esp_free_bytes=1024 * 1024)
        self.assertTrue(any("入手" in c for c in missing.conflicts))

    def test_apply_migrates_dummy_pm_to_emulate(self):
        # Existing GG config with the inert Kernel.Quirks entry
        # (2026-12-30 real config): re-running the import repairs it.
        gg_path = self.efi / "OC-GoldenGate" / "config.plist"
        gg = plistlib.loads(gg_path.read_bytes())
        gg["Kernel"]["Quirks"] = {"DummyPowerManagement": True}
        gg_path.write_bytes(plistlib.dumps(gg))
        kexts, acpi = import_tahoe.default_selection(self.inv)
        plan = import_tahoe.plan_import(
            self.inv, kexts, acpi, "ForbiddenItlwm.kext",
            esp_free_bytes=1024 * 1024)
        import_tahoe.apply_import(self.efi, plan, self.inv,
                                  Path(self.tmp.name) / "b.tar")
        gg = plistlib.loads(gg_path.read_bytes())
        self.assertTrue(gg["Kernel"]["Emulate"]["DummyPowerManagement"])
        self.assertNotIn("DummyPowerManagement", gg["Kernel"]["Quirks"])

    def test_apply_copies_backs_up_and_is_idempotent(self):
        kexts, acpi = import_tahoe.default_selection(self.inv)
        plan = import_tahoe.plan_import(
            self.inv, kexts, acpi, "ForbiddenItlwm.kext",
            esp_free_bytes=1024 * 1024)
        backup = Path(self.tmp.name) / "esp-backup.tar"
        tahoe_before = (self.efi / "OC" / "config.plist").read_bytes()
        result = import_tahoe.apply_import(self.efi, plan, self.inv,
                                           backup)
        self.assertTrue(backup.is_file())
        self.assertIn("Kexts/ForbiddenItlwm.kext", result["copied"])
        self.assertTrue((self.efi / "OC-GoldenGate" / "Kexts"
                         / "ForbiddenItlwm.kext").is_dir())
        self.assertTrue((self.efi / "OC-GoldenGate" / "ACPI"
                         / "SSDT-TPD0.aml").is_file())
        # Tahoe untouched.
        self.assertEqual(tahoe_before,
                         (self.efi / "OC" / "config.plist").read_bytes())
        gg = plistlib.loads((self.efi / "OC-GoldenGate"
                             / "config.plist").read_bytes())
        entries = {e["BundlePath"]: e for e in gg["Kernel"]["Add"]}
        self.assertTrue(entries["ForbiddenItlwm.kext"]["Enabled"])
        self.assertEqual(entries["ForbiddenItlwm.kext"]["MinKernel"],
                         "25.0.0")
        self.assertTrue(entries["HaoExec.kext"]["Enabled"])
        # Idempotent second run (fresh inventory/plan).
        inv2 = import_tahoe.inventory(self.efi)
        k2, a2 = import_tahoe.default_selection(inv2)
        plan2 = import_tahoe.plan_import(
            inv2, k2, a2, "ForbiddenItlwm.kext",
            esp_free_bytes=1024 * 1024)
        self.assertEqual(plan2.copy_kexts, [])
        import_tahoe.apply_import(self.efi, plan2, inv2,
                                  Path(self.tmp.name) / "b2.tar")
        gg2 = plistlib.loads((self.efi / "OC-GoldenGate"
                              / "config.plist").read_bytes())
        bundles = [e["BundlePath"] for e in gg2["Kernel"]["Add"]]
        self.assertEqual(len(bundles), len(set(bundles)))

    def test_import_after_refind_shim_layout(self):
        # Separate mode after the rEFInd shim: Tahoe lives in
        # OC-Tahoe, EFI/OC is only the shim. Inventory/apply must
        # read OC-Tahoe and leave both it and the shim untouched.
        (self.efi / "OC").rename(self.efi / "OC-Tahoe")
        (self.efi / "OC").mkdir()
        (self.efi / "OC" / "OpenCore.efi").write_bytes(b"refind-shim")
        (self.efi / "OC" / "refind.conf").write_text("timeout 5\n")
        inv = import_tahoe.inventory(self.efi)
        self.assertEqual(inv.wifi_inferred, "ForbiddenItlwm.kext")
        kexts, acpi = import_tahoe.default_selection(inv)
        plan = import_tahoe.plan_import(
            inv, kexts, acpi, "ForbiddenItlwm.kext",
            esp_free_bytes=1024 * 1024)
        tahoe_before = (self.efi / "OC-Tahoe"
                        / "config.plist").read_bytes()
        result = import_tahoe.apply_import(
            self.efi, plan, inv, Path(self.tmp.name) / "shim.tar")
        self.assertIn("Kexts/ForbiddenItlwm.kext", result["copied"])
        self.assertEqual(tahoe_before, (self.efi / "OC-Tahoe"
                                        / "config.plist").read_bytes())
        self.assertEqual((self.efi / "OC" / "OpenCore.efi").read_bytes(),
                         b"refind-shim")

    def test_apply_refuses_shortfall_and_conflicts(self):
        # Essential Lilu alone exceeds 10 bytes: even after cleanup
        # and priority trimming it cannot fit, so apply refuses.
        plan = import_tahoe.plan_import(
            self.inv, ["Lilu.kext"], [], "ForbiddenItlwm.kext",
            esp_free_bytes=10)
        with self.assertRaises(ValueError):
            import_tahoe.apply_import(
                self.efi, plan, self.inv,
                Path(self.tmp.name) / "x.tar")


if __name__ == "__main__":
    unittest.main()
