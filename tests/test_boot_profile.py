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
        # Panic capture survives Tahoe quirks sync: picker sets
        # PanicNoKextDump=false on GG, boot-profile must keep it
        # (otherwise the two plans oscillate).
        cfg = config()
        cfg["Kernel"]["Quirks"]["PanicNoKextDump"] = False
        t = tahoe()
        t["Kernel"]["Quirks"]["PanicNoKextDump"] = True
        new2, _ = bp.apply_boot_profile(cfg, t)
        assert new2["Kernel"]["Quirks"]["PanicNoKextDump"] is False
        assert new["Kernel"]["Emulate"]["DummyPowerManagement"]
        args = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        # Tahoe-donor GPU driver incomplete by default:
        # -igfxvesa stays (software GUI), -wegbeta added.
        assert "-igfxvesa" in args.split()
        assert "-wegbeta" in args.split()
        assert "amfi_force_policy" not in args
        assert "-btleadv" not in args.split()
        for want in ("darkwake=0", "unfairgva=4",
                     "amfi_get_out_of_my_way=1", "-lilubetaall",
                     "auxKCAtBoot=false", "-crypt_force_avx", "-v"):
            assert want in args.split(), want
        en = enabled(new)
        # Tahoe-only builds gated off on Darwin 27; Bluetooth
        # itself stays usable via firmware + BlueToolFixup.
        assert not en["ForbiddenItlwm.kext"]
        assert not en["BTLEAdvFixup.kext"]
        for e in new["Kernel"]["Add"]:
            if e["BundlePath"] in ("ForbiddenItlwm.kext",
                                   "BTLEAdvFixup.kext"):
                assert e["MaxKernel"] == "25.99.99"
        assert en["RealtekRTL8111.kext"]      # network on
        assert en["IntelBluetoothFirmware.kext"]
        assert en["BlueToolFixup.kext"]
        nv_add = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]
        assert nv_add["bluetoothExternalDongleFailed"] == b"\x00"
        assert nv_add["bluetoothInternalControllerInfo"] == \
            b"\x00" * 14
        nv_del = new["NVRAM"]["Delete"][bp.BOOT_ARGS_GUID]
        assert "bluetoothExternalDongleFailed" in nv_del
        assert "bluetoothInternalControllerInfo" in nv_del
        assert en["AppleALC.kext"]            # Tahoe-proven, back on
        assert en["HaoExec.kext"] and en["WhateverGreen.kext"]
        patches = new["Kernel"]["Patch"]
        assert [p["Comment"] for p in patches] == [
            bp.NX_PATCH_COMMENT, bp.AHCI_PATCH_COMMENT]
        assert patches[0]["Find"] == bp.NX_FIND
        assert patches[0]["Identifier"] == "kernel"
        ahci = patches[1]
        # Exact Darwin 27 AppleAHCIPort format string; only its
        # first byte is zeroed, so the log call prints nothing
        # and AbortCommands itself is untouched.
        assert ahci["Identifier"] == "com.apple.driver.AppleAHCIPort"
        assert ahci["Find"] == (
            b"[AHCI][PRT][%08X] %s::%d:Port %d - called, "
            b"deviceWithError %d, errCode = 0x%08x")
        assert ahci["Replace"] == b"\x00" + ahci["Find"][1:]
        assert ahci["Count"] == 1 and ahci["Enabled"]
        assert ahci["MinKernel"] == "27.0.0"
        assert ahci["MaxKernel"] == "27.99.99"
        assert any("AHCI AbortCommands" in c
                   for c in report.changes)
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
        # wired network stays on either way; Tahoe-only Wi-Fi
        # stays gated off
        assert en["RealtekRTL8111.kext"]
        assert not en["ForbiddenItlwm.kext"]

    def test_minimal_off_removes_v_and_printf_patches(self):
        new, _ = bp.apply_boot_profile(config(), tahoe())
        off, _ = bp.apply_boot_profile(new, tahoe(), minimal=False,
                                       verbose=False)
        args = off["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-v" not in args.split()
        assert off["Kernel"]["Patch"] == []

    def test_printf_patches_keep_unrelated_and_do_not_duplicate(self):
        cfg = config()
        cfg["Kernel"]["Patch"] = [
            {"Comment": "unrelated", "Enabled": True},
            {"Comment": bp.AHCI_PATCH_COMMENT, "Enabled": True,
             "Identifier": bp.AHCI_IDENTIFIER, "Find": bp.AHCI_FIND,
             "Replace": bp.AHCI_REPLACE},
        ]
        new, _ = bp.apply_boot_profile(cfg, tahoe())
        comments = [p["Comment"] for p in new["Kernel"]["Patch"]]
        assert comments == ["unrelated", bp.AHCI_PATCH_COMMENT,
                            bp.NX_PATCH_COMMENT]
        off, _ = bp.apply_boot_profile(new, tahoe(), minimal=False,
                                       verbose=False)
        assert [p["Comment"] for p in off["Kernel"]["Patch"]] == [
            "unrelated"]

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
            "IntelBluetoothFirmware.kext"]
        assert bp.copy_kext_files(plan) == [
            "IntelBluetoothFirmware.kext"]
        assert bp.kext_files_plan(efi, cfg, tahoe_dir) == []
        # Downgraded Lilu (hao generic) is restored from Tahoe.
        for tree, version in ((tahoe_dir, "1.7.3"),
                              (efi / "OC-GoldenGate", "1.7.2")):
            info = tree / "Kexts/Lilu.kext/Contents/Info.plist"
            info.parent.mkdir(parents=True, exist_ok=True)
            info.write_bytes(plistlib.dumps(
                {"CFBundleShortVersionString": version}))
        plan = bp.kext_files_plan(efi, cfg, tahoe_dir)
        assert [b for b, *_ in plan] == ["Lilu.kext"]
        assert bp.copy_kext_files(plan) == ["Lilu.kext"]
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
        (daemon.parent / "local.hao.skip-hello.plist"
         ".ggpatcher-disabled").write_bytes(b"plist")
        (data / "Users/Shared").mkdir(parents=True)
        (data / ".Spotlight-V100").mkdir()
        (data / ".Spotlight-V100/index").write_bytes(b"x")
        (data / "private/tmp").mkdir(parents=True)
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
        assert daemon.exists()          # skip-hello restored
        assert not (daemon.parent / "local.hao.skip-hello.plist"
                    ".ggpatcher-disabled").exists()
        assert (data / "private/tmp/.skipHello").exists()
        retry = data / "Library/LaunchDaemons" \
            / "local.ggpatcher.bluetooth-retry.plist"
        assert retry.exists()
        retry_plist = plistlib.loads(retry.read_bytes())
        assert retry_plist["Label"] == bp.BT_RETRY_LABEL
        assert "bluetoothExternalDongleFailed=%00" in \
            retry_plist["ProgramArguments"][2]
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


class GpuAccelerateTest(unittest.TestCase):
    def test_donor_complete_still_safe_first_boot(self):
        # Measured 2026-12-30 kernel panic with acceleration on
        # first boot: donor complete alone keeps -igfxvesa.
        new, _ = bp.apply_boot_profile(
            config(), tahoe(), gpu_donor_complete=True)
        args = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-igfxvesa" in args.split()

    def test_accelerate_opt_in_removes_igfxvesa(self):
        new, _ = bp.apply_boot_profile(
            config(), tahoe(), gpu_donor_complete=True,
            gpu_accelerate=True)
        args = new["NVRAM"]["Add"][bp.BOOT_ARGS_GUID]["boot-args"]
        assert "-igfxvesa" not in args.split()
