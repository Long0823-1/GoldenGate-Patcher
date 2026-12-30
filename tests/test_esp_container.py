import copy
import json
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from ggpatcher import container as container_mod, esp  # noqa: E402
from ggpatcher.cli import assemble_command, main  # noqa: E402
from ggpatcher.options import Options  # noqa: E402
from ggpatcher.plan import GIB  # noqa: E402


def tahoe_config():
    return {
        "Kernel": {
            "Add": [
                {"BundlePath": "Lilu.kext", "Enabled": True,
                 "MinKernel": "", "MaxKernel": ""},
                {"BundlePath": "AppleIntelCPUPowerManagement.kext",
                 "Enabled": True},
                {"BundlePath": "AppleIntelCPUPowerManagementClient.kext",
                 "Enabled": True},
            ],
            "Quirks": {"DummyPowerManagement": False},
        },
        "DeviceProperties": {"Add": {esp.IGPU_PATH: {
            "AAPL,ig-platform-id": bytes.fromhex("00001659")}}},
        "PlatformInfo": {"Generic": {"SystemProductName": "MacBookPro15,2"}},
    }


class EspMergeTest(unittest.TestCase):
    def test_merge_preserves_existing_and_gates_kexts(self):
        config = tahoe_config()
        merged, report = esp.merge_config(config, "intel-kbl", 0x5917)
        bundles = [e["BundlePath"] for e in merged["Kernel"]["Add"]]
        self.assertIn("Lilu.kext", bundles)                 # Tahoe's, kept
        self.assertEqual(report.added_kexts, list(esp.GG_KEXTS))
        for entry in merged["Kernel"]["Add"]:
            if entry["BundlePath"] in esp.GG_KEXTS:
                self.assertEqual(entry["MinKernel"], "27.0.0")
        self.assertEqual(merged["PlatformInfo"], config["PlatformInfo"])
        self.assertEqual(config, tahoe_config())            # input untouched

    def test_aicpm_disabled_and_dummy_pm_on(self):
        merged, report = esp.merge_config(tahoe_config(), "intel-kbl")
        self.assertEqual(len(report.disabled_kexts), 2)
        # OpenCore reads it from Kernel.Emulate; the Quirks entry
        # Tahoe's fixture carries is inert and must be removed.
        self.assertTrue(merged["Kernel"]["Emulate"]["DummyPowerManagement"])
        self.assertNotIn("DummyPowerManagement", merged["Kernel"]["Quirks"])
        for entry in merged["Kernel"]["Add"]:
            if "AppleIntelCPUPowerManagement" in entry["BundlePath"]:
                self.assertFalse(entry["Enabled"])

    def test_dummy_pm_migrates_from_quirks_keeping_emulate(self):
        # The real OC-GoldenGate config (2026-12-30) carried the
        # inert Kernel.Quirks entry earlier versions wrote; merging
        # again must move it to Kernel.Emulate, keep Cpuid1Data/Mask,
        # and report the change so the file is rewritten.
        config = tahoe_config()
        config["Kernel"]["Quirks"]["DummyPowerManagement"] = True
        config["Kernel"]["Emulate"] = {
            "Cpuid1Data": bytes(16), "Cpuid1Mask": bytes(16)}
        merged, report = esp.merge_config(config, "intel-kbl")
        self.assertTrue(report.dummy_power_management)
        self.assertTrue(merged["Kernel"]["Emulate"]["DummyPowerManagement"])
        self.assertEqual(merged["Kernel"]["Emulate"]["Cpuid1Data"],
                         bytes(16))
        self.assertNotIn("DummyPowerManagement", merged["Kernel"]["Quirks"])
        again, report2 = esp.merge_config(merged, "intel-kbl")
        self.assertFalse(report2.dummy_power_management)
        self.assertEqual(again, merged)

    def test_dummy_pm_already_in_emulate_no_change(self):
        config = tahoe_config()
        del config["Kernel"]["Quirks"]["DummyPowerManagement"]
        config["Kernel"]["Emulate"] = {"DummyPowerManagement": True}
        merged, report = esp.merge_config(config, "generic-software",
                                          kexts=())
        self.assertFalse(report.dummy_power_management)
        self.assertTrue(merged["Kernel"]["Emulate"]["DummyPowerManagement"])

    def test_idempotent(self):
        merged, _ = esp.merge_config(tahoe_config(), "intel-kbl", 0x5917)
        again, report = esp.merge_config(merged, "intel-kbl", 0x5917)
        self.assertFalse(report.changed)
        self.assertEqual(again, merged)

    def test_existing_ig_platform_id_never_overwritten(self):
        merged, report = esp.merge_config(tahoe_config(), "intel-cfl", 0x3EA0)
        props = merged["DeviceProperties"]["Add"][esp.IGPU_PATH]
        self.assertEqual(props["AAPL,ig-platform-id"],
                         bytes.fromhex("00001659"))         # Tahoe's value
        self.assertIn("AAPL,ig-platform-id", report.gpu_properties_kept)
        self.assertIn("framebuffer-stolenmem", report.gpu_properties_set)

    def test_ig_platform_id_defaults(self):
        merged, _ = esp.merge_config({}, "intel-kbl")
        props = merged["DeviceProperties"]["Add"][esp.IGPU_PATH]
        self.assertEqual(props["AAPL,ig-platform-id"],
                         bytes.fromhex("00001B59"))
        merged, _ = esp.merge_config({}, "intel-kbl", 0x5917)
        props = merged["DeviceProperties"]["Add"][esp.IGPU_PATH]
        self.assertEqual(props["AAPL,ig-platform-id"],
                         bytes.fromhex("00001659"))
        merged, _ = esp.merge_config({}, "intel-cfl", 0x3E9B)
        props = merged["DeviceProperties"]["Add"][esp.IGPU_PATH]
        self.assertEqual(props["AAPL,ig-platform-id"],
                         bytes.fromhex("00009B3E"))

    def test_amd_and_generic_set_no_igpu_properties(self):
        for family in ("amd-polaris", "generic-software"):
            merged, report = esp.merge_config({}, family)
            self.assertEqual(report.gpu_properties_set, [])
            self.assertNotIn("DeviceProperties", merged)

    def test_backup_and_merge_file(self):
        with tempfile.TemporaryDirectory() as d:
            efi = Path(d) / "EFI"
            (efi / "OC").mkdir(parents=True)
            config_path = efi / "OC" / "config.plist"
            config_path.write_bytes(plistlib.dumps(tahoe_config()))
            backup = esp.backup_esp(efi, stamp="test")
            self.assertTrue((backup / "OC" / "config.plist").is_file())
            with self.assertRaises(FileExistsError):
                esp.backup_esp(efi, stamp="test")
            report = esp.merge_config_file(config_path, "intel-kbl", 0x5917)
            self.assertTrue(report.changed)
            merged = plistlib.loads(config_path.read_bytes())
            self.assertTrue(
                merged["Kernel"]["Emulate"]["DummyPowerManagement"])
            self.assertNotIn("DummyPowerManagement",
                             merged["Kernel"]["Quirks"])
            self.assertEqual(
                len(list((efi / "OC").glob("config.plist.bak-*"))), 1)


def apfs_list(target_volumes=(), target_size=80 * GIB):
    return {"Containers": [
        {"ContainerReference": "disk1",
         "PhysicalStores": [{"DeviceIdentifier": "disk0s2"}],
         "CapacityCeiling": 160 * GIB,
         "Volumes": [{"DeviceIdentifier": "disk1s1", "Name": "Tahoe",
                      "Roles": ["System"]}]},
        {"ContainerReference": "disk5",
         "PhysicalStores": [{"DeviceIdentifier": "disk0s3"}],
         "CapacityCeiling": target_size,
         "Volumes": list(target_volumes)},
    ]}


class ContainerTest(unittest.TestCase):
    def test_fresh_container_ok(self):
        t = container_mod.validate_container(
            apfs_list([{"DeviceIdentifier": "disk5s1",
                        "Name": "Golden Gate", "Roles": []}]),
            "disk5", running_container="disk1")
        self.assertTrue(t.ok, t.refusals)
        self.assertEqual((t.store, t.whole_disk, t.esp_candidate),
                         ("disk0s3", "disk0", "disk0s1"))

    def test_tahoe_container_refused(self):
        t = container_mod.validate_container(apfs_list(), "disk1", "disk1")
        self.assertFalse(t.ok)

    def test_missing_and_malformed_refused(self):
        self.assertFalse(container_mod.validate_container(
            apfs_list(), "disk9", "disk1").ok)
        self.assertFalse(container_mod.validate_container(
            apfs_list(), "disk0s3", "disk1").ok)

    def test_nonempty_container_refused(self):
        t = container_mod.validate_container(
            apfs_list([{"DeviceIdentifier": "disk5s1", "Name": "Old",
                        "Roles": ["System"]}]),
            "disk5", "disk1")
        self.assertFalse(t.ok)
        self.assertIn("not empty", t.refusals[0])

    def test_too_small_refused(self):
        t = container_mod.validate_container(
            apfs_list(target_size=30 * GIB), "disk5", "disk1")
        self.assertFalse(t.ok)

    def test_multiple_stores_refused(self):
        data = apfs_list()
        data["Containers"][1]["PhysicalStores"].append(
            {"DeviceIdentifier": "disk0s4"})
        self.assertFalse(container_mod.validate_container(
            data, "disk5", "disk1").ok)

    def test_tahoe_store_refused(self):
        data = apfs_list()
        data["Containers"][1]["PhysicalStores"] = [
            {"DeviceIdentifier": "disk0s2"}]
        t = container_mod.validate_container(data, "disk5", "disk1")
        self.assertFalse(t.ok)
        self.assertTrue(any("Tahoe" in r for r in t.refusals))


class OptionsCliTest(unittest.TestCase):
    def test_options_round_trip_and_validation(self):
        opts = Options(mode="usb", usb_device="disk4", gpu_family="intel-kbl")
        self.assertEqual(opts.validate(), [])
        self.assertEqual(Options.from_dict(json.loads(opts.to_json())), opts)
        self.assertTrue(Options(mode="usb").validate())     # device required
        self.assertTrue(Options(gpu_family="nvidia").validate())
        with self.assertRaises(ValueError):
            Options.from_dict({"bogus": 1})

    def test_assemble_command(self):
        cmd = assemble_command(Options(kit="/kit", work="/work",
                                       container="disk5",
                                       esp_device="disk0s1"))
        self.assertIn("--container", cmd)
        self.assertEqual(cmd[cmd.index("--container") + 1], "disk5")
        self.assertEqual(cmd[cmd.index("--confirm-container") + 1], "disk5")
        self.assertEqual(cmd[cmd.index("--esp") + 1], "disk0s1")
        self.assertNotIn("--disk", cmd)                     # never whole-disk

    def _kit(self, d, partition_target=True):
        kit = Path(d) / "kit"
        kit.mkdir()
        (kit / "kit.json").write_text(json.dumps(
            {"capabilities": {"partition_target": partition_target}}))
        return str(kit)

    def test_install_dry_run_and_execute_gate(self):
        with tempfile.TemporaryDirectory() as d:
            kit = self._kit(d)
            base = ["install", "--kit", kit, "--container", "disk5",
                    "--esp-device", "disk0s1"]
            self.assertEqual(main(base), 0)                 # dry-run plan
            self.assertEqual(main(base + ["--execute"]), 2)  # no confirm
            self.assertEqual(main(base + ["--execute",
                                          "--confirm-container", "disk5"]),
                             3)                             # gate: not connected

    def test_install_kit_without_capability_refused(self):
        # Dry run shows the plan plus the gate reason (rc=0, no write);
        # --execute is refused before any write (rc=3).
        with tempfile.TemporaryDirectory() as d:
            kit = self._kit(d, partition_target=False)
            base = ["install", "--kit", kit, "--container", "disk5",
                    "--esp-device", "disk0s1"]
            self.assertEqual(main(base), 0)
            self.assertEqual(main(base + ["--execute",
                                          "--confirm-container", "disk5"]),
                             3)

    def test_install_via_options_json(self):
        with tempfile.TemporaryDirectory() as d:
            kit = self._kit(d)
            opts = Options(kit=kit, container="disk5", esp_device="disk0s1",
                           gpu_family="intel-kbl", size_gib=80)
            path = Path(d) / "options.json"
            path.write_text(opts.to_json())
            self.assertEqual(main(["install", "--options", str(path)]), 0)

    def test_usb_requires_explicit_device(self):
        self.assertEqual(main(["usb", "--kit", "/kit"]), 2)
        self.assertEqual(main(["usb", "--kit", "/kit",
                               "--usb-device", "disk4"]), 0)
        self.assertEqual(main(["usb", "--kit", "/kit", "--usb-device",
                               "disk4", "--execute",
                               "--confirm-device", "disk4"]), 3)


if __name__ == "__main__":
    unittest.main()


class SeparateConfigTest(unittest.TestCase):
    def test_gg_config_no_min_kernel_smbios_kept(self):
        config = tahoe_config()
        gg, report = esp.make_golden_gate_config(config, "intel-kbl", 0x5917)
        for entry in gg["Kernel"]["Add"]:
            if entry["BundlePath"] in esp.GG_KEXTS:
                self.assertEqual(entry["MinKernel"], "")   # no gate needed
        self.assertEqual(gg["PlatformInfo"], config["PlatformInfo"])
        self.assertTrue(gg["Kernel"]["Emulate"]["DummyPowerManagement"])
        self.assertNotIn("DummyPowerManagement", gg["Kernel"]["Quirks"])
        self.assertEqual(len(report.disabled_kexts), 2)    # AICPM off

    def test_legacy_chainload_entry_removed(self):
        # OpenCore cannot chainload OpenCore (Nested ReRun / Already
        # started, IdeaPad 320 2026-12-30); rEFInd is the entry and
        # Tahoe's config must not offer the dead chainload, in either
        # the device-path or the older relative form.
        config = tahoe_config()
        config["Misc"] = {
            "Entries": [
                {"Name": "Golden Gate",
                 "Path": r"PciRoot(0x0)/Pci(0x17,0x0)/Sata(0x0,0x0,0x0)"
                         r"/HD(2,GPT,GUID,0x109000,0x31800)"
                         r"/\EFI\OC-GoldenGate\OpenCore.efi",
                 "Enabled": True},
                {"Name": "Golden Gate (legacy)",
                 "Path": r"EFI\OC-GoldenGate\OpenCore.efi",
                 "Enabled": True},
                {"Name": "Other", "Path": r"\EFI\Other\boot.efi",
                 "Enabled": True},
            ],
            "BlessOverride": [esp.BLESS_OVERRIDE_PATH,
                              r"\EFI\Other\boot.efi"],
            "Boot": {"LauncherOption": "Full"},
        }
        merged, changed = esp.remove_chainload_entry(config)
        self.assertTrue(changed)
        self.assertEqual([e["Name"] for e in merged["Misc"]["Entries"]],
                         ["Other"])
        self.assertEqual(merged["Misc"]["BlessOverride"],
                         [r"\EFI\Other\boot.efi"])
        again, changed_again = esp.remove_chainload_entry(merged)
        self.assertFalse(changed_again)
        self.assertEqual(again, merged)
        # Input untouched.
        self.assertEqual(len(config["Misc"]["Entries"]), 3)

    def test_prepare_tahoe_config_for_refind(self):
        config = tahoe_config()
        config["Misc"] = {"Boot": {"LauncherOption": "Full",
                                   "Timeout": 5}}
        prepared, changed = esp.prepare_tahoe_config_for_refind(config)
        self.assertTrue(changed)
        # Disabled so Tahoe's OpenCore cannot overwrite the rEFInd
        # BOOTx64.efi; everything else is Tahoe's, untouched.
        self.assertEqual(prepared["Misc"]["Boot"]["LauncherOption"],
                         "Disabled")
        self.assertEqual(prepared["Misc"]["Boot"]["Timeout"], 5)
        self.assertEqual(prepared["PlatformInfo"],
                         config["PlatformInfo"])
        _, changed_again = esp.prepare_tahoe_config_for_refind(prepared)
        self.assertFalse(changed_again)

    def test_gg_config_has_no_chainload_to_itself(self):
        config = tahoe_config()
        config["Misc"] = {"Entries": [{
            "Name": "Golden Gate",
            "Path": r"EFI\OC-GoldenGate\OpenCore.efi",
            "Enabled": True}]}
        gg, _ = esp.make_golden_gate_config(config, "intel-kbl")
        self.assertEqual(gg["Misc"]["Entries"], [])
        self.assertEqual(gg["Misc"]["Boot"]["LauncherOption"],
                         "Disabled")
        # Distinct instance identity from Tahoe's OpenCore.
        self.assertEqual(
            gg["Misc"]["Boot"]["InstanceIdentifier"], "GoldenGate")

    def test_install_separate_config_tree(self):
        with tempfile.TemporaryDirectory() as d:
            efi = Path(d) / "EFI"
            (efi / "OC" / "Drivers").mkdir(parents=True)
            (efi / "OC" / "OpenCore.efi").write_bytes(b"oc")
            config = tahoe_config()
            config["Misc"] = {
                "Entries": [{"Name": "Golden Gate",
                             "Path": r"EFI\OC-GoldenGate\OpenCore.efi",
                             "Enabled": True}],
                "BlessOverride": [esp.BLESS_OVERRIDE_PATH],
                "Boot": {"LauncherOption": "Full"},
            }
            (efi / "OC" / "config.plist").write_bytes(
                plistlib.dumps(config))
            (efi / "BOOT").mkdir()
            (efi / "BOOT" / "BOOTx64.efi").write_bytes(b"original-boot")
            report = esp.install_separate_config(efi, "intel-kbl", 0x5917)
            self.assertTrue(report.copied_oc_tree)
            self.assertTrue(report.chainload_removed)
            self.assertTrue(report.tahoe_config_changed)
            self.assertTrue(Path(report.backup).is_dir())
            # No verified rEFInd binary handed in: plan only, the
            # boot entry is not touched.
            self.assertIsNone(report.refind)
            self.assertEqual(report.refind_plan.version, "0.14.2")
            self.assertEqual(
                (efi / "BOOT" / "BOOTx64.efi").read_bytes(),
                b"original-boot")
            self.assertFalse((efi / "refind").exists())
            gg = plistlib.loads(
                (efi / "OC-GoldenGate" / "config.plist").read_bytes())
            self.assertTrue(any(e["BundlePath"] == "HaoExec.kext"
                                for e in gg["Kernel"]["Add"]))
            tahoe = plistlib.loads((efi / "OC" / "config.plist").read_bytes())
            # Tahoe config: chainload gone, LauncherOption disabled,
            # no Golden Gate kexts.
            self.assertEqual(tahoe["Misc"]["Entries"], [])
            self.assertEqual(tahoe["Misc"]["BlessOverride"], [])
            self.assertEqual(tahoe["Misc"]["Boot"]["LauncherOption"],
                             "Disabled")
            self.assertFalse(any(e["BundlePath"] == "HaoExec.kext"
                                 for e in tahoe["Kernel"]["Add"]))
            # Re-run: tree not recopied, nothing left to remove.
            report2 = esp.install_separate_config(efi, "intel-kbl",
                                                  0x5917)
            self.assertFalse(report2.copied_oc_tree)
            self.assertFalse(report2.chainload_removed)
            self.assertFalse(report2.tahoe_config_changed)

    def test_config_mode_option(self):
        self.assertEqual(Options().config_mode, "separate")
        self.assertEqual(Options(config_mode="merge").validate(), [])
        self.assertTrue(Options(config_mode="bogus").validate())


FAKE_REFIND = b"fake-refind-x64-efi" * 100


def patched_refind_pins():
    """Point the pins at FAKE_REFIND so install/fetch can be tested
    without shipping the real binary in the repo."""
    import hashlib
    from unittest import mock
    return mock.patch.multiple(
        esp,
        REFIND_EFI_SHA256=hashlib.sha256(FAKE_REFIND).hexdigest(),
        REFIND_EFI_SIZE=len(FAKE_REFIND))


def fake_efi_tree(d, gg_loader=True, boot=b"original-bootx64"):
    efi = Path(d) / "EFI"
    (efi / "OC").mkdir(parents=True)
    (efi / "OC" / "OpenCore.efi").write_bytes(b"tahoe-oc")
    config = tahoe_config()
    config["Misc"] = {
        "Entries": [{"Name": "Golden Gate",
                     "Path": r"EFI\OC-GoldenGate\OpenCore.efi",
                     "Enabled": True}],
        "Boot": {"LauncherOption": "Full"},
    }
    (efi / "OC" / "config.plist").write_bytes(plistlib.dumps(config))
    (efi / "OC" / "Drivers").mkdir()
    (efi / "OC" / "Drivers" / "OpenRuntime.efi").write_bytes(b"driver")
    if gg_loader:
        (efi / "OC-GoldenGate").mkdir()
        (efi / "OC-GoldenGate" / "OpenCore.efi").write_bytes(b"gg-oc")
    if boot is not None:
        (efi / "BOOT").mkdir()
        (efi / "BOOT" / "BOOTx64.efi").write_bytes(boot)
    return efi


class RefindTest(unittest.TestCase):
    def test_pins_are_the_measured_official_release(self):
        self.assertEqual(esp.REFIND_VERSION, "0.14.2")
        self.assertEqual(
            esp.REFIND_URL,
            "https://sourceforge.net/projects/refind/files/0.14.2/"
            "refind-bin-0.14.2.zip/download")
        self.assertEqual(
            esp.REFIND_ZIP_SHA256,
            "410c7828c4fec2f2179bd956073522415831d27c00416381b8f71153"
            "c190a311")
        self.assertEqual(
            esp.REFIND_EFI_SHA256,
            "eac079520d3d263b652dcc5330182ccaf42a1d47b5540dbfc545f3eb"
            "145a7e74")
        self.assertEqual(esp.REFIND_EFI_SIZE, 278328)

    def test_refind_conf_exact(self):
        conf = esp.refind_conf()
        self.assertIn("timeout 5\n", conf)
        self.assertIn('default_selection "macOS Tahoe"\n', conf)
        self.assertIn("scanfor manual\n", conf)
        self.assertIn('menuentry "macOS Tahoe" {\n'
                      "    loader /EFI/OC-Tahoe/OpenCore.efi\n}", conf)
        # The firmware entry path itself is the shim, never a loader.
        self.assertNotIn("loader /EFI/OC/OpenCore.efi", conf)
        self.assertIn('menuentry "Golden Gate" {\n'
                      "    loader /EFI/OC-GoldenGate/OpenCore.efi\n}",
                      conf)
        # Manual only: no auto-scan tokens that would add entries.
        self.assertNotIn("scanfor internal", conf)

    def test_refind_plan_render(self):
        text = esp.refind_plan().render()
        for needle in (esp.REFIND_URL, esp.REFIND_ZIP_SHA256,
                       esp.REFIND_EFI_SHA256,
                       "EFI/BOOT/BOOTx64.efi",
                       "EFI/BOOT/BOOTx64-OpenCore.efi",
                       "EFI/refind/refind_x64.efi",
                       "EFI/refind/refind.conf",
                       "EFI/BOOT/refind.conf",
                       "EFI/OC/OpenCore.efi", "EFI/OC/refind.conf",
                       "EFI/OC-Tahoe", "renamed",
                       "timeout 5", "scanfor manual",
                       "/EFI/OC-Tahoe/OpenCore.efi",
                       "/EFI/OC-GoldenGate/OpenCore.efi",
                       "restore", "LauncherOption"):
            self.assertIn(needle, text)

    def test_install_refind_retreat_and_idempotent(self):
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            report = esp.install_refind(efi, FAKE_REFIND)
            self.assertTrue(report.installed)
            self.assertFalse(report.already_installed)
            self.assertTrue(report.renamed_tahoe)
            self.assertTrue(report.retreated)
            self.assertTrue(report.tahoe_config_changed)
            # Tahoe tree renamed intact to OC-Tahoe.
            self.assertEqual(
                (efi / "OC-Tahoe" / "OpenCore.efi").read_bytes(),
                b"tahoe-oc")
            self.assertEqual(
                (efi / "OC-Tahoe" / "Drivers"
                 / "OpenRuntime.efi").read_bytes(), b"driver")
            # EFI/OC is only the rEFInd shim the firmware entry
            # (\\EFI\\OC\\OpenCore.efi) starts.
            self.assertEqual(
                sorted(c.name for c in (efi / "OC").iterdir()),
                ["OpenCore.efi", "refind.conf"])
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             FAKE_REFIND)
            for conf in (efi / "OC" / "refind.conf",
                         efi / "BOOT" / "refind.conf",
                         efi / "refind" / "refind.conf"):
                self.assertEqual(conf.read_text(), esp.refind_conf())
            self.assertEqual((efi / "BOOT" / "BOOTx64.efi").read_bytes(),
                             FAKE_REFIND)
            self.assertEqual(
                (efi / "BOOT" / "BOOTx64-OpenCore.efi").read_bytes(),
                b"original-bootx64")
            self.assertEqual(
                (efi / "refind" / "refind_x64.efi").read_bytes(),
                FAKE_REFIND)
            tahoe = plistlib.loads(
                (efi / "OC-Tahoe" / "config.plist").read_bytes())
            self.assertEqual(tahoe["Misc"]["Entries"], [])
            self.assertEqual(tahoe["Misc"]["Boot"]["LauncherOption"],
                             "Disabled")
            # Stale confs (old-layout loaders) are refreshed on a
            # re-run, which is otherwise already-applied.
            for conf in (efi / "OC" / "refind.conf",
                         efi / "BOOT" / "refind.conf",
                         efi / "refind" / "refind.conf"):
                conf.write_text("loader /EFI/OC/OpenCore.efi\n")
            again = esp.install_refind(efi, FAKE_REFIND)
            self.assertTrue(again.already_installed)
            self.assertFalse(again.renamed_tahoe)
            self.assertFalse(again.retreated)
            self.assertFalse(again.tahoe_config_changed)
            self.assertEqual(
                (efi / "OC" / "refind.conf").read_text(),
                esp.refind_conf())
            self.assertEqual(
                (efi / "BOOT" / "BOOTx64-OpenCore.efi").read_bytes(),
                b"original-bootx64")
            # LauncherOption flipped back by hand is re-disabled.
            tahoe["Misc"]["Boot"]["LauncherOption"] = "Full"
            (efi / "OC-Tahoe" / "config.plist").write_bytes(
                plistlib.dumps(tahoe))
            fixed = esp.install_refind(efi, FAKE_REFIND)
            self.assertTrue(fixed.already_installed)
            self.assertTrue(fixed.tahoe_config_changed)
            # Restore: shim removed, OC-Tahoe back to OC, original
            # BOOTx64.efi back; retreat and EFI/refind/ left.
            esp.restore_refind_entry(efi)
            self.assertFalse((efi / "OC-Tahoe").exists())
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             b"tahoe-oc")
            self.assertEqual(
                (efi / "OC" / "Drivers"
                 / "OpenRuntime.efi").read_bytes(), b"driver")
            self.assertEqual((efi / "BOOT" / "BOOTx64.efi").read_bytes(),
                             b"original-bootx64")
            self.assertTrue(
                (efi / "BOOT" / "BOOTx64-OpenCore.efi").is_file())
            self.assertTrue((efi / "refind" / "refind.conf").is_file())
            restored = plistlib.loads(
                (efi / "OC" / "config.plist").read_bytes())
            self.assertEqual(
                restored["Misc"]["Boot"]["LauncherOption"], "Disabled")
            # A second restore refuses: entry no longer applied.
            with self.assertRaises(ValueError):
                esp.restore_refind_entry(efi)

    def test_install_refind_refusals_write_nothing(self):
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            # Unpinned binary: refused before any write.
            efi = fake_efi_tree(d)
            with self.assertRaises(ValueError):
                esp.install_refind(efi, b"not-refind")
            self.assertEqual((efi / "BOOT" / "BOOTx64.efi").read_bytes(),
                             b"original-bootx64")
            self.assertFalse((efi / "refind").exists())
            self.assertFalse((efi / "OC-Tahoe").exists())
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             b"tahoe-oc")
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            # Menu loader missing: refuse a dangling entry, and do
            # not rename Tahoe first.
            efi = fake_efi_tree(d, gg_loader=False)
            with self.assertRaises(FileNotFoundError):
                esp.install_refind(efi, FAKE_REFIND)
            self.assertFalse((efi / "refind").exists())
            self.assertFalse((efi / "OC-Tahoe").exists())
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            # A differing retreat already present is never overwritten.
            efi = fake_efi_tree(d)
            (efi / "BOOT" / "BOOTx64-OpenCore.efi").write_bytes(b"older")
            with self.assertRaises(FileExistsError):
                esp.install_refind(efi, FAKE_REFIND)
            self.assertEqual((efi / "BOOT" / "BOOTx64.efi").read_bytes(),
                             b"original-bootx64")
            self.assertEqual(
                (efi / "BOOT" / "BOOTx64-OpenCore.efi").read_bytes(),
                b"older")
            self.assertFalse((efi / "OC-Tahoe").exists())

    def test_install_refind_without_existing_bootx64(self):
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d, boot=None)
            report = esp.install_refind(efi, FAKE_REFIND)
            self.assertTrue(report.installed)
            self.assertTrue(report.renamed_tahoe)
            self.assertFalse(report.retreated)
            self.assertEqual((efi / "BOOT" / "BOOTx64.efi").read_bytes(),
                             FAKE_REFIND)
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             FAKE_REFIND)
            # No retreat was kept: restore refuses before removing
            # the shim, leaving the applied layout bootable.
            with self.assertRaises(FileNotFoundError):
                esp.restore_refind_entry(efi)
            self.assertTrue((efi / "OC-Tahoe").is_dir())
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             FAKE_REFIND)

    def _zip_bytes(self, member_body):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as archive:
            archive.writestr(esp.REFIND_EFI_MEMBER, member_body)
        return buf.getvalue()

    def test_fetch_refind_verifies_and_caches(self):
        import hashlib
        import io
        from unittest import mock
        zip_data = self._zip_bytes(FAKE_REFIND)
        with tempfile.TemporaryDirectory() as d, patched_refind_pins(), \
                mock.patch.object(
                    esp, "REFIND_ZIP_SHA256",
                    hashlib.sha256(zip_data).hexdigest()):
            cache = Path(d) / "refind"
            seen = []

            def opener(url):
                seen.append(url)
                return io.BytesIO(zip_data)

            self.assertEqual(esp.fetch_refind(cache, opener=opener),
                             FAKE_REFIND)
            self.assertEqual(seen, [esp.REFIND_URL])
            self.assertTrue((cache / esp.REFIND_ZIP_NAME).is_file())

            def offline(url):
                raise OSError("offline")

            # Verified cache is reused without the network.
            self.assertEqual(esp.fetch_refind(cache, opener=offline),
                             FAKE_REFIND)

    def test_fetch_refind_mismatch_refused(self):
        import hashlib
        import io
        from unittest import mock
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            cache = Path(d) / "refind"
            # Zip hash mismatch: refused, nothing cached.
            with self.assertRaises(ValueError):
                esp.fetch_refind(
                    cache, opener=lambda url: io.BytesIO(b"garbage"))
            self.assertFalse((cache / esp.REFIND_ZIP_NAME).exists())
            # Zip pin matches but the EFI inside does not.
            zip_data = self._zip_bytes(b"tampered-efi")
            with mock.patch.object(
                    esp, "REFIND_ZIP_SHA256",
                    hashlib.sha256(zip_data).hexdigest()):
                with self.assertRaises(ValueError):
                    esp.fetch_refind(
                        cache,
                        opener=lambda url: io.BytesIO(zip_data))

    def test_refind_cli_plan_and_dry_run(self):
        self.assertEqual(main(["refind", "plan"]), 0)
        with tempfile.TemporaryDirectory() as d:
            efi = fake_efi_tree(d)
            self.assertEqual(
                main(["refind", "install", "--efi-dir", str(efi)]), 0)
            self.assertEqual((efi / "BOOT" / "BOOTx64.efi").read_bytes(),
                             b"original-bootx64")   # dry-run
            self.assertFalse((efi / "refind").exists())
            self.assertFalse((efi / "OC-Tahoe").exists())
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             b"tahoe-oc")

    def test_pipeline_refind_merge_skip_and_backup_gate(self):
        from types import SimpleNamespace
        from ggpatcher import cli
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            rc = cli.cmd_pipeline_refind(SimpleNamespace(
                work=str(work), esp_device="disk0s2",
                config_mode="merge"))
            self.assertEqual(rc, 0)
            self.assertTrue(
                (work / "refind" / "refind-skipped-merge.json").is_file())
            # Separate mode without an ESP backup refuses (rc=3)
            # before fetching or writing anything.
            rc = cli.cmd_pipeline_refind(SimpleNamespace(
                work=str(work), esp_device="disk0s2",
                config_mode="separate"))
            self.assertEqual(rc, 3)
            self.assertFalse(
                (work / "refind" / "refind-installed.json").exists())

    def test_pipeline_refind_stage_shape(self):
        from ggpatcher import pipeline
        stages = pipeline.stage_plan(
            Options(container="disk1", esp_device="disk0s2"),
            Path("/tmp/gg-test"))
        refind = next(s for s in stages if s.name == "refind")
        self.assertTrue(refind.privileged)
        self.assertEqual(refind.marker, "refind/refind-installed.json")
        flat = refind.commands[0]
        self.assertIn("refind", flat)
        self.assertEqual(flat[flat.index("--config-mode") + 1],
                         "separate")
        merge_stages = pipeline.stage_plan(
            Options(container="disk1", esp_device="disk0s2",
                    config_mode="merge"),
            Path("/tmp/gg-test"))
        merge_refind = next(s for s in merge_stages
                            if s.name == "refind")
        self.assertEqual(merge_refind.marker,
                         "refind/refind-skipped-merge.json")

    def _snapshot(self, efi):
        return {str(p.relative_to(efi)): p.read_bytes()
                for p in sorted(efi.rglob("*")) if p.is_file()}

    def test_install_refind_old_layout_migrates(self):
        # Old layout: BOOTx64.efi already rEFInd, Tahoe still at
        # EFI/OC (firmware entry bypassed rEFInd entirely).
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d, boot=FAKE_REFIND)
            (efi / "BOOT" / "BOOTx64-OpenCore.efi").write_bytes(
                b"original-bootx64")
            (efi / "refind").mkdir()
            (efi / "refind" / "refind.conf").write_text(
                "loader /EFI/OC/OpenCore.efi\n")
            report = esp.install_refind(efi, FAKE_REFIND)
            self.assertFalse(report.already_installed)
            self.assertTrue(report.renamed_tahoe)
            self.assertFalse(report.retreated)
            self.assertEqual(
                (efi / "OC-Tahoe" / "OpenCore.efi").read_bytes(),
                b"tahoe-oc")
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             FAKE_REFIND)
            self.assertEqual(
                (efi / "refind" / "refind.conf").read_text(),
                esp.refind_conf())
            self.assertEqual(
                (efi / "BOOT" / "BOOTx64-OpenCore.efi").read_bytes(),
                b"original-bootx64")

    def test_install_refind_partial_completes(self):
        # Interrupted install: Tahoe renamed, shim absent or only
        # partly written. A re-run completes it without renaming.
        for shim in ("absent", "empty", "partial-binary"):
            with tempfile.TemporaryDirectory() as d, \
                    patched_refind_pins():
                efi = fake_efi_tree(d)
                (efi / "OC").rename(efi / "OC-Tahoe")
                if shim != "absent":
                    (efi / "OC").mkdir()
                if shim == "partial-binary":
                    (efi / "OC" / "OpenCore.efi").write_bytes(b"half")
                report = esp.install_refind(efi, FAKE_REFIND)
                self.assertFalse(report.already_installed, shim)
                self.assertFalse(report.renamed_tahoe, shim)
                self.assertEqual(
                    (efi / "OC" / "OpenCore.efi").read_bytes(),
                    FAKE_REFIND, shim)
                self.assertEqual(
                    (efi / "OC-Tahoe" / "OpenCore.efi").read_bytes(),
                    b"tahoe-oc", shim)

    def test_install_refind_unexpected_layouts_refused(self):
        # Both OC and OC-Tahoe real: refuse, write nothing.
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            (efi / "OC-Tahoe").mkdir()
            (efi / "OC-Tahoe" / "OpenCore.efi").write_bytes(b"other-oc")
            (efi / "OC-Tahoe" / "config.plist").write_bytes(
                plistlib.dumps(tahoe_config()))
            before = self._snapshot(efi)
            with self.assertRaises(ValueError):
                esp.install_refind(efi, FAKE_REFIND)
            self.assertEqual(self._snapshot(efi), before)
        # Shim with no Tahoe tree behind it.
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            (efi / "OC" / "OpenCore.efi").write_bytes(FAKE_REFIND)
            (efi / "OC" / "config.plist").unlink()
            before = self._snapshot(efi)
            with self.assertRaises(ValueError):
                esp.install_refind(efi, FAKE_REFIND)
            self.assertEqual(self._snapshot(efi), before)
        # OC-Tahoe present but not a real OpenCore, OC real.
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            (efi / "OC-Tahoe").mkdir()
            before = self._snapshot(efi)
            with self.assertRaises(ValueError):
                esp.install_refind(efi, FAKE_REFIND)
            self.assertEqual(self._snapshot(efi), before)
        # Extra file in the shim directory.
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            esp.install_refind(efi, FAKE_REFIND)
            (efi / "OC" / "extra.efi").write_bytes(b"x")
            before = self._snapshot(efi)
            with self.assertRaises(ValueError):
                esp.install_refind(efi, FAKE_REFIND)
            self.assertEqual(self._snapshot(efi), before)

    def test_restore_refind_partial_and_refusals(self):
        # Interrupted restore: shim already removed, OC-Tahoe not
        # yet renamed back, BOOT still rEFInd.
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            esp.install_refind(efi, FAKE_REFIND)
            for child in (efi / "OC").iterdir():
                child.unlink()
            (efi / "OC").rmdir()
            esp.restore_refind_entry(efi)
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             b"tahoe-oc")
            self.assertEqual((efi / "BOOT" / "BOOTx64.efi").read_bytes(),
                             b"original-bootx64")
        # Both real: restore refuses, writes nothing.
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            (efi / "OC-Tahoe").mkdir()
            (efi / "OC-Tahoe" / "OpenCore.efi").write_bytes(b"other-oc")
            (efi / "OC-Tahoe" / "config.plist").write_bytes(
                plistlib.dumps(tahoe_config()))
            (efi / "BOOT" / "BOOTx64-OpenCore.efi").write_bytes(
                b"original-bootx64")
            before = self._snapshot(efi)
            with self.assertRaises(ValueError):
                esp.restore_refind_entry(efi)
            self.assertEqual(self._snapshot(efi), before)
        # BOOT replaced by something else after install: refuse,
        # shim and OC-Tahoe untouched.
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            esp.install_refind(efi, FAKE_REFIND)
            (efi / "BOOT" / "BOOTx64.efi").write_bytes(b"someone-else")
            before = self._snapshot(efi)
            with self.assertRaises(ValueError):
                esp.restore_refind_entry(efi)
            self.assertEqual(self._snapshot(efi), before)

    def test_install_separate_config_with_refind_shim(self):
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d, gg_loader=False)
            report = esp.install_separate_config(
                efi, "intel-kbl", 0x5917, backup=False,
                refind_efi=FAKE_REFIND)
            self.assertTrue(report.copied_oc_tree)
            self.assertTrue(report.refind.renamed_tahoe)
            self.assertTrue(
                (efi / "OC-GoldenGate" / "OpenCore.efi").is_file())
            self.assertEqual(
                (efi / "OC-Tahoe" / "OpenCore.efi").read_bytes(),
                b"tahoe-oc")
            self.assertEqual((efi / "OC" / "OpenCore.efi").read_bytes(),
                             FAKE_REFIND)
            # Re-run after the shim: Tahoe found at OC-Tahoe, GG
            # config regenerated, entry already applied.
            again = esp.install_separate_config(
                efi, "intel-kbl", 0x5917, backup=False,
                refind_efi=FAKE_REFIND)
            self.assertFalse(again.copied_oc_tree)
            self.assertTrue(again.refind.already_installed)
            self.assertFalse(again.refind.renamed_tahoe)

    def test_tahoe_consumers_after_shim(self):
        # ESP assessment, backup and the assembly gate all resolve
        # Tahoe at OC-Tahoe once the shim layout is applied.
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            esp.install_refind(efi, FAKE_REFIND)
            self.assertEqual(esp.tahoe_oc_dir(efi), efi / "OC-Tahoe")
            assessment = esp.assess_esp(efi, 64 * 1024 * 1024)
            self.assertTrue(assessment.separate_fits)
            backup = esp.backup_esp(efi, stamp="test")
            self.assertTrue(
                (backup / "OC-Tahoe" / "config.plist").is_file())
            gg_config = {"Kernel": {
                "Emulate": {"DummyPowerManagement": True}}}
            (efi / "OC-GoldenGate" / "config.plist").write_bytes(
                plistlib.dumps(gg_config))
            self.assertEqual(esp.golden_gate_oc_problems(efi), [])

    def test_tahoe_oc_dir_layouts(self):
        # The single resolver: initial layout (EFI/OC only) and
        # rEFInd layout (OC-Tahoe + shim without config) resolve;
        # both holding a config.plist is ambiguous and refused,
        # never silently preferred (matching hao tahoeOCPath).
        with tempfile.TemporaryDirectory() as d:
            efi = fake_efi_tree(d)
            self.assertEqual(esp.tahoe_oc_dir(efi), efi / "OC")
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            efi = fake_efi_tree(d)
            esp.install_refind(efi, FAKE_REFIND)
            self.assertEqual(esp.tahoe_oc_dir(efi), efi / "OC-Tahoe")
            (efi / "OC" / "config.plist").write_bytes(b"other")
            with self.assertRaises(ValueError):
                esp.tahoe_oc_dir(efi)

    def test_pipeline_refind_record_fields(self):
        import contextlib
        import json as json_mod
        from types import SimpleNamespace
        from unittest import mock
        from ggpatcher import cli
        with tempfile.TemporaryDirectory() as d, patched_refind_pins():
            work = Path(d) / "work"
            (work / "backup").mkdir(parents=True)
            (work / "backup" / "esp-backup.tar").write_bytes(b"x")
            mount = Path(d) / "esp"
            efi = fake_efi_tree(mount)
            # fake_efi_tree roots at <mount>/EFI already.
            @contextlib.contextmanager
            def borrow(device):
                yield str(mount)
            with mock.patch.object(esp, "fetch_refind",
                                   return_value=FAKE_REFIND), \
                    mock.patch.object(esp, "borrow_esp_mount", borrow):
                rc = cli.cmd_pipeline_refind(SimpleNamespace(
                    work=str(work), esp_device="disk0s2",
                    config_mode="separate"))
            self.assertEqual(rc, 0)
            record = json_mod.loads(
                (work / "refind" / "refind-installed.json").read_text())
            self.assertEqual(record["tahoe_path"], "EFI/OC-Tahoe")
            self.assertEqual(record["shim_path"],
                             "EFI/OC/OpenCore.efi")
            self.assertEqual(record["shim_conf_path"],
                             "EFI/OC/refind.conf")
            self.assertEqual(record["boot_conf_path"],
                             "EFI/BOOT/refind.conf")
            self.assertTrue(record["renamed_tahoe"])
            self.assertTrue((efi / "OC-Tahoe").is_dir())
