"""Minimal first-boot profile for Golden Gate on real hardware.

Measured on the IdeaPad 320 (2026-12-30): Golden Gate progresses
through launchd but never reaches the GUI. WhateverGreen cannot
resolve the framebuffer (the Darwin 27 kernel has no Intel iGPU
driver for UHD 620), bluetoothd respawns in a loop (no Wi-Fi/BT
kexts on the GG side), and mds/searchpartyd crash-loop under
translation while indexing the Tahoe volume too.

The standard first-boot profile therefore:
- adds ``-igfxvesa`` so WindowServer runs on the VESA framebuffer
  (software rendering) instead of waiting for a GPU driver;
- keeps OCLP Wi-Fi/Bluetooth patches OUT (user decision
  2026-12-30; the Tahoe configuration has none either -- Wi-Fi is
  ForbiddenItlwm and Bluetooth is IntelBluetoothFirmware, both
  disabled on the GG side until boot is confirmed): every
  Wi-Fi/Bluetooth kext entry is disabled and ``-btleadv`` is
  removed;
- disables non-essential Tahoe-inherited kexts that only add
  failure surface before first GUI arrival;
- keeps bluetoothd, searchpartyd and mds ENABLED by default
  (user decision 2026-12-30): any disabled.plist entries for them
  are removed, and the Tahoe-inherited Bluetooth kexts
  (IntelBluetoothFirmware, BlueToolFixup, IntelBTPatcher,
  BTLEAdvFixup -- none of these is an OCLP patch) are enabled so
  bluetoothd has hardware. ``services=False`` is selectable for
  environments where they crash-loop; only then are the labels
  disabled and the Bluetooth kexts turned off.

Everything is reversible: ``minimal=False`` removes ``-igfxvesa``;
kext enablement otherwise follows the Tahoe-import selection.
"""
from __future__ import annotations

import copy
import plistlib
from dataclasses import dataclass, field
from pathlib import Path

BOOT_ARGS_GUID = "7C436110-AB2A-4BBB-A880-FE41995C9F82"

# Wi-Fi/Bluetooth: OCLP patches are never added on the GG side
# (standard, user decision 2026-12-30). These entries, if present
# from the Tahoe configuration, stay disabled in the profile.
WIFI_KEXTS = {
    "ForbiddenItlwm.kext", "itlwm.kext", "AirportItlwm.kext",
    "AirportBrcmFixup.kext",
}
# Tahoe-inherited Bluetooth stack (not OCLP patches). Enabled by
# default together with bluetoothd/searchpartyd.
BLUETOOTH_KEXTS = {
    "IntelBluetoothFirmware.kext", "IntelBTPatcher.kext",
    "BlueToolFixup.kext", "BTLEAdvFixup.kext",
    "BrcmPatchRAM3.kext", "BrcmFirmwareData.kext",
    "BrcmBluetoothInjector.kext",
}
WIFI_BT_KEXTS = WIFI_KEXTS | BLUETOOTH_KEXTS

# Non-essential before first GUI arrival.
NONESSENTIAL_KEXTS = {
    "AppleALC.kext", "SimpleHDA.kext", "BrightnessKeys.kext",
    "RealtekRTL8111.kext", "VPXFixup.kext", "YogaSMC.kext",
    "SMCLightSensor.kext", "SMCSuperIO.kext", "SMCProcessor.kext",
}

# launchd labels kept enabled by default; disabled only when
# services=False is explicitly selected.
SERVICE_LABELS = (
    "com.apple.bluetoothd",
    "com.apple.searchpartyd",
    "com.apple.metadata.mds",
)

DISABLED_PLIST_REL = Path(
    "private/var/db/com.apple.xpc.launchd/disabled.plist")


@dataclass
class ProfileReport:
    changes: list = field(default_factory=list)


def _boot_args(config: dict) -> list:
    add = config.setdefault("NVRAM", {}).setdefault("Add", {})
    guid = add.setdefault(BOOT_ARGS_GUID, {})
    return guid.get("boot-args", "").split()


def _set_boot_args(config: dict, args: list) -> None:
    guid = config["NVRAM"]["Add"][BOOT_ARGS_GUID]
    guid["boot-args"] = " ".join(args)


# AirportBrcmFixup only: BlueToolFixup/BrcmPatchRAM are ordinary
# Bluetooth fixups (the IdeaPad Tahoe enables BlueToolFixup with
# no OCLP root patch at all, measured 2026-12-30).
OCLP_MARKER_KEXTS = {"AirportBrcmFixup.kext"}


def infer_oclp_wifi_bt(tahoe_config: dict) -> bool:
    """Initial value from the Tahoe configuration: OCLP Wi-Fi/BT
    patching is present only if its marker kexts are enabled there.
    The IdeaPad Tahoe has none (ForbiddenItlwm/IntelBluetooth
    Firmware), so the default is OFF."""
    for entry in tahoe_config.get("Kernel", {}).get("Add", []):
        base = entry.get("BundlePath", "").rsplit("/", 1)[-1]
        if entry.get("Enabled") and base in OCLP_MARKER_KEXTS:
            return True
    return False


def apply_boot_profile(config: dict, *, minimal: bool = True,
                       oclp_wifi_bt: bool = False,
                       services: bool = True):
    """Return (new_config, report). Input is not mutated."""
    new = copy.deepcopy(config)
    report = ProfileReport()
    args = _boot_args(new)
    if minimal:
        bt_on = services or oclp_wifi_bt
        if "-btleadv" in args and not bt_on:
            args.remove("-btleadv")
            report.changes.append(
                "boot-args: -btleadv removed (Bluetooth off)")
        if bt_on and "-btleadv" not in args and any(
                e.get("BundlePath", "").rsplit("/", 1)[-1]
                == "BTLEAdvFixup.kext"
                for e in new.get("Kernel", {}).get("Add", [])):
            args.append("-btleadv")
            report.changes.append(
                "boot-args: -btleadv added (Bluetooth on, "
                "Tahoe-inherited)")
        if "-igfxvesa" not in args:
            args.append("-igfxvesa")
            report.changes.append(
                "boot-args: -igfxvesa added (VESA framebuffer, "
                "software rendering for first boot)")
        for entry in new.get("Kernel", {}).get("Add", []):
            bundle = entry.get("BundlePath", "")
            base = bundle.rsplit("/", 1)[-1]
            if base in BLUETOOTH_KEXTS and bt_on:
                if not entry.get("Enabled"):
                    entry["Enabled"] = True
                    report.changes.append(
                        f"kext enabled: {bundle} (Bluetooth, "
                        "Tahoe構成流用・OCLPパッチではない)")
                continue
            if entry.get("Enabled") and (
                    (base in WIFI_KEXTS and not oclp_wifi_bt)
                    or (base in BLUETOOTH_KEXTS and not bt_on)
                    or base in NONESSENTIAL_KEXTS):
                entry["Enabled"] = False
                kind = ("Wi-Fi (OCLP patchなし標準)"
                        if base in WIFI_KEXTS
                        else "Bluetooth (services off)"
                        if base in BLUETOOTH_KEXTS
                        else "non-essential")
                report.changes.append(f"kext disabled: {bundle} ({kind})")
        quirks = new.get("Kernel", {}).get("Quirks", {})
        if quirks.get("SetApfsTrimTimeout") != -1:
            quirks["SetApfsTrimTimeout"] = -1
            report.changes.append(
                "Kernel.Quirks.SetApfsTrimTimeout=-1 "
                "(APFS TRIM off; AHCI abort flood guard)")
    else:
        if "-igfxvesa" in args:
            args.remove("-igfxvesa")
            report.changes.append("boot-args: -igfxvesa removed")
    _set_boot_args(new, args)
    return new, report


def disabled_plist_plan(data_root: Path, *, minimal: bool = True,
                        oclp_wifi_bt: bool = False,
                        services: bool = True):
    """(path, current dict, new dict, changes) for GG Data."""
    path = Path(data_root) / DISABLED_PLIST_REL
    current = {}
    if path.is_file():
        try:
            current = plistlib.loads(path.read_bytes())
        except Exception:
            current = {}
    new = dict(current)
    changes = []
    # Default (services=True): bluetoothd/searchpartyd/mds stay
    # usable -- remove any disabled entries. Only an explicit
    # services=False selection disables them.
    for label in SERVICE_LABELS:
        if services or not minimal:
            if label in new:
                del new[label]
                changes.append(f"launchd re-enabled: {label}")
        elif new.get(label) is not True:
            new[label] = True
            changes.append(f"launchd disabled: {label}")
    return path, current, new, changes


def write_disabled_plist(data_root: Path, *, minimal: bool = True,
                         oclp_wifi_bt: bool = False,
                         services: bool = True):
    """Apply the launchd side; backs up the previous plist once."""
    path, current, new, changes = disabled_plist_plan(
        data_root, minimal=minimal, oclp_wifi_bt=oclp_wifi_bt,
        services=services)
    if new == current:
        return path, changes
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name("disabled.plist.ggpatcher-backup")
    if path.is_file() and not backup.exists():
        backup.write_bytes(path.read_bytes())
    path.write_bytes(plistlib.dumps(new))
    return path, changes


def bluetooth_kext_files_plan(efi_dir: Path, gg_config: dict,
                             tahoe_dir: Path):
    """BT kext entries enabled in GG config whose files are
    missing from OC-GoldenGate/Kexts but present in Tahoe's tree.
    Returns [(bundle, src, dst, size_bytes)]."""
    out = []
    gg_kexts = Path(efi_dir) / "OC-GoldenGate" / "Kexts"
    for entry in gg_config.get("Kernel", {}).get("Add", []):
        bundle = entry.get("BundlePath", "")
        base = bundle.rsplit("/", 1)[-1]
        if base not in BLUETOOTH_KEXTS or not entry.get("Enabled"):
            continue
        dst = gg_kexts / bundle
        src = Path(tahoe_dir) / "Kexts" / bundle
        if not dst.exists() and src.is_dir():
            size = sum(f.stat().st_size
                       for f in src.rglob("*") if f.is_file())
            out.append((bundle, src, dst, size))
    return out


def copy_bluetooth_kext_files(plan) -> list:
    import shutil
    done = []
    for bundle, src, dst, _size in plan:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dst)
        done.append(bundle)
    return done
