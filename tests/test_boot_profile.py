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
                {"Enabled": True,
                 "BundlePath": "IntelBluetoothFirmware.kext"},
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
        assert "-btleadv" not in args
        en = enabled(new)
        assert en["Lilu.kext"] and en["WhateverGreen.kext"]
        assert en["HaoExec.kext"]
        assert not en["ForbiddenItlwm.kext"]
        assert not en["IntelBluetoothFirmware.kext"]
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

    def test_disabled_plist(self):
        tmp_path = Path(tempfile.mkdtemp())
        path, changes = bp.write_disabled_plist(tmp_path)
        data = plistlib.loads(path.read_bytes())
        for label in bp.DISABLED_LABELS:
            assert data[label] is True
        assert changes
        # idempotent
        _p, changes2 = bp.write_disabled_plist(tmp_path)
        assert changes2 == []
        # OCLP on keeps bluetooth services
        root2 = tmp_path / "b"
        path2, _ = bp.write_disabled_plist(root2, oclp_wifi_bt=True)
        data2 = plistlib.loads(path2.read_bytes())
        assert "com.apple.bluetoothd" not in data2
        assert data2["com.apple.metadata.mds"] is True
        # minimal off re-enables
        bp.write_disabled_plist(tmp_path, minimal=False)
        data3 = plistlib.loads(path.read_bytes())
        for label in bp.DISABLED_LABELS:
            assert label not in data3

if __name__ == '__main__':
    unittest.main()
