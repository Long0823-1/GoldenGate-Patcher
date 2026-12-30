import plistlib
import tempfile
import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from ggpatcher import boot_profile as bp  # noqa: E402


def config():
    return {
        "NVRAM": {"Add": {bp.BOOT_ARGS_GUID: {
            "boot-args": "-btleadv darkwake=0 -v"}}},
        "Kernel": {
            "Add": [
                {"Enabled": True, "BundlePath": "Lilu.kext"},
                {"Enabled": True, "BundlePath": "WhateverGreen.kext"},
                {"Enabled": True, "BundlePath": "ForbiddenItlwm.kext"},
                {"Enabled": False,
                 "BundlePath": "IntelBluetoothFirmware.kext"},
                {"Enabled": False, "BundlePath": "BlueToolFixup.kext"},
                {"Enabled": False, "BundlePath": "BTLEAdvFixup.kext"},
                {"Enabled": True, "BundlePath": "AppleALC.kext"},
                {"Enabled": True, "BundlePath": "HaoExec.kext"},
            ],
            "Quirks": {"SetApfsTrimTimeout": 0},
        },
    }


def enabled(cfg):
    return {e["BundlePath"]: e["Enabled"]
            for e in cfg["Kernel"]["Add"]}


class BootProfileTest(unittest.TestCase):
    def test_minimal_profile(self):
        new, report = bp.apply_boot_profile(config())
        args = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-igfxvesa" in args and "-v" in args
        # services on by default: Bluetooth stack enabled,
        # -btleadv kept (Tahoe-inherited), Wi-Fi still off.
        assert "-btleadv" in args
        en = enabled(new)
        assert en["Lilu.kext"] and en["WhateverGreen.kext"]
        assert en["HaoExec.kext"]
        assert not en["ForbiddenItlwm.kext"]
        assert en["IntelBluetoothFirmware.kext"]
        assert en["BlueToolFixup.kext"]
        assert en["BTLEAdvFixup.kext"]
        assert not en["AppleALC.kext"]
        assert new["Kernel"]["Quirks"]["SetApfsTrimTimeout"] == -1
        assert report.changes


    def test_oclp_on_keeps_wifi_bt(self):
        new, _ = bp.apply_boot_profile(config(), oclp_wifi_bt=True)
        en = enabled(new)
        assert en["ForbiddenItlwm.kext"]
        assert en["IntelBluetoothFirmware.kext"]
        args = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-btleadv" in args and "-igfxvesa" in args


    def test_infer_from_tahoe(self):
        # IdeaPad Tahoe: ForbiddenItlwm/IntelBluetoothFirmware only.
        assert bp.infer_oclp_wifi_bt(config()) is False
        tahoe = config()
        tahoe["Kernel"]["Add"].append(
            {"Enabled": True, "BundlePath": "AirportBrcmFixup.kext"})
        assert bp.infer_oclp_wifi_bt(tahoe) is True
        tahoe["Kernel"]["Add"][-1]["Enabled"] = False
        assert bp.infer_oclp_wifi_bt(tahoe) is False

    def test_services_off_selectable(self):
        new, _ = bp.apply_boot_profile(config(), services=False)
        en = enabled(new)
        assert not en["IntelBluetoothFirmware.kext"]
        args = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-btleadv" not in args

    def test_disabled_plist(self):
        tmp_path = Path(tempfile.mkdtemp())
        # pre-existing disabled entries (previous profile) are
        # removed by default: services usable.
        path = tmp_path / bp.DISABLED_PLIST_REL
        path.parent.mkdir(parents=True)
        seed = {label: True for label in bp.SERVICE_LABELS}
        seed["com.apple.ftpd"] = True
        path.write_bytes(plistlib.dumps(seed))
        _p, changes = bp.write_disabled_plist(tmp_path)
        data = plistlib.loads(path.read_bytes())
        for label in bp.SERVICE_LABELS:
            assert label not in data
        assert data["com.apple.ftpd"] is True  # others untouched
        assert changes
        # idempotent
        _p, changes2 = bp.write_disabled_plist(tmp_path)
        assert changes2 == []
        # explicit services=False disables all three
        bp.write_disabled_plist(tmp_path, services=False)
        data2 = plistlib.loads(path.read_bytes())
        for label in bp.SERVICE_LABELS:
            assert data2[label] is True
        # back to default re-enables
        bp.write_disabled_plist(tmp_path)
        data3 = plistlib.loads(path.read_bytes())
        for label in bp.SERVICE_LABELS:
            assert label not in data3

    def test_bluetooth_kext_files_plan(self):
        tmp_path = Path(tempfile.mkdtemp())
        efi = tmp_path / "EFI"
        tahoe = efi / "OC-Tahoe"
        src = tahoe / "Kexts" / "IntelBluetoothFirmware.kext"
        src.mkdir(parents=True)
        (src / "Info.plist").write_bytes(b"x" * 100)
        (efi / "OC-GoldenGate" / "Kexts").mkdir(parents=True)
        cfg, _ = bp.apply_boot_profile(config())
        plan = bp.bluetooth_kext_files_plan(efi, cfg, tahoe)
        assert [b for b, *_ in plan] == ["IntelBluetoothFirmware.kext"]
        assert bp.copy_bluetooth_kext_files(plan) == [
            "IntelBluetoothFirmware.kext"]
        assert bp.bluetooth_kext_files_plan(efi, cfg, tahoe) == []

if __name__ == '__main__':
    unittest.main()
