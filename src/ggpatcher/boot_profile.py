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
- disables the launchd services that crash-loop without
  Wi-Fi/Bluetooth or under translation (bluetoothd, searchpartyd,
  mds) in the GG Data volume. Spotlight indexing of the other
  system stops with mds; Tahoe's own Spotlight is untouched.

Everything is reversible: ``minimal=False`` removes ``-igfxvesa``
and re-enables the launchd labels; kext enablement is left to the
Tahoe-import selection.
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
WIFI_BT_KEXTS = {
    "ForbiddenItlwm.kext", "itlwm.kext", "AirportItlwm.kext",
    "AirportBrcmFixup.kext", "IntelBluetoothFirmware.kext",
    "IntelBTPatcher.kext", "BlueToolFixup.kext",
    "BTLEAdvFixup.kext", "BrcmPatchRAM3.kext",
    "BrcmFirmwareData.kext", "BrcmBluetoothInjector.kext",
}

# Non-essential before first GUI arrival.
NONESSENTIAL_KEXTS = {
    "AppleALC.kext", "SimpleHDA.kext", "BrightnessKeys.kext",
    "RealtekRTL8111.kext", "VPXFixup.kext", "YogaSMC.kext",
    "SMCLightSensor.kext", "SMCSuperIO.kext", "SMCProcessor.kext",
}

# launchd labels disabled in GG Data while the profile is on.
DISABLED_LABELS = (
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
                       oclp_wifi_bt: bool = False):
    """Return (new_config, report). Input is not mutated."""
    new = copy.deepcopy(config)
    report = ProfileReport()
    args = _boot_args(new)
    if minimal:
        if "-btleadv" in args and not oclp_wifi_bt:
            args.remove("-btleadv")
            report.changes.append(
                "boot-args: -btleadv removed (Bluetooth off)")
        if "-igfxvesa" not in args:
            args.append("-igfxvesa")
            report.changes.append(
                "boot-args: -igfxvesa added (VESA framebuffer, "
                "software rendering for first boot)")
        for entry in new.get("Kernel", {}).get("Add", []):
            bundle = entry.get("BundlePath", "")
            base = bundle.rsplit("/", 1)[-1]
            if entry.get("Enabled") and (
                    (base in WIFI_BT_KEXTS and not oclp_wifi_bt)
                    or base in NONESSENTIAL_KEXTS):
                entry["Enabled"] = False
                kind = ("Wi-Fi/Bluetooth (OCLP patchなし標準)"
                        if base in WIFI_BT_KEXTS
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
                        oclp_wifi_bt: bool = False):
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
    labels = [l for l in DISABLED_LABELS
              if not (oclp_wifi_bt and l in
                      ("com.apple.bluetoothd",
                       "com.apple.searchpartyd"))]
    for label in labels:
        if minimal and new.get(label) is not True:
            new[label] = True
            changes.append(f"launchd disabled: {label}")
        if not minimal and label in new:
            del new[label]
            changes.append(f"launchd re-enabled: {label}")
    return path, current, new, changes


def write_disabled_plist(data_root: Path, *, minimal: bool = True,
                         oclp_wifi_bt: bool = False):
    """Apply the launchd side; backs up the previous plist once."""
    path, current, new, changes = disabled_plist_plan(
        data_root, minimal=minimal, oclp_wifi_bt=oclp_wifi_bt)
    if new == current:
        return path, changes
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = path.with_name("disabled.plist.ggpatcher-backup")
    if path.is_file() and not backup.exists():
        backup.write_bytes(path.read_bytes())
    path.write_bytes(plistlib.dumps(new))
    return path, changes
