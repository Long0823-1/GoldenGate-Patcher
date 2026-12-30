"""First-boot profile for Golden Gate on real hardware.

Measured on the IdeaPad 320 (2026-12-30): Golden Gate reaches
kernel/launchd/WindowServer/loginwindow but Setup Assistant's
session (user/248) is never created. The causes found, and what
this profile does about each (user decision 2026-12-30: fix all):

- The hao opencore-generic post overwrote the GG config with the
  generic VM identity (SMBIOS iMac20,1, generic quirks) although
  the caller had prepared it from Tahoe's working configuration.
  The profile re-applies Tahoe's PlatformInfo, quirks (Booter /
  Kernel / UEFI), DeviceProperties and boot-args as the base, so
  GG boots with exactly the identity Tahoe proves on this
  machine. (hao-patcher also no longer overwrites an inherited
  non-generic identity; this is the belt-and-braces path for an
  already-assembled ESP.) Identity values are copied, never
  printed.
- Darwin 27 ships no Intel GPU driver and the GG system has
  no AppleIntelKBLGraphicsMTLDriver binary (Tahoe keeps it in
  its dyld shared cache), so WindowServer cannot create a
  MetalDevice and the GUI never appears (measured IdeaPad
  2026-12-30; hao docs/own-opencore.md Surface Book). GPU
  drivers therefore come from the Tahoe donor, selected by
  CPU + GPU generation (gpu_donor.py, LSM tahoe-donor style).
  Until that donor set is complete (MTLDriver binary included)
  ``-igfxvesa`` stays: firmware framebuffer + skip-hello is
  the GUI-reachable software path. WhateverGreen needs
  ``-wegbeta`` on Darwin 27.
- ``amfi_force_policy=8`` (hao's dyld policy hardening) kills
  Chrome's renderer and is not needed for first boot: removed.
  boot-args are Tahoe's plus hao's required set
  (-lilubetaall, amfi_get_out_of_my_way=1, auxKCAtBoot=false,
  -crypt_force_avx when CryptexFixup is loaded) plus -v for the
  first boot (user standard; the printf flood that made -v
  unusable is silenced below).
- Network kexts were all off: RealtekRTL8111 is enabled (files
  copied from Tahoe's tree by the caller when missing, ESP space
  ensured automatically). OCLP Wi-Fi/Bluetooth patches stay
  selectable, default off (user decision); AirportBrcmFixup is
  the only OCLP marker.
- bluetoothd/searchpartyd/mds stay ENABLED (user decision):
  disabled.plist entries are removed and the Tahoe Bluetooth
  kext stack is enabled so bluetoothd has hardware. Measured
  2026-12-30 (IdeaPad, GG launchd log): the first bluetoothd
  ran 13.3 s and exit(1)ed, every later run exit(1)ed in
  ~0.4 s every 10 s -- the first-boot HCI miss that sets
  bluetoothExternalDongleFailed=%01, after which bluetoothd
  falls back to a placeholder chipset and never retries the
  Intel controller until the flag is cleared (macOS27-
  HacktinMac issue 21, same GG build). The AppleKeyStore
  "unexpected session uid: -1" line is that loop seen before
  any user session exists, not a keystore fault. Two Tahoe
  builds fed the miss and are gated to Darwin 25
  (MaxKernel 25.99.99, disabled here): BTLEAdvFixup 0.9.15
  (its bluetoothd patch patterns are macOS 26.7.x builds and
  its USB HCI hooks still install on Darwin 27) and
  ForbiddenItlwm 0.8.0 (it refuses to start off Tahoe:
  "this kext is for macOS Tahoe"). IntelBluetoothFirmware +
  BlueToolFixup stay enabled, so Bluetooth itself is usable;
  BLE advertising/AirDrop and Intel Wi-Fi wait for Darwin 27
  builds (e.g. Eric-BlueToolFixup, macOS 14-27, which also
  forbids IntelBTPatcher alongside -- so IntelBTPatcher is
  kept disabled). The GG config also guarantees the NVRAM
  pair bluetoothExternalDongleFailed=00 /
  bluetoothInternalControllerInfo=14 zero bytes in Add+Delete
  (every GG boot clears a flag a previous GG boot set), and
  the Data side installs a bounded one-shot retry daemon
  that clears the flag and kickstarts bluetoothd once if the
  first-boot miss still happens. hao's generic post also
  downgraded Lilu 1.7.3->1.7.2 and VirtualSMC 1.3.9->1.3.8
  versus Tahoe; the kext copy plan now restores Tahoe's
  newer copies instead of only filling missing files.
- Console printf flood: the kernel prints "Data/Stack execution
  not permitted" on every NX fault (hao's design) and
  IntelCommpage printed on every exec. A Kernel.Patch silences
  the NX format string (unique in the BootKC, measured) and the
  hot IntelCommpage format strings are quieted in place with a
  provenance record (hao-patcher source gates them behind
  ic_debug=1 for future rebuilds). AppleAHCIPort likewise logs
  "AbortCommands::5382:Port 1 - called, deviceWithError 0,
  errCode = 0xe0030005" about once a second for the empty
  optical drive on SATA Port 1 (known since Ventura 13.3 on
  ATAPI drives; also on Tahoe, where it only fills the log, but
  on the verbose GG console it slows boot). A second
  Kernel.Patch, targeted at com.apple.driver.AppleAHCIPort,
  zeroes the first byte of that one format string -- the exact
  string "[AHCI][PRT][%08X] %s::%d:Port %d - called,
  deviceWithError %d, errCode = 0x%08x\\n", identical in the
  Darwin 27.0-27.4 AppleAHCIPort (blacktop/symbolicator string
  tables) -- so the log call prints nothing while
  AbortCommands itself, and every other AHCI log, is unchanged.
  The often-copied 40600200 -> 00000000 AppleAHCIPort patch is
  NOT used: it is the SATA hotplug-enable / ALPM IO-error fix
  (it makes drives removable and breaks disk sleep), and the
  Ventura DVD-spam reporter tried it without success; an SSDT
  disabling the ACPI port device was likewise ineffective
  (AppleAHCIPort enumerates ports from the controller).
- Data side (apply_data_side): while no user exists the
  skip-hello daemon is restored and /private/tmp/.skipHello
  is created -- measured 2026-12-30 with both removed,
  loginwindow/WindowServer ran but no user/248 (Setup
  Assistant) session was ever created, i.e. the Metal-only
  hello/language screen is where first boot stalls (hao
  own-opencore notes: touch .skipHello until Setup is done;
  the generic image completes Setup with it). An empty
  prev-lang:kbd is dropped from the GG config so the real
  NVRAM language survives. Spotlight index reset on the GG
  Data volume, Tahoe volumes
  excluded from GG by fstab noauto entries (GG-side only; Tahoe
  Spotlight untouched), timezone and hostnames inherited from
  Tahoe (the GG defaults US/Pacific and a generic hostname feed
  the bluetoothd/Kerberos digest-service loops), stale Bluetooth
  preferences dropped.

Everything is reversible: ``minimal=False`` removes -v and the
NX/AHCI patches; identity/quirks/boot-args merging from Tahoe
is kept (it is the standard GG generation), kext enablement
otherwise
follows the Tahoe selection.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

BOOT_ARGS_GUID = "7C436110-AB2A-4BBB-A880-FE41995C9F82"

# Wi-Fi: ForbiddenItlwm/itlwm/AirportItlwm are the Tahoe-proven
# Intel Wi-Fi stack (not OCLP root patches) and are enabled.
# AirportBrcmFixup is the OCLP marker: selectable, default off.
WIFI_KEXTS = {
    "ForbiddenItlwm.kext", "itlwm.kext", "AirportItlwm.kext",
}
OCLP_KEXTS = {"AirportBrcmFixup.kext"}
NETWORK_KEXTS = WIFI_KEXTS | {"RealtekRTL8111.kext"}
# Tahoe-inherited Bluetooth stack (not OCLP patches). Enabled by
# default together with bluetoothd/searchpartyd.
BLUETOOTH_KEXTS = {
    "IntelBluetoothFirmware.kext", "IntelBTPatcher.kext",
    "BlueToolFixup.kext", "BTLEAdvFixup.kext",
    "BrcmPatchRAM3.kext", "BrcmFirmwareData.kext",
    "BrcmBluetoothInjector.kext",
}
WIFI_BT_KEXTS = WIFI_KEXTS | BLUETOOTH_KEXTS | OCLP_KEXTS

# Tahoe-build-only kexts (MinKernel 25.0.0 on the IdeaPad):
# BTLEAdvFixup's bluetoothd patterns are macOS 26.7.x builds,
# ForbiddenItlwm refuses to start off Tahoe, SimpleHDA is a
# Tahoe audio build. On Darwin 27 they are gated off
# (MaxKernel 25.99.99) instead of force-loaded by
# -lilubetaall; Bluetooth/Wi-Fi return via Darwin 27 builds.
TAHOE_ONLY_KEXTS = {
    "BTLEAdvFixup.kext", "ForbiddenItlwm.kext", "SimpleHDA.kext",
}
TAHOE_MAX_KERNEL = "25.99.99"

# IntelBTPatcher hooks the same bluetoothd/USB paths as
# BlueToolFixup/BTLEAdvFixup; enabling it alongside breaks
# Bluetooth (Eric-BlueToolFixup install notes). Kept disabled.
CONFLICT_KEXTS = {"IntelBTPatcher.kext"}

# Never on the Golden Gate side, by default (user decision
# 2026-12-30): VPXFixup is a Tahoe Apple Music DRM fix for the
# KBL iGPU; GG has no such path and it must not be copied or
# enabled there even when Tahoe enables it.
EXCLUDED_KEXTS = {"VPXFixup.kext"}

# NVRAM pair BlueToolFixup needs for Intel Bluetooth, in
# Add+Delete so every GG boot clears a dongle-failed flag a
# previous GG boot set (see module docstring).
BT_NVRAM_VARS = {
    "bluetoothExternalDongleFailed": b"\x00",
    "bluetoothInternalControllerInfo": b"\x00" * 14,
}

# Tahoe-proven kexts an earlier profile disabled before first GUI
# arrival; they are re-enabled to match Tahoe.
NONESSENTIAL_KEXTS = {
    "AppleALC.kext", "BrightnessKeys.kext",
    "YogaSMC.kext",
    "SMCLightSensor.kext", "SMCSuperIO.kext", "SMCProcessor.kext",
}

# launchd labels kept enabled by default; disabled only when
# services=False is explicitly selected. searchpartyd's real
# label carries the icloud prefix (GG launchd log, measured);
# the bare form is kept so a stale entry is still cleared.
SERVICE_LABELS = (
    "com.apple.bluetoothd",
    "com.apple.icloud.searchpartyd",
    "com.apple.searchpartyd",
    "com.apple.metadata.mds",
)

DISABLED_PLIST_REL = Path(
    "private/var/db/com.apple.xpc.launchd/disabled.plist")

# hao's required boot-args on top of Tahoe's (amfi_force_policy
# deliberately absent: removed 2026-12-30, see module docstring).
HAO_BOOT_ARGS = ("-lilubetaall", "-wegbeta",
                 "amfi_get_out_of_my_way=1",
                 "auxKCAtBoot=false")
REMOVED_BOOT_ARG_PREFIXES = ("amfi_force_policy=",)
REMOVED_BOOT_ARGS = ()

NX_PATCH_COMMENT = ("hao: silence Data/Stack execution printf "
                    "(NX flood)")
NX_FIND = b"Data/Stack execution not permitted"
NX_REPLACE = b"\x00ata/Stack execution not permitted"

# AppleAHCIPort AbortCommands log flood (empty optical drive,
# ~1/sec since Ventura 13.3; see module docstring). The Find is
# the exact format string from the Darwin 27.0-27.4
# AppleAHCIPort string tables (blacktop/symbolicator), minus
# the trailing newline; zeroing its first byte makes the log
# call print nothing. Identifier is the kext, not "kernel":
# the string lives in AppleAHCIPort, and OpenCore patches the
# named kext in the kernel collection. Darwin 27 only, like
# the NX patch: on Tahoe the same line is log noise only and
# Tahoe's config is never touched by this profile.
AHCI_PATCH_COMMENT = ("hao: silence AHCI AbortCommands printf "
                      "(empty optical drive flood)")
AHCI_IDENTIFIER = "com.apple.driver.AppleAHCIPort"
AHCI_FIND = (b"[AHCI][PRT][%08X] %s::%d:Port %d - called, "
             b"deviceWithError %d, errCode = 0x%08x")
AHCI_REPLACE = b"\x00" + AHCI_FIND[1:]

# (comment, identifier, find, replace, report label) for every
# printf-flood Kernel.Patch this profile manages.
PRINTF_PATCHES = (
    (NX_PATCH_COMMENT, "kernel", NX_FIND, NX_REPLACE,
     "Data/Stack execution printf抑制 (NX洪水対策、Darwin 27限定)"),
    (AHCI_PATCH_COMMENT, AHCI_IDENTIFIER, AHCI_FIND, AHCI_REPLACE,
     "AHCI AbortCommands printf抑制 (空光学ドライブ洪水対策、"
     "AppleAHCIPort、Darwin 27限定)"),
)

# IntelCommpage format strings printed per exec / per fault.
COMMPAGE_HOT_STRINGS = (
    b"IntelCommpage: process commpage mapping",
    b"IntelCommpage: synchronous misaligned SSE repair",
    b"IntelCommpage: Sandbox call 0x108",
)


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


def _enabled_bundles(config: dict) -> set:
    return {e.get("BundlePath", "").rsplit("/", 1)[-1]
            for e in config.get("Kernel", {}).get("Add", [])
            if e.get("Enabled")}


def _merge_tahoe_base(new: dict, tahoe: dict, report) -> None:
    """Tahoe identity/quirks/DeviceProperties as the GG base.

    Values are copied wholesale and never reported (SMBIOS)."""
    if tahoe.get("PlatformInfo") and \
            new.get("PlatformInfo") != tahoe["PlatformInfo"]:
        new["PlatformInfo"] = copy.deepcopy(tahoe["PlatformInfo"])
        report.changes.append(
            "PlatformInfo: Tahoe機種・identityへ同一化 "
            "(hao generic上書きを復元)")
    for section in ("Booter", "Kernel", "UEFI"):
        tahoe_quirks = tahoe.get(section, {}).get("Quirks")
        if tahoe_quirks is None:
            continue
        quirks = copy.deepcopy(tahoe_quirks)
        # DummyPowerManagement belongs under Kernel.Emulate;
        # OpenCore never reads it from Kernel.Quirks.
        quirks.pop("DummyPowerManagement", None)
        # Panic capture (picker verbose standard) sets
        # Kernel.Quirks.PanicNoKextDump=false on the GG side;
        # Tahoe sync must not revert it or picker/boot-profile
        # plans oscillate and the capture is lost.
        if section == "Kernel" and new.get("Kernel", {}) \
                .get("Quirks", {}).get("PanicNoKextDump") is False:
            quirks["PanicNoKextDump"] = False
        if new.get(section, {}).get("Quirks") != quirks:
            new.setdefault(section, {})["Quirks"] = quirks
            report.changes.append(
                f"{section}.Quirks: Tahoe実証値へ同一化")
    if tahoe.get("DeviceProperties") and \
            new.get("DeviceProperties") != tahoe["DeviceProperties"]:
        new["DeviceProperties"] = copy.deepcopy(
            tahoe["DeviceProperties"])
        report.changes.append(
            "DeviceProperties: Tahoe構成へ同一化 (iGPU含む)")
    # Kernel.Emulate: Tahoe's, plus DummyPowerManagement on (the
    # one GG diff: Darwin 27 has no Intel CPU PM for this CPU).
    emulate = copy.deepcopy(
        tahoe.get("Kernel", {}).get("Emulate", {}))
    emulate["DummyPowerManagement"] = True
    if new.get("Kernel", {}).get("Emulate") != emulate:
        new.setdefault("Kernel", {})["Emulate"] = emulate
        report.changes.append(
            "Kernel.Emulate: Tahoe値 + DummyPowerManagement=on")


def _merged_boot_args(new: dict, tahoe, *, minimal, bt_on,
                      verbose, report,
                      gpu_donor_complete=False,
                      gpu_accelerate=False) -> list:
    if tahoe:
        # Tahoe base first, then GG-only args already present
        # (hao set, -v) in their existing order: idempotent.
        args = _boot_args(copy.deepcopy(tahoe))
        for arg in _boot_args(new):
            if arg not in args:
                args.append(arg)
    else:
        args = _boot_args(new)
    kept = []
    for arg in args:
        if arg in REMOVED_BOOT_ARGS or arg.startswith(
                REMOVED_BOOT_ARG_PREFIXES):
            report.changes.append(f"boot-args: {arg} 除去")
            continue
        if arg not in kept:
            kept.append(arg)
    args = kept
    if minimal:
        for arg in HAO_BOOT_ARGS:
            if arg not in args:
                args.append(arg)
                report.changes.append(f"boot-args: {arg} 追加 (hao必須)")
        if any(e.get("BundlePath", "").rsplit("/", 1)[-1]
               == "CryptexFixup.kext" and e.get("Enabled")
               for e in new.get("Kernel", {}).get("Add", [])) \
                and "-crypt_force_avx" not in args:
            args.append("-crypt_force_avx")
            report.changes.append(
                "boot-args: -crypt_force_avx 追加 (CryptexFixup)")
        # Tahoe-donor GPU driver: acceleration only when the
        # donor set is complete (MTLDriver binary included).
        # Until then -igfxvesa keeps WindowServer on the
        # firmware framebuffer instead of crash-looping on
        # Failed to create MetalDevice (gpu_donor.py).
        # Measured 2026-12-30: with the donor MTLDriver
        # installed and -igfxvesa removed, the first GG boot
        # kernel-panicked before launchd (no log anywhere).
        # The driver stays installed, but acceleration is
        # opt-in (--gpu-accelerate / GUI toggle) after a
        # confirmed desktop; first boot is -igfxvesa safe.
        if gpu_donor_complete and gpu_accelerate \
                and "-igfxvesa" in args:
            args.remove("-igfxvesa")
            report.changes.append(
                "boot-args: -igfxvesa 除去 "
                "(TahoeドナーGPU driver完全、加速有効を明示指定)")
        if not (gpu_donor_complete and gpu_accelerate) \
                and "-igfxvesa" not in args:
            args.append("-igfxvesa")
            report.changes.append(
                "boot-args: -igfxvesa 追加 "
                "(初回はソフトウェア描画で安全にGUI到達。"
                "加速はデスクトップ確認後に明示指定)")
        if verbose and "-v" not in args:
            args.append("-v")
            report.changes.append(
                "boot-args: -v 追加 (初回verbose標準、"
                "printf洪水は抑制済み)")
        # -btleadv only with an enabled BTLEAdvFixup; the Tahoe
        # build is gated off on Darwin 27 (TAHOE_ONLY_KEXTS),
        # so the flag goes with it.
        btleadv_on = bt_on and any(
            e.get("BundlePath", "").rsplit("/", 1)[-1]
            == "BTLEAdvFixup.kext" and e.get("Enabled")
            for e in new.get("Kernel", {}).get("Add", []))
        if btleadv_on and "-btleadv" not in args:
            args.append("-btleadv")
            report.changes.append(
                "boot-args: -btleadv 追加 (BTLEAdvFixup有効)")
        if not btleadv_on and "-btleadv" in args:
            args.remove("-btleadv")
            # Report only a real GG change; -btleadv inherited
            # from Tahoe's base every run is not one
            # (idempotent re-apply must report no changes).
            if "-btleadv" in _boot_args(new):
                report.changes.append(
                    "boot-args: -btleadv 除去 "
                    "(BTLEAdvFixupはTahoeビルドのためGGでは無効)")
    elif "-v" in args and not verbose:
        args.remove("-v")
        report.changes.append("boot-args: -v 除去")
    return args


def _printf_patch_entry(comment, identifier, find, replace) -> dict:
    return {
        "Arch": "x86_64", "Base": "", "Comment": comment,
        "Count": 1, "Enabled": True, "Find": find,
        "Identifier": identifier, "Limit": 0, "Mask": b"",
        "MaxKernel": "27.99.99", "MinKernel": "27.0.0",
        "Replace": replace, "ReplaceMask": b"", "Skip": 0,
    }


def _ensure_bt_nvram(new: dict, report) -> None:
    """Guarantee the Intel Bluetooth NVRAM pair in Add+Delete.

    Delete is what makes OpenCore rewrite the variables on
    every GG boot, clearing a bluetoothExternalDongleFailed=%01
    a previous GG boot set after its first HCI miss; without
    it bluetoothd loops on the placeholder chipset. The
    misspelled lowercase variant is deleted too (it is what
    some configs wrote). An empty prev-lang:kbd is dropped so
    the real NVRAM language (Setup Assistant's) survives."""
    nvram = new.setdefault("NVRAM", {})
    add = nvram.setdefault("Add", {}).setdefault(
        BOOT_ARGS_GUID, {})
    delete = nvram.setdefault("Delete", {}).setdefault(
        BOOT_ARGS_GUID, [])
    changed = False
    for name, value in BT_NVRAM_VARS.items():
        if add.get(name) != value:
            add[name] = value
            changed = True
        if name not in delete:
            delete.append(name)
            changed = True
    if "bluetoothinternalControllerinfo" not in delete:
        delete.append("bluetoothinternalControllerinfo")
        changed = True
    if changed:
        report.changes.append(
            "NVRAM: bluetoothExternalDongleFailed=00 / "
            "bluetoothInternalControllerInfo をAdd+Deleteへ"
            " (GG起動毎にdongle-failedを解除、bluetoothd"
            "再起動ループ対策)")
    if add.get("prev-lang:kbd") in ("", b""):
        del add["prev-lang:kbd"]
        report.changes.append(
            "NVRAM: 空のprev-lang:kbdを除去 "
            "(実NVRAMの言語をSetup Assistantへ残す)")


def apply_boot_profile(config: dict, tahoe_config: dict = None, *,
                       minimal: bool = True,
                       oclp_wifi_bt: bool = False,
                       services: bool = True,
                       verbose: bool = True,
                       wifi_alt: str = "none",
                       eric_bt: bool = False,
                       gpu_donor_complete: bool = False,
                       gpu_accelerate: bool = False):
    """Return (new_config, report). Input is not mutated.

    With tahoe_config, Tahoe's identity/quirks/DeviceProperties/
    boot-args are the base (see module docstring)."""
    new = copy.deepcopy(config)
    report = ProfileReport()
    bt_on = services or oclp_wifi_bt
    if tahoe_config:
        _merge_tahoe_base(new, tahoe_config, report)
    tahoe_enabled = _enabled_bundles(tahoe_config) \
        if tahoe_config else None
    if minimal:
        for entry in new.get("Kernel", {}).get("Add", []):
            bundle = entry.get("BundlePath", "")
            base = bundle.rsplit("/", 1)[-1]
            want = None
            kind = ""
            if wifi_alt == "minhnhan" \
                    and base == "AirportItlwm.kext":
                # Darwin 27 build (wifi_alt.WIFI_PIN); the
                # Tahoe-build ForbiddenItlwm stays gated off.
                want = True
                kind = ("代替Wi-Fi (minhnhan AirportItlwm "
                        "Golden Gateビルド、Darwin 27限定)")
                for key, value in (("MinKernel", "27.0.0"),
                                   ("MaxKernel", "27.99.99")):
                    if entry.get(key) != value:
                        entry[key] = value
                        report.changes.append(
                            f"kext {key}={value}: {bundle} "
                            f"({kind})")
            elif base == "AirportItlwm.kext":
                # wifi_alt=none must actually disable it
                # (measured 2026-12-30: plan said no diff with
                # AirportItlwm still enabled).
                want = False
                kind = "代替Wi-Fiなし (明示指定で無効化)"
            elif base in TAHOE_ONLY_KEXTS:
                want = False
                kind = ("Tahoeビルド限定 (Darwin 27では"
                        "bluetoothd/Wi-Fiを壊すため無効、"
                        "MaxKernel 25.99.99)")
                if entry.get("MaxKernel") != TAHOE_MAX_KERNEL:
                    entry["MaxKernel"] = TAHOE_MAX_KERNEL
                    report.changes.append(
                        f"kext MaxKernel={TAHOE_MAX_KERNEL}: "
                        f"{bundle} ({kind})")
            elif base in EXCLUDED_KEXTS:
                want = False
                kind = "GG側には入れない (既定除外)"
            elif base in CONFLICT_KEXTS:
                want = False
                kind = "BlueToolFixupと競合 (併用禁止)"
            elif base in BLUETOOTH_KEXTS:
                want, kind = bt_on, "Bluetooth (Tahoe構成流用)"
            elif base in OCLP_KEXTS:
                want, kind = oclp_wifi_bt, "OCLP Wi-Fi/Bluetooth"
            elif base in NETWORK_KEXTS:
                want, kind = True, "ネットワーク (Tahoe構成流用)"
            elif base in NONESSENTIAL_KEXTS:
                want = True if tahoe_enabled is None \
                    else base in tahoe_enabled
                kind = "Tahoe実証kext"
            # Lilu/WhateverGreen must load on Darwin 27:
            # lift a Tahoe-era MaxKernel cap (with -wegbeta).
            if base in ("Lilu.kext", "WhateverGreen.kext"):
                cap = entry.get("MaxKernel") or ""
                if cap and cap < "27.0.0":
                    entry["MaxKernel"] = "27.99.99"
                    report.changes.append(
                        f"kext MaxKernel=27.99.99: {bundle} "
                        "(Darwin 27でロード、-wegbeta併用)")
            if want is not None and bool(entry.get("Enabled")) != want:
                entry["Enabled"] = want
                report.changes.append(
                    f"kext {'有効化' if want else '無効化'}: "
                    f"{bundle} ({kind})")
        if wifi_alt == "minhnhan" and not any(
                e.get("BundlePath", "").rsplit("/", 1)[-1]
                == "AirportItlwm.kext"
                for e in new.get("Kernel", {}).get("Add", [])):
            new.setdefault("Kernel", {}).setdefault(
                "Add", []).append({
                    "Arch": "Any",
                    "BundlePath": "AirportItlwm.kext",
                    "Comment": "minhnhan AirportItlwm GG 2.7.115",
                    "Enabled": True,
                    "ExecutablePath":
                        "Contents/MacOS/AirportItlwm",
                    "MaxKernel": "27.99.99",
                    "MinKernel": "27.0.0",
                    "PlistPath": "Contents/Info.plist",
                })
            report.changes.append(
                "kext追加: AirportItlwm.kext (代替Wi-Fi "
                "minhnhan Golden Gateビルド、Darwin 27限定)")
        if eric_bt:
            for entry in new.get("Kernel", {}).get("Add", []):
                if entry.get("BundlePath", "").rsplit(
                        "/", 1)[-1] == "BlueToolFixup.kext" \
                        and entry.get("Comment") \
                        != "Eric-BlueToolFixup 2.8.1":
                    entry["Comment"] = "Eric-BlueToolFixup 2.8.1"
                    report.changes.append(
                        "kext差し替え: BlueToolFixup.kext "
                        "(Eric版 2.8.1、macOS 14-27、"
                        "IntelBTPatcher併用禁止)")
        patches = new.setdefault("Kernel", {}).setdefault("Patch", [])
        for comment, identifier, find, replace, label \
                in PRINTF_PATCHES:
            if not any(p.get("Comment") == comment
                       for p in patches if isinstance(p, dict)):
                patches.append(_printf_patch_entry(
                    comment, identifier, find, replace))
                report.changes.append(
                    f"Kernel.Patch追加: {label}")
        _ensure_bt_nvram(new, report)
    else:
        patches = new.get("Kernel", {}).get("Patch", [])
        comments = {c for c, *_ in PRINTF_PATCHES}
        kept = [p for p in patches
                if not (isinstance(p, dict)
                        and p.get("Comment") in comments)]
        if len(kept) != len(patches):
            new["Kernel"]["Patch"] = kept
            report.changes.append(
                "Kernel.Patch除去: NX/AHCI printf抑制")
    args = _merged_boot_args(new, tahoe_config, minimal=minimal,
                             bt_on=bt_on, verbose=verbose,
                             report=report, gpu_donor_complete=gpu_donor_complete,
                             gpu_accelerate=gpu_accelerate)
    if _boot_args(new) != args:
        _set_boot_args(new, args)
        report.changes.append(
            "boot-args: " + " ".join(args))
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


# hao's generic post overwrites these with older payload
# copies (measured: Lilu 1.7.3->1.7.2, VirtualSMC
# 1.3.9->1.3.8); Tahoe's newer copy wins when present.
RESTORE_NEWER_KEXTS = {"Lilu.kext", "VirtualSMC.kext"}


def _kext_version(bundle_dir: Path):
    info = Path(bundle_dir) / "Contents" / "Info.plist"
    try:
        version = plistlib.loads(
            info.read_bytes()).get("CFBundleShortVersionString")
    except Exception:
        return None
    parts = []
    for piece in str(version or "").split("."):
        if not piece.isdigit():
            return None
        parts.append(int(piece))
    return tuple(parts) if parts else None


def kext_files_plan(efi_dir: Path, gg_config: dict,
                    tahoe_dir: Path):
    """Enabled top-level kext entries whose files are missing from
    OC-GoldenGate/Kexts but present in Tahoe's tree, plus
    RESTORE_NEWER_KEXTS whose GG copy is older than Tahoe's.
    Returns [(bundle, src, dst, size_bytes)]."""
    out = []
    gg_kexts = Path(efi_dir) / "OC-GoldenGate" / "Kexts"
    for entry in gg_config.get("Kernel", {}).get("Add", []):
        bundle = entry.get("BundlePath", "")
        if "/" in bundle or not entry.get("Enabled"):
            continue
        dst = gg_kexts / bundle
        src = Path(tahoe_dir) / "Kexts" / bundle
        if not src.is_dir():
            continue
        if dst.exists():
            if bundle not in RESTORE_NEWER_KEXTS:
                continue
            have, want = _kext_version(dst), _kext_version(src)
            if have is None or want is None or want <= have:
                continue
        size = sum(f.stat().st_size
                   for f in src.rglob("*") if f.is_file())
        out.append((bundle, src, dst, size))
    return out


def fit_kext_plan(plan, free_bytes: int):
    """(fit, excluded) within free_bytes, network/Bluetooth first.

    ESP space is ensured by cleanup first (caller); what still
    does not fit (e.g. SimpleHDA 8MiB on a 97MiB ESP) is excluded
    and its config entry disabled by the caller, never silently
    dropped."""
    def priority(item):
        bundle = item[0]
        if bundle in NETWORK_KEXTS or bundle in BLUETOOTH_KEXTS:
            return 0
        return 1
    fit, excluded, remaining = [], [], free_bytes
    for item in sorted(plan, key=priority):
        if item[3] <= remaining:
            fit.append(item)
            remaining -= item[3]
        else:
            excluded.append(item)
    return fit, excluded


def copy_kext_files(plan) -> list:
    done = []
    for bundle, src, dst, _size in plan:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            # RESTORE_NEWER_KEXTS downgrade repair: replace the
            # older GG copy with Tahoe's (ESP backup is the
            # caller's, taken before applying).
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        done.append(bundle)
    return done


def bluetooth_kext_files_plan(efi_dir: Path, gg_config: dict,
                             tahoe_dir: Path):
    return [item for item in kext_files_plan(efi_dir, gg_config,
                                             tahoe_dir)
            if item[0] in BLUETOOTH_KEXTS]


def copy_bluetooth_kext_files(plan) -> list:
    return copy_kext_files(plan)


# --- IntelCommpage printf quieting ---------------------------------

def quiet_intelcommpage(efi_dir: Path, *, runner=None) -> list:
    """Silence IntelCommpage's per-exec/per-fault printf strings
    in the ESP copy, re-sign ad-hoc, and record provenance.

    The hao-patcher source gates the same lines behind ic_debug=1;
    this covers an already-assembled ESP without a kit rebuild.
    Only the first byte of each format string is zeroed, so the
    __DATA,__ic_table and every hook byte stay identical."""
    exe = (Path(efi_dir) / "OC-GoldenGate" / "Kexts"
           / "IntelCommpage.kext" / "Contents" / "MacOS"
           / "IntelCommpage")
    if not exe.is_file():
        return []
    data = bytearray(exe.read_bytes())
    quieted = []
    for needle in COMMPAGE_HOT_STRINGS:
        at = data.find(needle)
        if at >= 0:
            data[at] = 0
            quieted.append(needle.decode())
    if not quieted:
        return []
    before = hashlib.sha256(exe.read_bytes()).hexdigest()
    exe.write_bytes(bytes(data))
    codesign = shutil.which("codesign")
    signed = False
    if codesign:
        run = runner or (lambda cmd: subprocess.run(
            cmd, capture_output=True))
        proc = run([codesign, "--force", "--sign", "-",
                    str(exe.parent.parent.parent)])
        signed = getattr(proc, "returncode", 1) == 0
    after = hashlib.sha256(exe.read_bytes()).hexdigest()
    prov_path = Path(efi_dir) / "OC-GoldenGate" \
        / "ggpatcher-provenance.json"
    prov = {}
    if prov_path.is_file():
        try:
            prov = json.loads(prov_path.read_text())
        except Exception:
            prov = {}
    prov["intelcommpage_printf_quiet"] = {
        "strings": quieted, "sha256_before": before,
        "sha256_after": after, "adhoc_resigned": signed,
        "note": "per-exec/per-fault printf format strings zeroed; "
                "hao-patcher source gates them behind ic_debug=1",
    }
    prov_path.write_text(json.dumps(prov, indent=1) + "\n")
    return [f"IntelCommpage printf抑制: {len(quieted)}件"
            f" (ad-hoc再署名{'済' if signed else '不可'}、"
            "provenance記録)"]


# --- GG Data side ---------------------------------------------------

def _setup_done(data_root: Path) -> bool:
    if (data_root / "private/var/db/.AppleSetupDone").exists():
        return True
    users = data_root / "Users"
    if users.is_dir():
        return any(p.name not in ("Shared", ".localized")
                   and not p.name.startswith(".")
                   for p in users.iterdir())
    return False


def _host_timezone() -> str | None:
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return None
    marker = "zoneinfo/"
    if marker in target:
        return target.split(marker, 1)[1]
    return None


def _host_names(source_prefs: Path) -> dict:
    try:
        prefs = plistlib.loads(Path(source_prefs).read_bytes())
    except Exception:
        return {}
    system = prefs.get("System", {}).get("System", {})
    return {k: system[k] for k in
            ("ComputerName", "HostName", "LocalHostName")
            if system.get(k)}


# One-shot first-boot Bluetooth retry (macOS27-HacktinMac
# issue 21 workaround, verified live there): if the first
# bluetoothd HCI init misses and sets
# bluetoothExternalDongleFailed=%01, clear it and kickstart
# bluetoothd once, instead of looping on the placeholder
# chipset until reboot. Bounded: polls for ~2 minutes, acts
# at most once, exits either way. Installed only while
# services are enabled; bluetoothd itself stays enabled.
BT_RETRY_LABEL = "local.ggpatcher.bluetooth-retry"
BT_RETRY_SCRIPT = (
    "for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 "
    "19 20 21 22 23 24; do sleep 5; "
    "v=$(/usr/sbin/nvram bluetoothExternalDongleFailed "
    "2>/dev/null); case \"$v\" in *%01*) "
    "/usr/sbin/nvram bluetoothExternalDongleFailed=%00; "
    "/bin/launchctl kickstart -k system/com.apple.bluetoothd; "
    "exit 0;; esac; done")


def _bt_retry_plist() -> bytes:
    return plistlib.dumps({
        "Label": BT_RETRY_LABEL,
        "ProgramArguments": ["/bin/sh", "-c", BT_RETRY_SCRIPT],
        "RunAtLoad": True,
        "LaunchOnlyOnce": True,
    })


def _bt_retry_path(data_root: Path) -> Path:
    return Path(data_root) / "Library/LaunchDaemons" \
        / f"{BT_RETRY_LABEL}.plist"


def data_side_plan(data_root: Path, *, minimal: bool = True,
                   services: bool = True,
                   exclude_volume_uuids=(),
                   timezone: str = None,
                   host_prefs: Path = None,
                   spotlight_reset: bool = True) -> list:
    """Human-readable GG Data changes (no values printed)."""
    data_root = Path(data_root)
    changes = []
    _p, _c, _n, disabled = disabled_plist_plan(
        data_root, minimal=minimal, services=services)
    changes += disabled
    if not minimal:
        return changes
    if not _setup_done(data_root):
        disabled_daemon = data_root / "Library/LaunchDaemons" \
            / "local.hao.skip-hello.plist.ggpatcher-disabled"
        if disabled_daemon.is_file():
            changes.append(
                "skip-hello復元 (ユーザ未作成: Metal必須の"
                "hello画面でSetup Assistantが止まる対策)")
        if not (data_root / "private/tmp/.skipHello").exists():
            changes.append(
                ".skipHello作成 (言語選択を非Metal表示へ)")
    if services:
        retry = _bt_retry_path(data_root)
        if not retry.is_file() \
                or retry.read_bytes() != _bt_retry_plist():
            changes.append(
                "bluetooth-retry daemon設置 (初回HCI失敗で"
                "dongle-failedが立ったら1回だけ解除+"
                "bluetoothd再起動、bluetoothdは有効維持)")
    if spotlight_reset and (data_root / ".Spotlight-V100").exists():
        changes.append(
            "Spotlight索引リセット (GG Data .Spotlight-V100削除、"
            "mds/searchpartydは有効維持)")
    fstab = data_root / "private/etc/fstab"
    current = fstab.read_text(errors="replace") \
        if fstab.is_file() else ""
    for uuid in exclude_volume_uuids:
        if uuid and uuid not in current:
            changes.append(
                "TahoeボリュームをGGからnoauto化 (fstab、"
                "GG側Spotlight索引対象外・Tahoe側無影響)")
            break
    tz = timezone or _host_timezone()
    localtime = data_root / "private/etc/localtime"
    if tz:
        want = f"/var/db/timezone/zoneinfo/{tz}"
        have = os.readlink(localtime) \
            if localtime.is_symlink() else None
        if have != want:
            changes.append(f"タイムゾーンをTahoeへ同一化 ({tz})")
    prefs_path = host_prefs or Path(
        "/Library/Preferences/SystemConfiguration/preferences.plist")
    names = _host_names(prefs_path)
    gg_prefs_path = data_root / "Library/Preferences" \
        / "SystemConfiguration" / "preferences.plist"
    gg_names = _host_names(gg_prefs_path)
    if names and any(gg_names.get(k) != v for k, v in names.items()):
        changes.append(
            "ホスト名をTahoeへ同一化 (digest-service/bluetoothd"
            "ループ対策、値は非表示)")
    if (data_root / "Library/Preferences"
            / "com.apple.Bluetooth.plist").exists():
        changes.append("古いBluetooth設定を退避 (bluetoothd対策)")
    return changes


def apply_data_side(data_root: Path, *, minimal: bool = True,
                    oclp_wifi_bt: bool = False,
                    services: bool = True,
                    exclude_volume_uuids=(),
                    timezone: str = None,
                    host_prefs: Path = None,
                    spotlight_reset: bool = True) -> list:
    """Apply data_side_plan. Needs root on a real GG Data volume;
    the caller runs it under the one admin password."""
    data_root = Path(data_root)
    changes = []
    _path, disabled = write_disabled_plist(
        data_root, minimal=minimal, oclp_wifi_bt=oclp_wifi_bt,
        services=services)
    changes += disabled
    if not minimal:
        return changes
    if not _setup_done(data_root):
        daemon = data_root / "Library/LaunchDaemons" \
            / "local.hao.skip-hello.plist"
        disabled_daemon = daemon.with_name(
            "local.hao.skip-hello.plist.ggpatcher-disabled")
        if disabled_daemon.is_file() and not daemon.is_file():
            disabled_daemon.rename(daemon)
            changes.append("skip-hello復元 (ユーザ未作成)")
        skip = data_root / "private/tmp/.skipHello"
        if not skip.exists():
            skip.parent.mkdir(parents=True, exist_ok=True)
            skip.write_bytes(b"")
            changes.append(".skipHello作成")
    if services:
        retry = _bt_retry_path(data_root)
        if not retry.is_file() \
                or retry.read_bytes() != _bt_retry_plist():
            retry.parent.mkdir(parents=True, exist_ok=True)
            retry.write_bytes(_bt_retry_plist())
            changes.append(
                "bluetooth-retry daemon設置 "
                "(dongle-failed解除+bluetoothd再起動を1回だけ)")
    if spotlight_reset:
        index = data_root / ".Spotlight-V100"
        if index.exists():
            try:
                shutil.rmtree(index)
            except OSError:
                # The running system's mds holds the store open /
                # recreates files under it. mdutil -E erases the
                # index through mds itself (root), then removal
                # succeeds; indexing stays enabled for GG boot.
                mdutil = shutil.which("mdutil")
                if mdutil:
                    subprocess.run(
                        [mdutil, "-E", str(data_root)],
                        capture_output=True)
                shutil.rmtree(index, ignore_errors=True)
            changes.append("Spotlight索引リセット (GG Data)")
    uuids = [u for u in exclude_volume_uuids if u]
    if uuids:
        fstab = data_root / "private/etc/fstab"
        current = fstab.read_text(errors="replace") \
            if fstab.is_file() else ""
        lines = [f"UUID={u} none apfs rw,noauto "
                 "# ggpatcher: Tahoe volume, not indexed by GG"
                 for u in uuids if u not in current]
        if lines:
            fstab.parent.mkdir(parents=True, exist_ok=True)
            with fstab.open("a") as fh:
                if current and not current.endswith("\n"):
                    fh.write("\n")
                fh.write("\n".join(lines) + "\n")
            changes.append(
                f"fstab noauto追加: Tahoeボリューム{len(lines)}件")
    tz = timezone or _host_timezone()
    if tz:
        localtime = data_root / "private/etc/localtime"
        want = f"/var/db/timezone/zoneinfo/{tz}"
        have = os.readlink(localtime) \
            if localtime.is_symlink() else None
        if have != want:
            localtime.parent.mkdir(parents=True, exist_ok=True)
            if localtime.is_symlink() or localtime.exists():
                localtime.unlink()
            localtime.symlink_to(want)
            changes.append(f"タイムゾーン同一化 ({tz})")
    prefs_path = host_prefs or Path(
        "/Library/Preferences/SystemConfiguration/preferences.plist")
    names = _host_names(prefs_path)
    if names:
        gg_prefs_path = data_root / "Library/Preferences" \
            / "SystemConfiguration" / "preferences.plist"
        prefs = {}
        if gg_prefs_path.is_file():
            try:
                prefs = plistlib.loads(gg_prefs_path.read_bytes())
            except Exception:
                prefs = {}
        system = prefs.setdefault("System", {}).setdefault(
            "System", {})
        if any(system.get(k) != v for k, v in names.items()):
            system.update(names)
            gg_prefs_path.parent.mkdir(parents=True, exist_ok=True)
            gg_prefs_path.write_bytes(plistlib.dumps(prefs))
            changes.append("ホスト名同一化 (値は非表示)")
    bt_prefs = data_root / "Library/Preferences" \
        / "com.apple.Bluetooth.plist"
    if bt_prefs.exists():
        bt_prefs.rename(bt_prefs.with_name(
            "com.apple.Bluetooth.plist.ggpatcher-backup"))
        changes.append("古いBluetooth設定を退避")
    return changes
