"""Auto-detection: container/ESP/kit selected, never guessed."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ggpatcher import autodetect
from ggpatcher.options import Options


def container(ref, store, volumes, size):
    return {"ContainerReference": ref, "CapacityCeiling": size,
            "CapacityFree": size // 2,
            "PhysicalStores": [{"DeviceIdentifier": store,
                                "Size": size}],
            "Volumes": volumes}


def vol(name, role=None, device="", mount=""):
    return {"Name": name, "Roles": [role] if role else [],
            "DeviceIdentifier": device, "MountPoint": mount}


TAHOE = container("disk2", "disk0s4", [
    vol("macOS", "System", "disk2s1"), vol("macOS - Data", "Data",
    "disk2s2"), vol("Preboot", "Preboot"), vol("Recovery",
    "Recovery"), vol("VM", "VM")], 156_000_000_000)
GG = container("disk1", "disk0s5", [
    vol("macOS", "System", "disk1s2", "/Volumes/macOS 1"),
    vol("Golden Gate - Data", "Data", "disk1s1",
        "/Volumes/Golden Gate - Data"),
    vol("Preboot", "Preboot"), vol("Recovery", "Recovery"),
    vol("VM", "VM")], 86_000_000_000)
DISKS = {"AllDisksAndPartitions": [
    {"DeviceIdentifier": "disk0", "Partitions": [
        {"DeviceIdentifier": "disk0s1", "Content": "Microsoft "
         "Basic Data", "VolumeName": ""},
        {"DeviceIdentifier": "disk0s2", "Content": "EFI",
         "VolumeName": "EFI", "MountPoint": "/Volumes/EFI"},
        {"DeviceIdentifier": "disk0s4", "Content": "Apple_APFS",
         "VolumeName": ""},
        {"DeviceIdentifier": "disk0s5", "Content": "Apple_APFS",
         "VolumeName": ""}]}]}


def detect(containers=(TAHOE, GG), disks=DISKS, running="disk2",
           kits=("/Users/x/gg-build/work/kit-out",)):
    return autodetect.detect({"Containers": list(containers)},
                             disks, running,
                             kit_candidates=list(kits),
                             work="/Users/x/gg-build")


class Detect(unittest.TestCase):
    def test_real_machine_shape(self):
        # IdeaPad 2026-12-30: GG disk1, ESP disk0s2, Tahoe disk2.
        d = detect()
        self.assertTrue(d.ok, d.problems)
        self.assertEqual(d.values["container"], "disk1")
        self.assertEqual(d.values["esp_device"], "disk0s2")
        self.assertEqual(d.values["efi_dir"], "/Volumes/EFI/EFI")
        self.assertEqual(d.values["kit"],
                         "/Users/x/gg-build/work/kit-out")
        self.assertEqual(d.values["whole_disk"], "disk0")
        self.assertEqual(d.values["tahoe_container"], "disk0s4")
        self.assertEqual(d.values["running_container"], "disk2")
        self.assertEqual(d.values["gg_device"], "disk1s2")
        self.assertEqual(d.values["gg_data_dir"],
                         "/Volumes/Golden Gate - Data")

    def test_running_container_never_selected(self):
        d = detect(containers=(TAHOE,))
        self.assertNotIn("container", d.values)
        self.assertFalse(d.ok)

    def test_unknown_running_selects_nothing(self):
        d = detect(running="")
        self.assertNotIn("container", d.values)
        self.assertNotIn("esp_device", d.values)
        self.assertFalse(d.ok)

    def test_ambiguous_gg_refused(self):
        other = container("disk3", "disk0s6", [
            vol("Golden Gate - Data", "Data")], 86_000_000_000)
        d = detect(containers=(TAHOE, GG, other))
        self.assertNotIn("container", d.values)
        self.assertTrue(any("複数" in p for p in d.problems))

    def test_ambiguous_esp_refused(self):
        disks = {"AllDisksAndPartitions": [
            {"DeviceIdentifier": "disk0", "Partitions": [
                {"DeviceIdentifier": "disk0s1", "Content": "EFI"},
                {"DeviceIdentifier": "disk0s2", "Content": "EFI"}]}]}
        d = detect(disks=disks)
        self.assertNotIn("esp_device", d.values)
        self.assertEqual(d.values["container"], "disk1")

    def test_no_esp_refused(self):
        d = detect(disks={"AllDisksAndPartitions": []})
        self.assertNotIn("esp_device", d.values)
        self.assertFalse(d.ok)

    def test_placeholder_container(self):
        gg = container("disk1", "disk0s5", [vol("Golden Gate")],
                       86_000_000_000)
        d = detect(containers=(TAHOE, gg))
        self.assertEqual(d.values["container"], "disk1")

    def test_multiple_kits_refused(self):
        d = detect(kits=("/a/kit-out", "/b/kit-out"))
        self.assertNotIn("kit", d.values)
        self.assertFalse(d.ok)

    def test_no_kit_assigns_build_path(self):
        # Nobody types paths: the kit build output is assigned
        # and the pipeline builds it there automatically.
        d = detect(kits=())
        self.assertTrue(d.ok, d.problems)
        self.assertEqual(d.values["kit"],
                         "/Users/x/gg-build/work/kit-out")

    def test_usb_candidates_listed_not_picked(self):
        disks = {"AllDisksAndPartitions": DISKS[
            "AllDisksAndPartitions"] + [
            {"DeviceIdentifier": "disk4", "Internal": False,
             "BusProtocol": "USB", "Partitions": []}]}
        d = detect(disks=disks)
        self.assertEqual(d.values["usb_candidates"], ["disk4"])


class DiskChoice(unittest.TestCase):
    def test_candidates_listed_and_choice_honoured(self):
        other = container("disk3", "disk1s2", [
            vol("Golden Gate - Data", "Data")], 120_000_000_000)
        disks = {"AllDisksAndPartitions":
                 DISKS["AllDisksAndPartitions"] + [
                     {"DeviceIdentifier": "disk1", "Partitions": [
                         {"DeviceIdentifier": "disk1s1",
                          "Content": "EFI", "VolumeName": "EFI",
                          "MountPoint": "/Volumes/EFI2"}]}]}
        d = autodetect.detect(
            {"Containers": [TAHOE, GG, other]}, disks, "disk2",
            kit_candidates=[], work="/Users/x/gg-build",
            selected_container="disk3")
        self.assertEqual(
            [c["container"] for c in d.values["gg_candidates"]],
            ["disk1", "disk3"])
        self.assertEqual(d.values["container"], "disk3")
        # ESP follows the chosen disk.
        self.assertEqual(d.values["esp_device"], "disk1s1")

    def test_unknown_choice_refused(self):
        d = autodetect.detect(
            {"Containers": [TAHOE, GG]}, DISKS, "disk2",
            kit_candidates=[], work="/Users/x/gg-build",
            selected_container="disk9")
        self.assertNotIn("container", d.values)
        self.assertFalse(d.ok)


class FillOptions(unittest.TestCase):
    def test_fills_empty_only(self):
        opts = Options(container="disk9")
        filled = autodetect.fill_options(opts, detect())
        self.assertEqual(opts.container, "disk9")  # explicit wins
        self.assertEqual(opts.esp_device, "disk0s2")
        self.assertIn("esp_device", filled)
        self.assertNotIn("container", filled)
        self.assertEqual(opts.usb_device, "")  # never auto

    def test_render_and_json_shape(self):
        d = detect()
        self.assertIn("対象コンテナ", d.render())
        self.assertEqual(d.to_dict()["values"]["container"],
                         "disk1")


if __name__ == "__main__":
    unittest.main()
