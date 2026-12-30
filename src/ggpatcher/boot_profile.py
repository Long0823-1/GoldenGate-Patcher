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
- ``-igfxvesa`` forced the VESA framebuffer although the GG
  system ships AppleIntelKBLGraphicsFramebuffer for the UHD 620:
  removed, WhateverGreen + the KBL framebuffer drive the panel.
- ``amfi_force_policy=8`` (hao's dyld policy hardening) kills
  Chrome's renderer and is not needed for first boot: removed.
  boot-args are Tahoe's plus hao's required set
  (-lilubetaall, amfi_get_out_of_my_way=1, auxKCAtBoot=false,
  -crypt_force_avx when CryptexFixup is loaded) plus -v for the
  first boot (user standard; the printf flood that made -v
  unusable is silenced below).
- Network kexts were all off: ForbiddenItlwm/itlwm and
  RealtekRTL8111 are enabled (files copied from Tahoe's tree by
  the caller when missing, ESP space ensured automatically).
  OCLP Wi-Fi/Bluetooth patches stay selectable, default off
  (user decision); AirportBrcmFixup is the only OCLP marker.
- bluetoothd/searchpartyd/mds stay ENABLED (user decision):
  disabled.plist entries are removed and the Tahoe Bluetooth
  kext stack is enabled so bluetoothd has hardware.
- Console printf flood: the kernel prints "Data/Stack execution
  not permitted" on every NX fault (hao's design) and
  IntelCommpage printed on every exec. A Kernel.Patch silences
  the NX format string (unique in the BootKC, measured) and the
  hot IntelCommpage format strings are quieted in place with a
  provenance record (hao-patcher source gates them behind
  ic_debug=1 for future rebuilds).
- Data side (apply_data_side): skip-hello daemon disabled while
  no user exists (it can stop Setup Assistant progressing),
  Spotlight index reset on the GG Data volume, Tahoe volumes
  excluded from GG by fstab noauto entries (GG-side only; Tahoe
  Spotlight untouched), timezone and hostnames inherited from
  Tahoe (the GG defaults US/Pacific and a generic hostname feed
  the bluetoothd/Kerberos digest-service loops), stale Bluetooth
  preferences dropped.

Everything is reversible: ``minimal=False`` removes -v and the
NX patch; identity/quirks/boot-args merging from Tahoe is kept
(it is the standard GG generation), kext enablement otherwise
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

# Tahoe-proven kexts an earlier profile disabled before first GUI
# arrival; they are re-enabled to match Tahoe.
NONESSENTIAL_KEXTS = {
    "AppleALC.kext", "SimpleHDA.kext", "BrightnessKeys.kext",
    "VPXFixup.kext", "YogaSMC.kext",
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

# hao's required boot-args on top of Tahoe's (amfi_force_policy
# deliberately absent: removed 2026-12-30, see module docstring).
HAO_BOOT_ARGS = ("-lilubetaall", "amfi_get_out_of_my_way=1",
                 "auxKCAtBoot=false")
REMOVED_BOOT_ARG_PREFIXES = ("amfi_force_policy=",)
REMOVED_BOOT_ARGS = ("-igfxvesa",)

NX_PATCH_COMMENT = ("hao: silence Data/Stack execution printf "
                    "(NX flood)")
NX_FIND = b"Data/Stack execution not permitted"
NX_REPLACE = b"\x00ata/Stack execution not permitted"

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
                      verbose, report) -> list:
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
        if verbose and "-v" not in args:
            args.append("-v")
            report.changes.append(
                "boot-args: -v 追加 (初回verbose標準、"
                "printf洪水は抑制済み)")
        if bt_on and "-btleadv" not in args and any(
                e.get("BundlePath", "").rsplit("/", 1)[-1]
                == "BTLEAdvFixup.kext"
                for e in new.get("Kernel", {}).get("Add", [])):
            args.append("-btleadv")
            report.changes.append(
                "boot-args: -btleadv 追加 (Bluetooth on)")
        if not bt_on and "-btleadv" in args:
            args.remove("-btleadv")
            report.changes.append(
                "boot-args: -btleadv 除去 (Bluetooth off)")
    elif "-v" in args and not verbose:
        args.remove("-v")
        report.changes.append("boot-args: -v 除去")
    return args


def _nx_patch_entry() -> dict:
    return {
        "Arch": "x86_64", "Base": "", "Comment": NX_PATCH_COMMENT,
        "Count": 1, "Enabled": True, "Find": NX_FIND,
        "Identifier": "kernel", "Limit": 0, "Mask": b"",
        "MaxKernel": "27.99.99", "MinKernel": "27.0.0",
        "Replace": NX_REPLACE, "ReplaceMask": b"", "Skip": 0,
    }


def apply_boot_profile(config: dict, tahoe_config: dict = None, *,
                       minimal: bool = True,
                       oclp_wifi_bt: bool = False,
                       services: bool = True,
                       verbose: bool = True):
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
            if base in BLUETOOTH_KEXTS:
                want, kind = bt_on, "Bluetooth (Tahoe構成流用)"
            elif base in OCLP_KEXTS:
                want, kind = oclp_wifi_bt, "OCLP Wi-Fi/Bluetooth"
            elif base in NETWORK_KEXTS:
                want, kind = True, "ネットワーク (Tahoe構成流用)"
            elif base in NONESSENTIAL_KEXTS:
                want = True if tahoe_enabled is None \
                    else base in tahoe_enabled
                kind = "Tahoe実証kext"
            if want is not None and bool(entry.get("Enabled")) != want:
                entry["Enabled"] = want
                report.changes.append(
                    f"kext {'有効化' if want else '無効化'}: "
                    f"{bundle} ({kind})")
        patches = new.setdefault("Kernel", {}).setdefault("Patch", [])
        if not any(p.get("Comment") == NX_PATCH_COMMENT
                   for p in patches if isinstance(p, dict)):
            patches.append(_nx_patch_entry())
            report.changes.append(
                "Kernel.Patch追加: Data/Stack execution printf抑制 "
                "(NX洪水対策、Darwin 27限定)")
    else:
        patches = new.get("Kernel", {}).get("Patch", [])
        kept = [p for p in patches
                if not (isinstance(p, dict)
                        and p.get("Comment") == NX_PATCH_COMMENT)]
        if len(kept) != len(patches):
            new["Kernel"]["Patch"] = kept
            report.changes.append(
                "Kernel.Patch除去: NX printf抑制")
    args = _merged_boot_args(new, tahoe_config, minimal=minimal,
                             bt_on=bt_on, verbose=verbose,
                             report=report)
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


def kext_files_plan(efi_dir: Path, gg_config: dict,
                    tahoe_dir: Path):
    """Enabled top-level kext entries whose files are missing from
    OC-GoldenGate/Kexts but present in Tahoe's tree.
    Returns [(bundle, src, dst, size_bytes)]."""
    out = []
    gg_kexts = Path(efi_dir) / "OC-GoldenGate" / "Kexts"
    for entry in gg_config.get("Kernel", {}).get("Add", []):
        bundle = entry.get("BundlePath", "")
        if "/" in bundle or not entry.get("Enabled"):
            continue
        dst = gg_kexts / bundle
        src = Path(tahoe_dir) / "Kexts" / bundle
        if not dst.exists() and src.is_dir():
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
        daemon = data_root / "Library/LaunchDaemons" \
            / "local.hao.skip-hello.plist"
        if daemon.is_file():
            changes.append(
                "skip-hello無効化 (ユーザ未作成: Setup Assistantを"
                "止めない)")
        if (data_root / "private/tmp/.skipHello").exists():
            changes.append(".skipHello除去")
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
        if daemon.is_file():
            daemon.rename(daemon.with_name(
                "local.hao.skip-hello.plist.ggpatcher-disabled"))
            changes.append("skip-hello無効化 (ユーザ未作成)")
        skip = data_root / "private/tmp/.skipHello"
        if skip.exists():
            skip.unlink()
            changes.append(".skipHello除去")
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
