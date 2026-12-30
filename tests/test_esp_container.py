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

    def test_chainload_entry_idempotent(self):
        # Entries take device paths; a relative file path returns
        # straight to the picker (IdeaPad 320, 2026-12-30).
        dev = esp.chainload_device_path(
            2, "A602F884-CE3C-4431-BB59-2C712E8074CA",
            555745280, 103809024)
        self.assertEqual(
            dev,
            r"PciRoot(0x0)/Pci(0x17,0x0)/Sata(0x0,0xFFFF,0x0)"
            r"/HD(2,GPT,A602F884-CE3C-4431-BB59-2C712E8074CA,"
            r"0x109000,0x31800)/\EFI\OC-GoldenGate\OpenCore.efi")
        merged, added = esp.add_chainload_entry(tahoe_config(), dev)
        self.assertTrue(added)
        entry = merged["Misc"]["Entries"][0]
        self.assertEqual(entry["Path"], dev)
        # No BlessOverride: it shows as a confusing extra "EFI"
        # picker entry (IdeaPad 320, 2026-12-30).
        self.assertNotIn(esp.BLESS_OVERRIDE_PATH,
                         merged["Misc"]["BlessOverride"])
        self.assertEqual(
            merged["Misc"]["Boot"]["InstanceIdentifier"], "Tahoe")
        again, added_again = esp.add_chainload_entry(merged, dev)
        self.assertFalse(added_again)
        self.assertEqual(len(again["Misc"]["Entries"]), 1)

    def test_chainload_legacy_relative_entry_rewritten(self):
        config = tahoe_config()
        config.setdefault("Misc", {})["Entries"] = [{
            "Name": "Golden Gate", "Path": esp.CHAINLOAD_PATH,
            "Enabled": True}]
        dev = esp.chainload_device_path(2, "GUID", 512, 512)
        merged, changed = esp.add_chainload_entry(config, dev)
        self.assertTrue(changed)
        self.assertEqual(merged["Misc"]["Entries"][0]["Path"], dev)

    def test_gg_config_has_no_chainload_to_itself(self):
        with_entry, _ = esp.add_chainload_entry(
            tahoe_config(), esp.chainload_device_path(2, "G", 512, 512))
        gg, _ = esp.make_golden_gate_config(with_entry, "intel-kbl")
        self.assertEqual(gg["Misc"]["Entries"], [])
        # Distinct instance identity from Tahoe's OpenCore.
        self.assertEqual(
            gg["Misc"]["Boot"]["InstanceIdentifier"], "GoldenGate")

    def test_install_separate_config_tree(self):
        with tempfile.TemporaryDirectory() as d:
            efi = Path(d) / "EFI"
            (efi / "OC" / "Drivers").mkdir(parents=True)
            (efi / "OC" / "OpenCore.efi").write_bytes(b"oc")
            (efi / "OC" / "config.plist").write_bytes(
                plistlib.dumps(tahoe_config()))
            report = esp.install_separate_config(
                efi, "intel-kbl", 0x5917,
                esp_device_path=esp.chainload_device_path(
                    2, "GUID", 512, 512))
            self.assertTrue(report.copied_oc_tree)
            self.assertTrue(report.chainload_added)
            self.assertTrue(Path(report.backup).is_dir())
            gg = plistlib.loads(
                (efi / "OC-GoldenGate" / "config.plist").read_bytes())
            self.assertTrue(any(e["BundlePath"] == "HaoExec.kext"
                                for e in gg["Kernel"]["Add"]))
            tahoe = plistlib.loads((efi / "OC" / "config.plist").read_bytes())
            # Tahoe config: only the chainload entry was added.
            self.assertEqual(len(tahoe["Misc"]["Entries"]), 1)
            self.assertFalse(any(e["BundlePath"] == "HaoExec.kext"
                                 for e in tahoe["Kernel"]["Add"]))
            # Re-run: no duplicate entry, tree not recopied.
            report2 = esp.install_separate_config(
                efi, "intel-kbl", 0x5917,
                esp_device_path=esp.chainload_device_path(
                    2, "GUID", 512, 512))
            self.assertFalse(report2.copied_oc_tree)
            self.assertFalse(report2.chainload_added)

    def test_config_mode_option(self):
        self.assertEqual(Options().config_mode, "separate")
        self.assertEqual(Options(config_mode="merge").validate(), [])
        self.assertTrue(Options(config_mode="bogus").validate())
