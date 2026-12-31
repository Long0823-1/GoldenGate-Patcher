"""Uninstall flow: delete GG, grow Tahoe, clean ESP. Gated."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ggpatcher import esp, uninstall
from ggpatcher.options import Options


def container(ref, store, names, size):
    return {"ContainerReference": ref,
            "CapacityCeiling": size,
            "PhysicalStores": [{"DeviceIdentifier": store,
                                "Size": size}],
            "Volumes": [{"Name": n, "Roles": []} for n in names]}


TAHOE = container("disk2", "disk0s4",
                  ["macOS", "macOS - Data", "Preboot", "Recovery",
                   "VM"], 156_000_000_000)
GG = container("disk1", "disk0s5", ["Golden Gate"], 76_000_000_000)


def reader(args):
    if args[:2] == ["apfs", "list"]:
        return {"Containers": [GG, TAHOE]}
    return {"APFSContainerReference": "disk2"}


class Uninstall(unittest.TestCase):
    def run_it(self, execute, confirm="disk1", root=True):
        commands = []
        opts = Options(esp_device="disk0s2", container="disk1")
        with tempfile.TemporaryDirectory() as tmp:
            rc = uninstall.run_uninstall(
                opts, Path(tmp), execute=execute,
                confirm_container=confirm,
                runner=lambda cmd: commands.append(cmd) or 0,
                plist_reader=reader,
                esp_backuper=lambda *a: "",
                esp_cleaner=lambda opts: "",
                is_root=root)
        return rc, commands

    def test_dry_run_deletes_nothing(self):
        rc, commands = self.run_it(execute=False)
        self.assertEqual(rc, 0)
        self.assertEqual(commands, [])

    def test_execute_deletes_gg_then_grows_tahoe(self):
        rc, commands = self.run_it(execute=True)
        self.assertEqual(rc, 0)
        self.assertEqual(commands, [
            ["diskutil", "apfs", "deleteContainer", "disk1"],
            ["diskutil", "apfs", "resizeContainer", "disk0s4", "0"],
        ])

    def test_wrong_confirmation_refused(self):
        rc, commands = self.run_it(execute=True, confirm="disk2")
        self.assertEqual(rc, 2)
        self.assertEqual(commands, [])

    def test_non_root_refused(self):
        rc, commands = self.run_it(execute=True, root=False)
        self.assertEqual(rc, 3)
        self.assertEqual(commands, [])


class EspCleanup(unittest.TestCase):
    def make_efi(self, root: Path, shim: bool) -> Path:
        efi = root / "EFI"
        tahoe = efi / ("OC-Tahoe" if shim else "OC")
        tahoe.mkdir(parents=True)
        (tahoe / "OpenCore.efi").write_bytes(b"OC" * 100)
        (tahoe / "config.plist").write_bytes(b"<plist/>")
        gg = efi / "OC-GoldenGate"
        gg.mkdir()
        (gg / "OpenCore.efi").write_bytes(b"OC" * 100)
        (gg / "config.plist").write_bytes(b"<plist/>")
        boot = efi / "BOOT"
        boot.mkdir()
        if shim:
            oc = efi / "OC"
            oc.mkdir()
            (oc / "OpenCore.efi").write_bytes(
                b"\0" * esp.REFIND_EFI_SIZE)
            # Not the pinned binary: classification must refuse
            # rather than treat it as the shim. The applied-layout
            # path is covered by the refind restore tests with
            # the real pin; here only the fresh layout runs.
            (oc / "refind.conf").write_text("timeout 5\n")
            (boot / "BOOTx64.efi").write_bytes(b"BOOT")
            (boot / esp.BOOT_RETREAT_NAME).write_bytes(b"BOOT")
            (boot / "refind.conf").write_text("timeout 5\n")
            refind = efi / "refind"
            refind.mkdir()
            (refind / "refind_x64.efi").write_bytes(b"R")
        else:
            (boot / "BOOTx64.efi").write_bytes(b"BOOT")
        return efi

    def test_fresh_layout_removes_gg_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            efi = self.make_efi(Path(tmp), shim=False)
            removed = esp.remove_golden_gate_entry(efi)
            self.assertFalse((efi / "OC-GoldenGate").exists())
            self.assertTrue((efi / "OC" / "config.plist").is_file())
            self.assertTrue((efi / "BOOT" / "BOOTx64.efi").is_file())
            self.assertTrue(any("OC-GoldenGate" in r
                                for r in removed))

    def test_shim_layout_restores_tahoe_and_cleans(self):
        # Partial/applied shim layout: OC-Tahoe renamed back to
        # EFI/OC, BOOTx64 restored, GG/refind/retreat removed.
        with tempfile.TemporaryDirectory() as tmp:
            efi = self.make_efi(Path(tmp), shim=True)
            removed = esp.remove_golden_gate_entry(efi)
            self.assertFalse((efi / "OC-Tahoe").exists())
            self.assertTrue((efi / "OC" / "config.plist").is_file())
            self.assertFalse((efi / "OC" / "refind.conf").exists())
            self.assertFalse((efi / "OC-GoldenGate").exists())
            self.assertFalse((efi / "refind").exists())
            self.assertEqual(
                (efi / "BOOT" / "BOOTx64.efi").read_bytes(), b"BOOT")
            self.assertFalse(
                (efi / "BOOT" / esp.BOOT_RETREAT_NAME).exists())
            self.assertFalse((efi / "BOOT" / "refind.conf").exists())
            self.assertTrue(any("OC-Tahoe" in r for r in removed))


if __name__ == "__main__":
    unittest.main()
