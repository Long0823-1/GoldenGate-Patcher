import os
import plistlib
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from ggpatcher import assistant_app, container as container_mod, esp  # noqa: E402
from ggpatcher.cli import main  # noqa: E402
from ggpatcher.options import Options  # noqa: E402


def tahoe_config():
    return {
        "Kernel": {"Add": [
            {"BundlePath": "Lilu.kext", "Enabled": True},
            {"BundlePath": "WhateverGreen.kext", "Enabled": True},
            {"BundlePath": "VoodooI2C.kext", "Enabled": True},
            {"BundlePath": "AppleALC.kext", "Enabled": True},
            {"BundlePath": "ForbiddenItlwm.kext", "Enabled": True},
            {"BundlePath": "AppleIntelCPUPowerManagement.kext",
             "Enabled": True},
        ]},
        "ACPI": {"Add": [{"Path": "SSDT-TPD0.aml", "Enabled": True}]},
        "UEFI": {"Drivers": [
            {"Path": "OpenRuntime.efi", "Enabled": True},
            {"Path": "OpenCanopy.efi", "Enabled": True},
        ]},
        "Misc": {
            "Boot": {"LauncherOption": "Full", "PickerMode": "External"},
            "Security": {"ScanPolicy": 0},
            "Entries": [{"Name": "Windows", "Path": r"\EFI\MS\boot.efi",
                         "Enabled": True}],
            "Tools": [{"Name": "Shell", "Path": "OpenShell.efi",
                       "Enabled": True}],
        },
        "NVRAM": {"Add": {esp.BOOT_ARGS_GUID: {
            "boot-args": "-btleadv amfi_get_out_of_my_way=1"}}},
        "PlatformInfo": {"Generic": {"SystemProductName": "MacBookPro15,2"}},
    }


class PickerConfigTest(unittest.TestCase):
    def test_tahoe_picker_narrowed_entries_auxiliary(self):
        prepared, changed = esp.prepare_tahoe_config_for_refind(
            tahoe_config())
        self.assertTrue(changed)
        boot = prepared["Misc"]["Boot"]
        self.assertEqual(boot["InstanceIdentifier"], "Tahoe")
        self.assertTrue(boot["HideAuxiliary"])
        self.assertEqual(boot["LauncherOption"], "Disabled")
        self.assertEqual(prepared["Misc"]["Security"]["ScanPolicy"],
                         esp.SCAN_POLICY_DEFAULT)
        # User entry kept but auxiliary; Tahoe boot-args untouched.
        self.assertTrue(prepared["Misc"]["Entries"][0]["Auxiliary"])
        self.assertEqual(
            prepared["NVRAM"]["Add"][esp.BOOT_ARGS_GUID]["boot-args"],
            "-btleadv amfi_get_out_of_my_way=1")
        again, changed_again = esp.prepare_tahoe_config_for_refind(
            prepared)
        self.assertFalse(changed_again)
        self.assertEqual(again, prepared)

    def test_existing_tahoe_instance_id_kept_usb_scan_kept(self):
        config = tahoe_config()
        config["Misc"]["Boot"]["InstanceIdentifier"] = "OC-TAHOE"
        config["Misc"]["Security"]["ScanPolicy"] = (
            esp.SCAN_FS_LOCK | esp.SCAN_DEVICE_LOCK
            | esp.SCAN_ALLOW_FS_APFS | esp.SCAN_ALLOW_FS_ESP
            | 0x00200000)   # USB device allowed
        prepared, _ = esp.prepare_tahoe_config_for_refind(config)
        self.assertEqual(prepared["Misc"]["Boot"]["InstanceIdentifier"],
                         "OC-TAHOE")
        policy = prepared["Misc"]["Security"]["ScanPolicy"]
        self.assertTrue(policy & 0x00200000)          # USB kept
        self.assertFalse(policy & esp.SCAN_ALLOW_FS_ESP)  # ESP dropped
        self.assertTrue(policy & esp.SCAN_ALLOW_FS_APFS)

    def test_gg_picker_cleared_and_verbose_default_on(self):
        gg, _ = esp.make_golden_gate_config(tahoe_config(), "intel-kbl")
        boot = gg["Misc"]["Boot"]
        self.assertEqual(boot["InstanceIdentifier"], "GoldenGate")
        self.assertTrue(boot["HideAuxiliary"])
        self.assertEqual(gg["Misc"]["Entries"], [])
        self.assertEqual(gg["Misc"]["Tools"], [])
        self.assertFalse(gg["Misc"]["Security"]["AllowSetDefault"])
        args = gg["NVRAM"]["Add"][esp.BOOT_ARGS_GUID]["boot-args"]
        self.assertIn("-v", args.split())
        self.assertIn("amfi_get_out_of_my_way=1", args)   # flags kept
        self.assertIn("boot-args",
                      gg["NVRAM"]["Delete"][esp.BOOT_ARGS_GUID])
        self.assertTrue(esp.verbose_boot_enabled(gg))

    def test_scan_policy_always_apfs_only_shape(self):
        # hao-patcher's audit accepts the recorded APFS-only ScanPolicy
        # family reason only for values in this shape (locks set, APFS
        # allowed, HFS/ESP/NTFS/EXT cleared); every policy the picker
        # standard can produce must stay inside it, whatever Tahoe had.
        other_fs = (esp.SCAN_ALLOW_FS_HFS | esp.SCAN_ALLOW_FS_ESP
                    | esp.SCAN_ALLOW_FS_NTFS | esp.SCAN_ALLOW_FS_EXT)
        for existing in (None, 0, esp.SCAN_POLICY_DEFAULT,
                         0xFFFFFFFF, 0x00200000,
                         esp.SCAN_ALLOW_FS_HFS | 0x00010000):
            policy = esp.picker_scan_policy(existing)
            self.assertEqual(
                policy & (esp.SCAN_FS_LOCK | esp.SCAN_DEVICE_LOCK
                          | esp.SCAN_ALLOW_FS_APFS),
                esp.SCAN_FS_LOCK | esp.SCAN_DEVICE_LOCK
                | esp.SCAN_ALLOW_FS_APFS, existing)
            self.assertFalse(policy & other_fs, existing)

    def test_verbose_toggle_off_removes_only_v(self):
        gg, _ = esp.make_golden_gate_config(
            tahoe_config(), "intel-kbl", verbose_boot=False)
        args = gg["NVRAM"]["Add"][esp.BOOT_ARGS_GUID]["boot-args"]
        self.assertNotIn("-v", args.split())
        self.assertIn("amfi_get_out_of_my_way=1", args)
        # Toggle on a config with no boot-args but known NVRAM value.
        config = tahoe_config()
        del config["NVRAM"]
        gg2, _ = esp.make_golden_gate_config(
            config, "intel-kbl", verbose_boot=True,
            nvram_boot_args="amfi_get_out_of_my_way=1")
        args2 = gg2["NVRAM"]["Add"][esp.BOOT_ARGS_GUID]["boot-args"]
        self.assertEqual(set(args2.split()),
                         {"amfi_get_out_of_my_way=1", "-v",
                          "debug=0x100", "keepsyms=1"})
        # Unknown NVRAM: -v added without Delete (never wipe flags).
        gg3, _ = esp.make_golden_gate_config(
            config, "intel-kbl", verbose_boot=True)
        self.assertNotIn(
            "boot-args",
            gg3["NVRAM"].get("Delete", {}).get(esp.BOOT_ARGS_GUID, []))

    def test_verbose_panic_capture_on_gg_side(self):
        # Measured 2026-12-30: GG kernel panic before launchd
        # left no log; verbose standard must capture it.
        gg, _ = esp.make_golden_gate_config(tahoe_config(), "intel-kbl")
        debug = gg["Misc"]["Debug"]
        self.assertTrue(debug["AppleDebug"])
        self.assertTrue(debug["ApplePanic"])
        self.assertEqual(debug["Target"], 67)
        self.assertFalse(gg["Kernel"]["Quirks"]["PanicNoKextDump"])
        args = gg["NVRAM"]["Add"][esp.BOOT_ARGS_GUID]["boot-args"]
        self.assertIn("debug=0x100", args.split())
        self.assertIn("keepsyms=1", args.split())

    def test_options_defaults(self):
        opts = Options()
        self.assertTrue(opts.verbose_boot)
        self.assertTrue(opts.bundle_assistant_app)
        self.assertEqual(opts.validate(), [])
        self.assertTrue(Options(partition_name="Macintosh HD").validate())
        self.assertTrue(Options(verbose_boot="yes").validate())


class ContentVisibilityTest(unittest.TestCase):
    def _preboot(self, root):
        volume = root / "Preboot"
        group = volume / "12345678-1234-1234-1234-1234567890AB"
        core = group / "System" / "Library" / "CoreServices"
        core.mkdir(parents=True)
        (core / "boot.efi").write_bytes(b"boot")
        return volume, group, core

    def test_merge_rules(self):
        self.assertEqual(esp.merge_content_visibility(None, "GoldenGate"),
                         b"GoldenGate:Disabled")
        self.assertEqual(
            esp.merge_content_visibility(b"Other:Disabled", "GoldenGate"),
            b"Other,GoldenGate:Disabled")
        # Global Disabled would hide it from its own picker: replaced.
        self.assertEqual(
            esp.merge_content_visibility(b"Disabled", "GoldenGate"),
            b"GoldenGate:Disabled")
        with self.assertRaises(ValueError):
            esp.merge_content_visibility(b"nonsense!", "GoldenGate")

    def test_apply_preboot_and_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            volume, group, core = self._preboot(Path(d))
            report = esp.apply_content_visibility(
                volume, "GoldenGate", "preboot")
            self.assertEqual(report.problems, [])
            for target in (volume / ".contentVisibility",
                           group / ".contentVisibility",
                           core / ".contentVisibility"):
                self.assertEqual(target.read_bytes(),
                                 b"GoldenGate:Disabled")
            again = esp.apply_content_visibility(
                volume, "GoldenGate", "preboot")
            self.assertEqual(again.written, [])
            recovery = Path(d) / "Recovery"
            rgroup = recovery / "12345678-1234-1234-1234-1234567890CD"
            (rgroup / "com.apple.recovery.boot").mkdir(parents=True)
            report = esp.apply_content_visibility(
                recovery, "Tahoe", "recovery")
            self.assertEqual(report.problems, [])
            self.assertEqual(
                (rgroup / "com.apple.recovery.boot"
                 / ".contentVisibility").read_bytes(), b"Tahoe:Disabled")
            # Not a volume shape: refused, nothing written.
            empty = Path(d) / "empty"
            empty.mkdir()
            report = esp.apply_content_visibility(
                empty, "Tahoe", "preboot")
            self.assertTrue(report.problems)
            self.assertFalse((empty / ".contentVisibility").exists())


def make_efi(root: Path, sizes=None) -> Path:
    sizes = sizes or {}
    efi = root / "EFI"
    oc = efi / "OC"
    (oc / "Drivers").mkdir(parents=True)
    (oc / "ACPI").mkdir()
    (oc / "OpenCore.efi").write_bytes(b"o" * sizes.get("oc", 100))
    (oc / "config.plist").write_bytes(plistlib.dumps(tahoe_config()))
    for name in ("OpenRuntime.efi", "OpenCanopy.efi"):
        (oc / "Drivers" / name).write_bytes(
            b"d" * sizes.get(name, 100))
    (oc / "ACPI" / "SSDT-TPD0.aml").write_bytes(b"a" * 50)
    for bundle in ("Lilu.kext", "WhateverGreen.kext", "VoodooI2C.kext",
                   "AppleALC.kext", "ForbiddenItlwm.kext",
                   "AppleIntelCPUPowerManagement.kext"):
        p = oc / "Kexts" / bundle / "Contents" / "MacOS"
        p.mkdir(parents=True)
        (p / "bin").write_bytes(b"k" * sizes.get(bundle, 100))
    return efi


class SlimPriorityTest(unittest.TestCase):
    def test_tiers(self):
        self.assertEqual(esp.kext_tier("HaoExec.kext"), 0)
        self.assertEqual(esp.kext_tier("VirtualSMC.kext"), 0)
        self.assertEqual(esp.kext_tier("SMCProcessor.kext"), 0)
        self.assertEqual(esp.kext_tier("WhateverGreen.kext"), 1)
        self.assertEqual(esp.kext_tier("VoodooI2C.kext"), 1)
        self.assertEqual(esp.kext_tier("AppleALC.kext"), 2)
        self.assertEqual(esp.kext_tier("ForbiddenItlwm.kext"), 3)
        self.assertEqual(esp.kext_tier("IntelBluetoothFirmware.kext"), 3)
        self.assertEqual(esp.kext_tier("SomethingElse.kext"), 4)

    def test_priority_trimming_excludes_wifi_then_audio(self):
        with tempfile.TemporaryDirectory() as d:
            efi = make_efi(Path(d), {"ForbiddenItlwm.kext": 10000,
                                     "AppleALC.kext": 5000})
            config = tahoe_config()
            # Room for essential+GPU/input+ACPI+drivers, not Wi-Fi.
            plan = esp.slim_oc_plan(efi / "OC", config, free_bytes=2000)
            excluded = {i.key for i in plan.excluded}
            self.assertIn("ForbiddenItlwm.kext", excluded)
            self.assertTrue(plan.fits)
            gg, _ = esp.make_golden_gate_config(config, "intel-kbl")
            disabled = esp.apply_slim_exclusions(gg, plan)
            self.assertIn("ForbiddenItlwm.kext", disabled)
            entries = {e["BundlePath"]: e
                       for e in gg["Kernel"]["Add"]}
            self.assertFalse(entries["ForbiddenItlwm.kext"]["Enabled"])
            self.assertTrue(entries["WhateverGreen.kext"]["Enabled"])
            # Tighter: audio goes too, GPU/input stays.
            plan2 = esp.slim_oc_plan(efi / "OC", config, free_bytes=700)
            self.assertIn("AppleALC.kext",
                          {i.key for i in plan2.excluded})
            self.assertNotIn("WhateverGreen.kext",
                             {i.key for i in plan2.excluded})

    def test_install_separate_trims_and_reports(self):
        with tempfile.TemporaryDirectory() as d:
            efi = make_efi(Path(d), {"ForbiddenItlwm.kext": 100000})
            report = esp.install_separate_config(
                efi, "intel-kbl", backup=False, esp_free_bytes=3000)
            self.assertTrue(any("ForbiddenItlwm" in e
                                for e in report.excluded))
            self.assertFalse((efi / "OC-GoldenGate" / "Kexts"
                              / "ForbiddenItlwm.kext").exists())
            gg = plistlib.loads((efi / "OC-GoldenGate"
                                 / "config.plist").read_bytes())
            entries = {e["BundlePath"]: e for e in gg["Kernel"]["Add"]}
            self.assertFalse(entries["ForbiddenItlwm.kext"]["Enabled"])
            self.assertTrue(entries["HaoExec.kext"]["Enabled"])
            self.assertTrue(esp.verbose_boot_enabled(gg))


class EspCleanupTest(unittest.TestCase):
    def _efi_with_junk(self, root):
        efi = make_efi(root)
        oc = efi / "OC"
        (oc / "opencore-2026-12-30-120000.txt").write_bytes(b"x" * 5000)
        (efi / ".DS_Store").write_bytes(b"x" * 100)
        for i, stamp in enumerate(("20260101-000000", "20260102-000000",
                                   "20260103-000000")):
            p = oc / f"config.plist.bak-{stamp}"
            p.write_bytes(b"x" * 1000)
            os.utime(p, (1000 + i, 1000 + i))
        # GG tree with an unreferenced bundle.
        gg = efi / "OC-GoldenGate"
        (gg / "Kexts" / "Unused.kext").mkdir(parents=True)
        (gg / "Kexts" / "Unused.kext" / "bin").write_bytes(b"x" * 4000)
        gg_config = {"Kernel": {"Add": [
            {"BundlePath": "HaoExec.kext", "Enabled": True}]},
            "Misc": {"Boot": {"PickerMode": "Builtin"}}}
        (gg / "config.plist").write_bytes(plistlib.dumps(gg_config))
        return efi

    def test_plan_enumerates_never_tahoe_boot_material(self):
        with tempfile.TemporaryDirectory() as d:
            efi = self._efi_with_junk(Path(d))
            plan = esp.esp_cleanup_plan(efi)
            paths = [i.path for i in plan.items]
            self.assertTrue(any("opencore-" in p for p in paths))
            self.assertTrue(any("Unused.kext" in p for p in paths))
            # Newest config backup kept, two older listed.
            backups = [p for p in paths if "config.plist.bak-" in p]
            self.assertEqual(len(backups), 2)
            self.assertFalse(any("20260103" in p for p in backups))
            # Tahoe kexts/drivers never candidates.
            self.assertFalse(any("Lilu.kext" in p for p in paths))
            self.assertFalse(any("OpenRuntime" in p for p in paths))
            self.assertIn("削除前に列挙", plan.render())

    def test_ensure_space_noop_when_sufficient(self):
        with tempfile.TemporaryDirectory() as d:
            efi = self._efi_with_junk(Path(d))
            report = esp.ensure_esp_space(efi, needed_bytes=10,
                                          free_bytes=10 ** 9)
            self.assertEqual(report.deleted, [])
            self.assertTrue((efi / "OC"
                             / "opencore-2026-12-30-120000.txt").exists())

    def test_ensure_space_deletes_only_as_needed(self):
        with tempfile.TemporaryDirectory() as d:
            efi = self._efi_with_junk(Path(d))
            # Need 4000 more bytes: junk+log suffice, backups kept.
            report = esp.ensure_esp_space(efi, needed_bytes=5000,
                                          free_bytes=1000)
            self.assertTrue(report.sufficient)
            self.assertTrue(report.lines())
            self.assertFalse(any("config.plist.bak-" in i.path
                                 for i in report.deleted))
            self.assertTrue((efi / "OC"
                             / "config.plist.bak-20260101-000000")
                            .exists())


class VolumeNamingTest(unittest.TestCase):
    def _apfs(self):
        def group(ref, system, data):
            return {"ContainerReference": ref, "Volumes": [
                {"Name": system, "Roles": ["System"],
                 "DeviceIdentifier": ref + "s1"},
                {"Name": data, "Roles": ["Data"],
                 "DeviceIdentifier": ref + "s2"},
                {"Name": "Preboot", "Roles": ["Preboot"],
                 "DeviceIdentifier": ref + "s3"},
                {"Name": "Recovery", "Roles": ["Recovery"],
                 "DeviceIdentifier": ref + "s4"},
                {"Name": "VM", "Roles": ["VM"],
                 "DeviceIdentifier": ref + "s5"},
            ]}
        return {"Containers": [group("disk1", "Macintosh HD",
                                     "Macintosh HD - Data"),
                               group("disk2", "Golden Gate",
                                     "Data")]}

    def test_find_groups_and_rename_need(self):
        tahoe, gg, problems = container_mod.find_volume_groups(
            self._apfs(), "disk1")
        self.assertEqual(problems, [])
        self.assertEqual(gg.container, "disk2")
        notes, rename = container_mod.volume_name_report(gg)
        self.assertEqual(rename, "disk2s2")
        self.assertTrue(any("Golden Gate - Data" in n for n in notes))
        self.assertEqual(container_mod.gg_volume_names()["Data"],
                         "Golden Gate - Data")


class AssistantAppTest(unittest.TestCase):
    def _app(self, root, version="1.0"):
        app = root / "GoldenGatePatcher.app"
        (app / "Contents" / "MacOS").mkdir(parents=True)
        (app / "Contents" / "MacOS"
         / "GoldenGatePatcher").write_bytes(b"bin")
        (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(
            {"CFBundleShortVersionString": version}))
        return app

    def test_install_skip_and_replace(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            app = self._app(root / "src", "1.0")
            data = root / "Data"
            data.mkdir()
            report = assistant_app.install_assistant_app(data, app)
            self.assertTrue(report.installed)
            dest = data / "Applications" / "GoldenGatePatcher.app"
            self.assertTrue((dest / "Contents" / "MacOS"
                             / "GoldenGatePatcher").is_file())
            again = assistant_app.install_assistant_app(data, app)
            self.assertTrue(again.already_current)
            newer = self._app(root / "src2", "2.0")
            replaced = assistant_app.install_assistant_app(data, newer)
            self.assertTrue(replaced.installed)
            self.assertEqual(replaced.version, "2.0")
            missing = assistant_app.install_assistant_app(data, None)
            self.assertTrue(missing.skipped_reason)

    def test_find_explicit(self):
        with tempfile.TemporaryDirectory() as d:
            app = self._app(Path(d))
            self.assertEqual(
                assistant_app.find_assistant_app(str(app)), app)
            self.assertIsNone(assistant_app.find_assistant_app(
                str(Path(d) / "nope.app"),
                package_file=Path(d) / "x.py", cwd=Path(d)))


class CliStandardTest(unittest.TestCase):
    def test_picker_and_cleanup_and_separate_plan(self):
        with tempfile.TemporaryDirectory() as d:
            efi = make_efi(Path(d))
            self.assertEqual(main(["picker", "plan",
                                   "--efi-dir", str(efi)]), 0)
            self.assertEqual(main(["esp-cleanup", "plan",
                                   "--efi-dir", str(efi)]), 0)
            self.assertEqual(main(["separate-config", "plan",
                                   "--efi-dir", str(efi)]), 0)
            backup = Path(d) / "esp.tar"
            self.assertEqual(main([
                "picker", "apply", "--efi-dir", str(efi),
                "--no-verbose-boot", "--execute", "--confirm",
                "--backup", str(backup)]), 0)
            tahoe = plistlib.loads((efi / "OC"
                                    / "config.plist").read_bytes())
            self.assertEqual(
                tahoe["Misc"]["Boot"]["InstanceIdentifier"], "Tahoe")


if __name__ == "__main__":
    unittest.main()
