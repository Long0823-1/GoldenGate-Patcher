import os
import plistlib
import tempfile
import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from ggpatcher import boot_profile as bp  # noqa: E402


def tahoe():
    return {
        "PlatformInfo": {"Automatic": True, "Generic": {
            "SystemProductName": "MacBookPro15,2",
            "SystemSerialNumber": "SECRET-SERIAL"}},
        "DeviceProperties": {"Add": {"PciRoot(0x0)": {}}},
        "Booter": {"Quirks": {"ProvideCustomSlide": True}},
        "UEFI": {"Quirks": {"ReleaseUsbOwnership": True}},
        "NVRAM": {"Add": {bp.BOOT_ARGS_GUID: {
            "boot-args": "-btleadv darkwake=0 unfairgva=4 "
                         "amfi_get_out_of_my_way=1"}}},
        "Kernel": {
            "Add": [
                {"Enabled": True, "BundlePath": "Lilu.kext"},
                {"Enabled": True, "BundlePath": "WhateverGreen.kext"},
                {"Enabled": True, "BundlePath": "ForbiddenItlwm.kext"},
                {"Enabled": True, "BundlePath": "RealtekRTL8111.kext"},
                {"Enabled": True,
                 "BundlePath": "IntelBluetoothFirmware.kext"},
                {"Enabled": True, "BundlePath": "BlueToolFixup.kext"},
                {"Enabled": True, "BundlePath": "BTLEAdvFixup.kext"},
                {"Enabled": True, "BundlePath": "AppleALC.kext"},
            ],
            "Quirks": {"SetApfsTrimTimeout": -1,
                       "AppleXcpmCfgLock": True},
            "Emulate": {"DummyPowerManagement": False},
        },
    }


def config():
    # GG config after the hao generic post overwrote it.
    cfg = tahoe()
    cfg["PlatformInfo"] = {"Automatic": True, "Generic": {
        "SystemProductName": "iMac20,1",
        "SystemSerialNumber": "GENERIC"}}
    cfg["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"] = (
        "darkwake=0 amfi_force_policy=8 -v -igfxvesa -btleadv")
    cfg["Kernel"]["Quirks"] = {"SetApfsTrimTimeout": -1,
                               "AppleCpuPmCfgLock": True,
                               "ProvideCurrentCpuInfo": True,
                               "DummyPowerManagement": True}
    cfg["Kernel"]["Add"] += [
        {"Enabled": True, "BundlePath": "HaoExec.kext"},
        {"Enabled": True, "BundlePath": "CryptexFixup.kext"},
        {"Enabled": True, "BundlePath": "IntelCommpage.kext"},
    ]
    for entry in cfg["Kernel"]["Add"]:
        if entry["BundlePath"] in ("ForbiddenItlwm.kext",
                                   "RealtekRTL8111.kext",
                                   "AppleALC.kext"):
            entry["Enabled"] = False
    return cfg


def enabled(cfg):
    return {e["BundlePath"]: e["Enabled"]
            for e in cfg["Kernel"]["Add"]}


class BootProfileTest(unittest.TestCase):
    def test_profile_restores_tahoe_base(self):
        new, report = bp.apply_boot_profile(config(), tahoe())
        # identity/quirks identical to Tahoe (values not reported)
        assert new["PlatformInfo"] == tahoe()["PlatformInfo"]
        assert all("SECRET" not in c for c in report.changes)
        assert new["Kernel"]["Quirks"] == {
            "SetApfsTrimTimeout": -1, "AppleXcpmCfgLock": True}
        assert new["Booter"]["Quirks"] == {"ProvideCustomSlide": True}
        assert new["Kernel"]["Emulate"]["DummyPowerManagement"]
        args = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-igfxvesa" not in args
        assert "amfi_force_policy" not in args
        for want in ("-btleadv", "darkwake=0", "unfairgva=4",
                     "amfi_get_out_of_my_way=1", "-lilubetaall",
                     "auxKCAtBoot=false", "-crypt_force_avx", "-v"):
            assert want in args.split(), want
        en = enabled(new)
        assert en["ForbiddenItlwm.kext"]      # network on
        assert en["RealtekRTL8111.kext"]
        assert en["IntelBluetoothFirmware.kext"]
        assert en["AppleALC.kext"]            # Tahoe-proven, back on
        assert en["HaoExec.kext"] and en["WhateverGreen.kext"]
        patches = new["Kernel"]["Patch"]
        assert [p["Comment"] for p in patches] == [bp.NX_PATCH_COMMENT]
        assert patches[0]["Find"] == bp.NX_FIND
        # idempotent
        again, report2 = bp.apply_boot_profile(new, tahoe())
        assert again == new and report2.changes == []

    def test_oclp_selectable_default_off(self):
        cfg = config()
        cfg["Kernel"]["Add"].append(
            {"Enabled": True, "BundlePath": "AirportBrcmFixup.kext"})
        new, _ = bp.apply_boot_profile(cfg, tahoe())
        assert not enabled(new)["AirportBrcmFixup.kext"]
        new2, _ = bp.apply_boot_profile(cfg, tahoe(),
                                        oclp_wifi_bt=True)
        assert enabled(new2)["AirportBrcmFixup.kext"]

    def test_infer_from_tahoe(self):
        assert bp.infer_oclp_wifi_bt(tahoe()) is False
        t = tahoe()
        t["Kernel"]["Add"].append(
            {"Enabled": True, "BundlePath": "AirportBrcmFixup.kext"})
        assert bp.infer_oclp_wifi_bt(t) is True
        t["Kernel"]["Add"][-1]["Enabled"] = False
        assert bp.infer_oclp_wifi_bt(t) is False

    def test_services_off_selectable(self):
        new, _ = bp.apply_boot_profile(config(), tahoe(),
                                       services=False)
        en = enabled(new)
        assert not en["IntelBluetoothFirmware.kext"]
        args = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-btleadv" not in args
        # network stays on either way
        assert en["ForbiddenItlwm.kext"]

    def test_minimal_off_removes_v_and_nx_patch(self):
        new, _ = bp.apply_boot_profile(config(), tahoe())
        off, _ = bp.apply_boot_profile(new, tahoe(), minimal=False,
                                       verbose=False)
        args = off["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-v" not in args.split()
        assert off["Kernel"]["Patch"] == []

    def test_disabled_plist(self):
        tmp_path = Path(tempfile.mkdtemp())
        path = tmp_path / bp.DISABLED_PLIST_REL
        path.parent.mkdir(parents=True)
        seed = {label: True for label in bp.SERVICE_LABELS}
        seed["com.apple.ftpd"] = True
        path.write_bytes(plistlib.dumps(seed))
        _p, changes = bp.write_disabled_plist(tmp_path)
        data = plistlib.loads(path.read_bytes())
        for label in bp.SERVICE_LABELS:
            assert label not in data
        assert data["com.apple.ftpd"] is True
        assert changes
        _p, changes2 = bp.write_disabled_plist(tmp_path)
        assert changes2 == []
        bp.write_disabled_plist(tmp_path, services=False)
        data2 = plistlib.loads(path.read_bytes())
        for label in bp.SERVICE_LABELS:
            assert data2[label] is True
        bp.write_disabled_plist(tmp_path)
        data3 = plistlib.loads(path.read_bytes())
        for label in bp.SERVICE_LABELS:
            assert label not in data3

    def test_kext_files_plan(self):
        tmp_path = Path(tempfile.mkdtemp())
        efi = tmp_path / "EFI"
        tahoe_dir = efi / "OC-Tahoe"
        for bundle in ("IntelBluetoothFirmware.kext",
                       "ForbiddenItlwm.kext"):
            src = tahoe_dir / "Kexts" / bundle
            src.mkdir(parents=True)
            (src / "Info.plist").write_bytes(b"x" * 100)
        (efi / "OC-GoldenGate" / "Kexts").mkdir(parents=True)
        cfg, _ = bp.apply_boot_profile(config(), tahoe())
        plan = bp.kext_files_plan(efi, cfg, tahoe_dir)
        assert [b for b, *_ in plan] == [
            "ForbiddenItlwm.kext", "IntelBluetoothFirmware.kext"]
        assert bp.copy_kext_files(plan) == [
            "ForbiddenItlwm.kext", "IntelBluetoothFirmware.kext"]
        assert bp.kext_files_plan(efi, cfg, tahoe_dir) == []

    def test_quiet_intelcommpage(self):
        tmp_path = Path(tempfile.mkdtemp())
        exe = (tmp_path / "OC-GoldenGate" / "Kexts"
               / "IntelCommpage.kext" / "Contents" / "MacOS"
               / "IntelCommpage")
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"\x00" + bp.COMMPAGE_HOT_STRINGS[0]
                        + b" %s (%d)\n\x00keepme\x00")
        changes = bp.quiet_intelcommpage(
            tmp_path, runner=lambda cmd: type(
                "P", (), {"returncode": 0})())
        assert changes
        data = exe.read_bytes()
        assert bp.COMMPAGE_HOT_STRINGS[0] not in data
        assert b"keepme" in data
        assert (tmp_path / "OC-GoldenGate"
                / "ggpatcher-provenance.json").is_file()
        assert bp.quiet_intelcommpage(tmp_path) == []

    def test_data_side(self):
        tmp_path = Path(tempfile.mkdtemp())
        data = tmp_path / "Data"
        daemon = data / "Library/LaunchDaemons" \
            / "local.hao.skip-hello.plist"
        daemon.parent.mkdir(parents=True)
        daemon.write_bytes(b"plist")
        (data / "Users/Shared").mkdir(parents=True)
        (data / ".Spotlight-V100").mkdir()
        (data / ".Spotlight-V100/index").write_bytes(b"x")
        (data / "private/tmp").mkdir(parents=True)
        (data / "private/tmp/.skipHello").write_bytes(b"")
        (data / "private/etc").mkdir(parents=True)
        os.symlink("/var/db/timezone/zoneinfo/US/Pacific",
                   data / "private/etc/localtime")
        host_prefs = tmp_path / "preferences.plist"
        host_prefs.write_bytes(plistlib.dumps(
            {"System": {"System": {"ComputerName": "TahoeMac",
                                   "LocalHostName": "TahoeMac"}}}))
        uuid = "11111111-2222-3333-4444-555555555555"
        plan = bp.data_side_plan(
            data, exclude_volume_uuids=[uuid], timezone="Asia/Tokyo",
            host_prefs=host_prefs)
        assert any("skip-hello" in c for c in plan)
        assert any("Spotlight" in c for c in plan)
        assert all("TahoeMac" not in c for c in plan)
        changes = bp.apply_data_side(
            data, exclude_volume_uuids=[uuid], timezone="Asia/Tokyo",
            host_prefs=host_prefs)
        assert changes
        assert not daemon.exists()
        assert (daemon.parent / "local.hao.skip-hello.plist"
                ".ggpatcher-disabled").exists()
        assert not (data / "private/tmp/.skipHello").exists()
        assert not (data / ".Spotlight-V100").exists()
        fstab = (data / "private/etc/fstab").read_text()
        assert f"UUID={uuid} none apfs rw,noauto" in fstab
        assert os.readlink(data / "private/etc/localtime") == \
            "/var/db/timezone/zoneinfo/Asia/Tokyo"
        prefs = plistlib.loads(
            (data / "Library/Preferences/SystemConfiguration"
             / "preferences.plist").read_bytes())
        assert prefs["System"]["System"]["ComputerName"] == "TahoeMac"
        # idempotent
        assert bp.apply_data_side(
            data, exclude_volume_uuids=[uuid], timezone="Asia/Tokyo",
            host_prefs=host_prefs) == []


if __name__ == '__main__':
    unittest.main()


class EspSpaceTest(unittest.TestCase):
    def test_fit_kext_plan_network_first(self):
        plan = [("SimpleHDA.kext", None, None, 8),
                ("ForbiddenItlwm.kext", None, None, 16)]
        fit, excluded = bp.fit_kext_plan(plan, 20)
        assert [b for b, *_ in fit] == ["ForbiddenItlwm.kext"]
        assert [b for b, *_ in excluded] == ["SimpleHDA.kext"]

    def test_esp_root_logs_are_cleanup_candidates(self):
        from ggpatcher import esp as esp_mod
        tmp_path = Path(tempfile.mkdtemp())
        efi = tmp_path / "EFI"
        efi.mkdir()
        log = tmp_path / "opencore-2026-12-30-000000.txt"
        log.write_bytes(b"x" * 1000)
        plan = esp_mod.esp_cleanup_plan(efi)
        assert log in [Path(i.path) for i in plan.items]
        report = esp_mod.esp_cleanup_apply(
            efi, plan, needed_bytes=1000, free_bytes=0)
        assert not log.exists()
        assert report.freed_bytes >= 1000
