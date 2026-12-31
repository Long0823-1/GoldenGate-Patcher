"""Merge Golden Gate entries into the existing OpenCore config.plist.

The existing ESP already boots Tahoe on this machine; it must keep doing
so. So this never regenerates an EFI (that is what OpCore-Simplify does,
and it is a reference for hardware detection / property values only).
Instead it merges, preserving every existing entry:

- Golden Gate kexts are added with MinKernel=27.0.0 so Tahoe (Darwin 25)
  never loads them; adding twice is a no-op (idempotent).
- The AppleIntelCPUPowerManagement pair is disabled and
  DummyPowerManagement is turned on under Kernel.Emulate, where
  OpenCore reads it (the LSM fixups: AICPM stalls the Darwin 27
  boot, DummyPowerManagement boots cleanly). An entry under
  Kernel.Quirks is inert -- OpenCore never reads it there -- so a
  misplaced one (written by earlier versions of this merge, and
  found on the real OC-GoldenGate config 2026-12-30) is removed.
- GPU device properties are set per family, but an existing
  AAPL,ig-platform-id is never overwritten: the value that already
  drives Tahoe's display is the correct one for this machine.

A backup of the config (and, when asked, the whole EFI tree) is taken
before any merge is written.

Two modes (options.config_mode):
- "separate" (recommended): Golden Gate gets its own OpenCore tree
  at EFI/OC-GoldenGate/ with a dedicated config. No MinKernel gating
  is needed there, and Tahoe's boot path cannot be broken by a
  Golden Gate kext. The boot entry is rEFInd, not OpenCore chainload:
  OpenCore starting OpenCore fails on real hardware with "Nested
  ReRun not supported" / StartImage "Already started", and a distinct
  InstanceIdentifier does not avoid it (IdeaPad 320, 2026-12-30).
  Putting rEFInd only at EFI/BOOT/BOOTx64.efi is not enough either:
  the firmware boot entry points straight at \\EFI\\OC\\OpenCore.efi,
  so Tahoe's OpenCore starts directly and rEFInd never appears
  (IdeaPad 320, 2026-12-30). So the layout is a shim at the path the
  firmware already uses: Tahoe's whole EFI/OC tree is renamed to
  EFI/OC-Tahoe (contents untouched), EFI/OC/OpenCore.efi becomes
  rEFInd 0.14.2 (fetched from the official SourceForge release at
  install time, SHA256-verified before any ESP write) with
  EFI/OC/refind.conf offering "macOS Tahoe"
  (/EFI/OC-Tahoe/OpenCore.efi, the default) and "Golden Gate"
  (/EFI/OC-GoldenGate/OpenCore.efi), timeout 5, scanfor manual.
  EFI/BOOT/BOOTx64.efi is rEFInd too (the original kept beside it
  as BOOTx64-OpenCore.efi so the entry can be restored), with
  EFI/BOOT/refind.conf and EFI/refind/ carrying the same menu.
  Restore removes the EFI/OC shim, renames OC-Tahoe back to OC and
  puts the kept BOOTx64-OpenCore.efi back. Tahoe's config gets no
  chainload entry -- an existing one (and its BlessOverride) is
  removed -- and its LauncherOption stays disabled so Tahoe's
  OpenCore cannot overwrite the rEFInd entry on boot. An unexpected
  layout (a real OpenCore at both EFI/OC and EFI/OC-Tahoe, a shim
  with no Tahoe tree, ...) is refused before any write.
- "merge": the merge_config path above, one config for both systems,
  Golden Gate kexts gated by MinKernel=27.0.0.

Either way NVRAM variables (boot-args, csr-active-config) are shared
between the two systems -- they live in firmware, not in config.plist --
and the SMBIOS identity must stay identical, or iServices and the
volume ownership see two different Macs.

Standard behaviour (user, 2026-12-30), separate mode:
- Picker narrowing: each OpenCore shows only its own system. Both
  configs get HideAuxiliary, a distinct InstanceIdentifier
  (Tahoe / GoldenGate) and an APFS-only ScanPolicy (device bits the
  Tahoe config already allowed are kept, so a USB Tahoe still scans);
  custom Entries are cleared on the Golden Gate side and made
  auxiliary on the Tahoe side. The other system itself (and its
  Recovery) is hidden even in extended (spacebar) mode by
  .contentVisibility files targeted at the other instance
  ("<InstanceIdentifier>:Disabled", OpenCore 0.9.4+) in each
  system's Preboot/Recovery volumes, applied after assembly.
- First install boots Golden Gate verbose (-v in its config's
  NVRAM boot-args, forced via the Delete list) so a first-boot
  stall/panic is visible; the GUI option (default on) turns it off
  after a confirmed boot. NVRAM is shared, so Tahoe may also boot
  verbose once until its own config rewrites boot-args.
- The Golden Gate OpenCore is Tahoe's configuration (kexts, ACPI,
  drivers, settings, SMBIOS) with only the Golden Gate diffs on
  top (HaoExec, DummyPowerManagement under Kernel.Emulate, AICPM
  disabled, picker/verbose above). When the ESP cannot hold the
  whole slim tree, files are kept by priority -- essential >
  GPU/input > audio > Wi-Fi/Bluetooth > other -- the rest are
  excluded (entries disabled) and reported, never silently.
- ESP space is ensured automatically when needed: OpenCore logs,
  macOS junk, unreferenced Golden Gate tree files and old config
  backups (newest kept) are enumerated first and deleted only as
  far as the shortfall requires. Nothing Tahoe needs to boot is
  ever a cleanup candidate.
"""
from __future__ import annotations

import copy
import hashlib
import re
import io
import plistlib
import shutil
import subprocess
import urllib.request
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .oc_config import BOOT_ARGS_GUID, write_plist_if_differs

MIN_KERNEL = "27.0.0"   # Darwin 27 = Golden Gate; Tahoe is Darwin 25


def _diskutil_info(device: str, runner) -> dict:
    try:
        proc = runner(["diskutil", "info", "-plist", device])
    except OSError:
        return {}
    if proc.returncode != 0:
        return {}
    try:
        return plistlib.loads(proc.stdout)
    except Exception:
        return {}


@contextmanager
def borrow_esp_mount(device: str, runner=None):
    """Yield the ESP mount point, borrowing an existing mount.

    User rule (2026-12-30, after mount_msdos "Resource busy" failed
    the real assembly because the ESP was already mounted at
    /Volumes/EFI): if the ESP is already mounted, use that mount
    point and leave it mounted; if it is not mounted, mount it
    ourselves and unmount it ourselves when done. Automatic either
    way -- the caller never asks the user to mount anything.

    Yields "" when the ESP cannot be mounted/read; the caller
    decides whether that is a refusal or a degraded report.
    """
    if runner is None:
        def runner(cmd):
            return subprocess.run(cmd, capture_output=True)
    info = _diskutil_info(device, runner)
    mount_point = info.get("MountPoint", "") or ""
    owned = False
    if not mount_point:
        try:
            proc = runner(["diskutil", "mount", device])
        except OSError:
            proc = None
        if proc is not None and proc.returncode == 0:
            info = _diskutil_info(device, runner)
            mount_point = info.get("MountPoint", "") or ""
            owned = bool(mount_point)
    try:
        yield mount_point
    finally:
        if owned:
            try:
                runner(["diskutil", "unmount", device])
            except OSError:
                pass


# Same borrowing rule for Preboot/Recovery volumes (picker stage).
borrow_volume_mount = borrow_esp_mount

# Kexts Golden Gate needs injected by OpenCore. Bundle paths are relative
# to the OpenCore tree's Kexts/, as in the hao generic ESP.
GG_KEXTS = (
    "HaoExec.kext",
    "VirtualSMC.kext",
)

AICPM_BUNDLES = (
    "AppleIntelCPUPowerManagement.kext",
    "AppleIntelCPUPowerManagementClient.kext",
)

# Never copied to / enabled on the Golden Gate side, by default
# (user decision 2026-12-30): VPXFixup is Tahoe's Apple Music
# DRM fix; GG does not get it even when Tahoe enables it.
GG_EXCLUDED_BUNDLES = ("VPXFixup.kext",)

# Intel iGPU properties per family. AAPL,ig-platform-id values follow
# OpCore-Simplify's Scripts/config_prodigy.py (laptop defaults):
#   Kaby Lake laptop 00001B59, UHD 620 (5917) 00001659
#   Coffee/Comet Lake laptop 0900A53E, UHD 620/630 (3EA0/3E9B) 00009B3E,
#   headless desktop 0300913E
# Stored little-endian as bytes, exactly as OpenCore expects them.
IGPU_PATH = "PciRoot(0x0)/Pci(0x2,0x0)"
IG_PLATFORM_ID = {
    "intel-ivb": bytes.fromhex("03006601"),
    "intel-skl": bytes.fromhex("00001619"),
    "intel-kbl": bytes.fromhex("00001B59"),
    "intel-cfl": bytes.fromhex("00009B3E"),
}
# Per-device overrides where the family default is wrong for the part.
IG_PLATFORM_ID_BY_DEVICE = {
    0x5916: bytes.fromhex("00001659"),   # UHD 620 (IdeaPad 320 measured)
    0x5917: bytes.fromhex("00001659"),   # UHD 620 (Kaby Lake-R laptop)
    0x3EA5: bytes.fromhex("0900A53E"),   # Iris Plus 655
}
FRAMEBUFFER_PATCHES = {
    "framebuffer-patch-enable": bytes.fromhex("01000000"),
    "framebuffer-stolenmem": bytes.fromhex("00003001"),
    "framebuffer-fbmem": bytes.fromhex("00009000"),
}

# --- standard picker / verbose / priority behaviour --------------------
# User standard (2026-12-30): each OpenCore picker shows only its own
# system, the first Golden Gate boot is verbose, the Golden Gate tree
# is Tahoe's configuration plus the Golden Gate diffs, and ESP space
# is ensured automatically (cleanup, then priority trimming).
TAHOE_INSTANCE_ID = "Tahoe"
GG_INSTANCE_ID = "GoldenGate"

# Misc>Security>ScanPolicy bits (OpenCore Configuration.pdf).
SCAN_FS_LOCK = 0x00000001
SCAN_DEVICE_LOCK = 0x00000002
SCAN_ALLOW_FS_APFS = 0x00000100
SCAN_ALLOW_FS_HFS = 0x00000200
SCAN_ALLOW_FS_ESP = 0x00000400
SCAN_ALLOW_FS_NTFS = 0x00000800
SCAN_ALLOW_FS_EXT = 0x00001000
SCAN_DEVICE_BITS = (0x00010000 | 0x00020000 | 0x00040000 | 0x00080000
                    | 0x00100000 | 0x00200000 | 0x00400000 | 0x00800000
                    | 0x01000000)   # SATA/SASEX/SCSI/NVMe/ATAPI/USB/FW/SD/PCI
# OpenCore's default policy: APFS on internal devices only. No ESP /
# HFS / NTFS / EXT scanning, so Windows, other EFIs and HFS recovery
# never reach the picker; APFS Recovery stays auxiliary
# (HideAuxiliary) and the other system's entries are removed by
# .contentVisibility (below), including in extended/spacebar mode.
SCAN_POLICY_DEFAULT = (SCAN_FS_LOCK | SCAN_DEVICE_LOCK
                       | SCAN_ALLOW_FS_APFS | 0x00010000 | 0x00020000
                       | 0x00040000 | 0x00080000 | 0x01000000)


def picker_scan_policy(existing) -> int:
    """APFS-only ScanPolicy, keeping device types Tahoe already scans.

    A Tahoe config that allowed USB (ScanPolicy 0 = everything, or
    the USB device bit) keeps scanning its own disk; only the file
    system side is narrowed to APFS. A missing/zero policy becomes
    OpenCore's internal-APFS default.
    """
    try:
        policy = int(existing or 0)
    except (TypeError, ValueError):
        policy = 0
    if not policy:
        return SCAN_POLICY_DEFAULT
    policy |= SCAN_FS_LOCK | SCAN_DEVICE_LOCK | SCAN_ALLOW_FS_APFS
    policy &= ~(SCAN_ALLOW_FS_HFS | SCAN_ALLOW_FS_ESP
                | SCAN_ALLOW_FS_NTFS | SCAN_ALLOW_FS_EXT)
    if not policy & SCAN_DEVICE_BITS:
        policy |= SCAN_POLICY_DEFAULT & SCAN_DEVICE_BITS
    return policy


def read_nvram_boot_args(runner=None):
    """Current NVRAM boot-args, "" when unset, None when unreadable.

    Only used to avoid losing flags (amfi_get_out_of_my_way=1, ...)
    when the Golden Gate config forces its own boot-args through the
    NVRAM Delete list. Never writes NVRAM.
    """
    if runner is None:
        def runner(cmd):
            return subprocess.run(cmd, capture_output=True, text=True)
    try:
        proc = runner(["nvram", "boot-args"])
    except OSError:
        return None
    if proc.returncode != 0:
        err = (proc.stderr or "") + (proc.stdout or "")
        return "" if "Error getting variable" in err else None
    text = (proc.stdout or "").strip()
    if text.startswith("boot-args"):
        text = text[len("boot-args"):].strip()
    return text


def _boot_arg_tokens(value) -> list[str]:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return str(value or "").split()


def set_verbose_boot(config: dict, enabled: bool,
                     nvram_boot_args=None) -> list[str]:
    """Force/remove -v in this config's NVRAM boot-args, in place.

    The Golden Gate config carries boot-args in NVRAM>Add plus the
    Delete list, so its OpenCore rewrites the shared NVRAM variable
    on every Golden Gate boot: -v while verbose is on, the same
    flags without -v once the user turns it off after a confirmed
    boot. Other flags are preserved from the config, or from the
    measured NVRAM value when the config has none. When neither is
    known, "-v" is only added (no Delete), so unknown NVRAM flags
    are never wiped -- at the price that an existing NVRAM value
    without -v then wins and verbose may not take effect.
    Returns human-readable changes/warnings.
    """
    notes = []
    nvram = config.setdefault("NVRAM", {})
    add = nvram.setdefault("Add", {}).setdefault(BOOT_ARGS_GUID, {})
    if "boot-args" in add:
        tokens = _boot_arg_tokens(add["boot-args"])
        known = True
    elif nvram_boot_args is not None:
        tokens = _boot_arg_tokens(nvram_boot_args)
        known = True
    else:
        tokens, known = [], False
    had = "-v" in tokens
    if enabled and not had:
        tokens.append("-v")
    # Panic capture while verbose (measured 2026-12-30: a GG
    # kernel panic before launchd left no log anywhere).
    # keepsyms=1 keeps symbols in the panic text. debug=0x100
    # is deliberately NOT used: it stops on the panic screen
    # and suppresses the NVRAM panic-info save that ApplePanic
    # / DumpPanic recover on the next boot, so the file log
    # never materialises (measured: panic capture applied,
    # still no log in ESP/Data/NVRAM). Strip it if a previous
    # version added it. Removed together with -v after a
    # confirmed boot.
    if enabled:
        tokens = [t for t in tokens if t != "debug=0x100"]
        if "keepsyms=1" not in tokens:
            tokens.append("keepsyms=1")
    if not enabled:
        tokens = [t for t in tokens
                  if t not in ("-v", "debug=0x100", "keepsyms=1")]
    if not known and not enabled:
        return notes            # nothing of ours to remove; do not wipe
    if "boot-args" in add or known or enabled:
        new = " ".join(tokens)
        if add.get("boot-args") != new:
            add["boot-args"] = new
            notes.append(f"boot-args {'-v追加' if enabled else '-v除去'}"
                         f" ({new or '(空)'})")
    if known:
        delete = nvram.setdefault("Delete", {}).setdefault(
            BOOT_ARGS_GUID, [])
        if "boot-args" not in delete:
            delete.append("boot-args")
            notes.append("NVRAM Deleteにboot-args追加 (GG側で毎回適用)")
    elif enabled:
        notes.append("警告: NVRAM boot-args不明のためDeleteは入れず"
                     "-v追加のみ。既存NVRAM値が優先されverboseが"
                     "効かない場合があります")
    return notes


def verbose_boot_enabled(config: dict) -> bool:
    add = (config.get("NVRAM", {}).get("Add", {})
           .get(BOOT_ARGS_GUID, {}))
    return "-v" in _boot_arg_tokens(add.get("boot-args", ""))


@dataclass
class PickerReport:
    instance_id: str = ""
    scan_policy: int = 0
    changes: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.changes)


def apply_picker_config(config: dict, instance_id: str, *,
                        clear_entries: bool = False,
                        verbose_boot: bool | None = None,
                        nvram_boot_args=None,
                        ) -> tuple[dict, PickerReport]:
    """Standard picker narrowing for one OpenCore config.

    HideAuxiliary (Recovery/tools/system entries behind spacebar),
    a distinct InstanceIdentifier (the .contentVisibility target),
    APFS-only ScanPolicy, LauncherOption disabled (rEFInd owns the
    firmware entry). Golden Gate side (clear_entries): custom
    Entries/BlessOverride/Tools inherited from Tahoe are cleared,
    so nothing but Golden Gate can appear. Tahoe side: the user's
    remaining custom entries are kept but made auxiliary. An
    existing non-empty Tahoe InstanceIdentifier is kept (existing
    .contentVisibility rules may target it); the Golden Gate id is
    always GoldenGate. Input is not mutated.
    """
    merged = copy.deepcopy(config)
    report = PickerReport()
    misc = merged.setdefault("Misc", {})
    boot = misc.setdefault("Boot", {})
    existing_id = str(boot.get("InstanceIdentifier", "") or "")
    if instance_id == TAHOE_INSTANCE_ID and existing_id \
            and existing_id != GG_INSTANCE_ID:
        report.instance_id = existing_id
    else:
        report.instance_id = instance_id
        if existing_id != instance_id:
            boot["InstanceIdentifier"] = instance_id
            report.changes.append(
                f"InstanceIdentifier={instance_id}")
    if boot.get("HideAuxiliary") is not True:
        boot["HideAuxiliary"] = True
        report.changes.append("HideAuxiliary=true (補助はスペースキー)")
    if boot.get("LauncherOption") != "Disabled":
        boot["LauncherOption"] = "Disabled"
        report.changes.append("LauncherOption=Disabled")
    security = misc.setdefault("Security", {})
    report.scan_policy = picker_scan_policy(security.get("ScanPolicy"))
    if security.get("ScanPolicy") != report.scan_policy:
        security["ScanPolicy"] = report.scan_policy
        report.changes.append(
            f"ScanPolicy={report.scan_policy} (APFSのみ走査)")
    if clear_entries:
        for key in ("Entries", "BlessOverride", "Tools"):
            if misc.get(key):
                misc[key] = []
                report.changes.append(f"Misc>{key}を空に (他OS/補助を出さない)")
            else:
                misc.setdefault(key, [])
        if security.get("AllowSetDefault") is not False:
            security["AllowSetDefault"] = False
            report.changes.append("AllowSetDefault=false")
    else:
        for entry in misc.get("Entries") or []:
            if isinstance(entry, dict) \
                    and entry.get("Auxiliary") is not True:
                entry["Auxiliary"] = True
                report.changes.append(
                    "カスタムEntriesを補助扱いに "
                    f"({entry.get('Name', '?')})")
    if verbose_boot is not None:
        report.changes += set_verbose_boot(
            merged, verbose_boot, nvram_boot_args)
        if clear_entries and verbose_boot:
            # Panic capture on the GG side while verbose: OC
            # debug log to the ESP plus Apple panic logging, so
            # an early kernel panic is diagnosable from Tahoe.
            debug = misc.setdefault("Debug", {})
            for key, value in (("AppleDebug", True),
                               ("ApplePanic", True),
                               ("DisplayLevel", 2147483714),
                               ("Target", 67)):
                if debug.get(key) != value:
                    debug[key] = value
                    report.changes.append(
                        f"Misc>Debug>{key}={value} (panic捕捉)")
            quirks = merged.setdefault("Kernel", {}) \
                .setdefault("Quirks", {})
            if quirks.get("PanicNoKextDump") is not False:
                quirks["PanicNoKextDump"] = False
                report.changes.append(
                    "PanicNoKextDump=false (panic捕捉)")
    return merged, report


# .contentVisibility: "[{Instance-List}:](Disabled|Auxiliary)"
# (OpenCore 0.9.4+). Targeted at the other instance, the entry is
# excluded entirely -- extended/spacebar mode does not reveal it.
_VISIBILITY_RE = re.compile(
    r"^(?:([A-Za-z0-9_.\-]+(?:,[A-Za-z0-9_.\-]+)*):)?"
    r"(Disabled|Auxiliary|Enabled)$")
_UUID_DIR_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
    r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")


def content_visibility_bytes(instance_id: str) -> bytes:
    return f"{instance_id}:Disabled".encode("ascii")


def merge_content_visibility(existing: bytes | None,
                             instance_id: str) -> bytes:
    """Add instance_id:Disabled, preserving other instances' rules.

    A global rule (no instance list) is replaced by the targeted
    one: a global Disabled would also hide the volume from its own
    OpenCore, which is exactly what the standard must not do.
    Unparseable content raises instead of being overwritten.
    """
    if not existing:
        return content_visibility_bytes(instance_id)
    text = existing.decode("ascii", "strict").strip()
    match = _VISIBILITY_RE.match(text)
    if not match:
        raise ValueError(
            f".contentVisibility の内容を解釈できません: {text!r}")
    ids = match.group(1).split(",") if match.group(1) else []
    if instance_id not in ids:
        ids.append(instance_id)
    return (",".join(ids) + ":Disabled").encode("ascii")


def visibility_targets(volume_dir: Path, kind: str) -> list[Path]:
    """Where .contentVisibility goes in a Preboot/Recovery volume.

    The volume root (survives macOS updates, covers every entry on
    that volume) plus each volume-group UUID directory and its
    boot folder (System/Library/CoreServices for Preboot,
    com.apple.recovery.boot for Recovery), which is where OpenCore
    looks beside boot.efi / the recovery dmg. Empty when the
    directory does not look like that volume at all.
    """
    volume_dir = Path(volume_dir)
    if volume_dir.is_symlink() or not volume_dir.is_dir():
        return []
    targets = []
    groups = []
    for child in sorted(volume_dir.iterdir()):
        # Skip dot dirs (.fseventsd etc.): stat under them can
        # raise PermissionError on a mounted Preboot volume
        # (measured 2026-12-30) and they are never volume groups.
        if child.name.startswith("."):
            continue
        try:
            if child.is_symlink() or not child.is_dir():
                continue
            boot_dir = child / ("System/Library/CoreServices"
                                if kind == "preboot"
                                else "com.apple.recovery.boot")
            if _UUID_DIR_RE.match(child.name) or boot_dir.is_dir():
                groups.append((child, boot_dir))
        except OSError:
            continue
    if not groups:
        return []
    targets.append(volume_dir / ".contentVisibility")
    for child, boot_dir in groups:
        targets.append(child / ".contentVisibility")
        if boot_dir.is_dir() and not boot_dir.is_symlink():
            targets.append(boot_dir / ".contentVisibility")
    return targets


@dataclass
class VisibilityReport:
    written: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def apply_content_visibility(volume_dir: Path, hide_instance_id: str,
                             kind: str) -> VisibilityReport:
    """Hide this volume from hide_instance_id's picker only.

    Written into the *other* system's Preboot/Recovery: Tahoe's
    volumes get GoldenGate:Disabled, Golden Gate's get
    Tahoe:Disabled. Each volume therefore stays visible to its own
    OpenCore and invisible (spacebar included) to the other.
    """
    report = VisibilityReport()
    targets = visibility_targets(volume_dir, kind)
    if not targets:
        report.problems.append(
            f"{volume_dir} が{kind}ボリュームの形をしていないため"
            ".contentVisibilityを書きません")
        return report
    for target in targets:
        if target.is_symlink():
            report.problems.append(f"{target} がリンクのため書きません")
            continue
        try:
            existing = target.read_bytes() if target.is_file() else None
            merged = merge_content_visibility(existing, hide_instance_id)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            report.problems.append(f"{target}: {exc}")
            continue
        if existing != merged:
            target.write_bytes(merged)
            report.written.append(str(target))
    return report


# ESP priority tiers for the Golden Gate tree (user standard):
# essential > GPU/input > audio > Wi-Fi/Bluetooth > other.
TIER_NAMES = ("必須", "GPU/入力", "音声", "Wi-Fi/Bluetooth", "その他")
_ESSENTIAL_KEXTS = {"HaoExec.kext", "VirtualSMC.kext", "Lilu.kext"}
_GPU_INPUT_KEXTS = {
    "WhateverGreen.kext", "NootedRed.kext", "NVMeFix.kext",
    "RestrictEvents.kext", "USBInjectAll.kext", "USBMap.kext",
    "UTBMap.kext", "XHCI-unsupported.kext", "SATA-unsupported.kext",
    "CtlnaAHCIPort.kext", "AppleMCEReporterDisabler.kext",
}
_AUDIO_KEXTS = {
    "AppleALC.kext", "AppleALCU.kext", "VoodooHDA.kext",
    "SimpleHDA.kext", "CodecCommander.kext",
    "IntelMausi.kext", "IntelMausiEthernet.kext",
    "RealtekRTL8111.kext", "AtherosE2200Ethernet.kext",
    "LucyRTL8125Ethernet.kext",
}
_WIFI_BT_KEXTS = {
    "itlwm.kext", "AirportItlwm.kext", "ForbiddenItlwm.kext",
    "AirportBrcmFixup.kext", "BlueToolFixup.kext",
    "IntelBluetoothFirmware.kext", "IntelBluetoothInjector.kext",
    "IntelBTPatcher.kext", "BrcmPatchRAM2.kext", "BrcmPatchRAM3.kext",
    "BrcmFirmwareData.kext", "BrcmBluetoothInjector.kext",
}


def kext_tier(bundle: str) -> int:
    """Priority tier of a kext BundlePath (top bundle decides)."""
    top = str(bundle).split("/")[0]
    if top in _ESSENTIAL_KEXTS or top.startswith("SMC"):
        return 0                    # HaoExec/VirtualSMC(+plugins)/Lilu
    if top in _GPU_INPUT_KEXTS or top.startswith("VoodooI2C") \
            or top.startswith("VoodooPS2") \
            or top in ("VoodooInput.kext", "VoodooGPIO.kext",
                       "VoodooSMBus.kext", "VoodooRMI.kext",
                       "BrightnessKeys.kext"):
        return 1                    # GPU / input / storage
    if top in _AUDIO_KEXTS:
        return 2                    # audio (+ wired LAN)
    if top in _WIFI_BT_KEXTS or "Bluetooth" in top \
            or "Itlwm" in top or "itlwm" in top:
        return 3                    # Wi-Fi / Bluetooth
    return 4


def driver_tier(path: str) -> int:
    name = Path(str(path)).name
    if name in ("OpenRuntime.efi", "OpenCore.efi"):
        return 0
    if name in ("OpenCanopy.efi", "AudioDxe.efi", "OpenHfsPlus.efi",
                "HfsPlus.efi", "ResetNvramEntry.efi",
                "ToggleSipEntry.efi"):
        return 4                    # picker GUI/audio/tools: optional
    return 1


@dataclass
class MergeReport:
    added_kexts: list[str] = field(default_factory=list)
    disabled_kexts: list[str] = field(default_factory=list)
    dummy_power_management: bool = False
    gpu_properties_set: list[str] = field(default_factory=list)
    gpu_properties_kept: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added_kexts or self.disabled_kexts
                    or self.dummy_power_management
                    or self.gpu_properties_set)


def _kext_entry(bundle: str, min_kernel: str = MIN_KERNEL) -> dict:
    name = bundle.removesuffix(".kext")
    return {
        "Arch": "x86_64",
        "BundlePath": bundle,
        "Comment": "Golden Gate (GoldenGate Patcher)",
        "Enabled": True,
        "ExecutablePath": f"Contents/MacOS/{name}",
        "MaxKernel": "",
        "MinKernel": min_kernel,
        "PlistPath": "Contents/Info.plist",
    }


def fix_dummy_power_management(kernel: dict) -> bool:
    """Put DummyPowerManagement where OpenCore reads it.

    OpenCore reads it from Kernel.Emulate, not Kernel.Quirks
    (hao-patcher 4ab75acd records the reason as
    kernel-emulate:DummyPowerManagement; the Quirks entry earlier
    versions of merge_config wrote was inert, found on the real
    OC-GoldenGate config 2026-12-30). Set it where it takes
    effect, keeping any Cpuid1Data/Cpuid1Mask already in Emulate,
    and drop the misplaced Quirks entry so the config does not
    claim a setting OpenCore ignores. Mutates kernel in place;
    returns True when anything changed.
    """
    changed = False
    emulate = kernel.setdefault("Emulate", {})
    if not isinstance(emulate, dict):
        emulate = kernel["Emulate"] = {}
    if emulate.get("DummyPowerManagement") is not True:
        emulate["DummyPowerManagement"] = True
        changed = True
    quirks = kernel.get("Quirks")
    if isinstance(quirks, dict) and "DummyPowerManagement" in quirks:
        del quirks["DummyPowerManagement"]
        changed = True
    return changed


def merge_config(config: dict, gpu_family: str = "generic-software",
                 gpu_device_id: int | None = None,
                 kexts: tuple[str, ...] = GG_KEXTS,
                 min_kernel: str = MIN_KERNEL) -> tuple[dict, MergeReport]:
    """Return (merged config, report). The input dict is not mutated."""
    merged = copy.deepcopy(config)
    report = MergeReport()

    kernel = merged.setdefault("Kernel", {})
    add = kernel.setdefault("Add", [])
    existing = {e.get("BundlePath") for e in add if isinstance(e, dict)}

    for bundle in kexts:
        if bundle in existing:
            continue
        add.append(_kext_entry(bundle, min_kernel))
        report.added_kexts.append(bundle)

    for entry in add:
        if not isinstance(entry, dict):
            continue
        bundle = str(entry.get("BundlePath", ""))
        if any(bundle.endswith(a) for a in AICPM_BUNDLES) \
                and entry.get("Enabled", True):
            entry["Enabled"] = False
            report.disabled_kexts.append(bundle)

    # Both modes: separate mode clones through here, merge mode
    # shares Tahoe's config (whose AICPM pair this merge disables
    # either way).
    if fix_dummy_power_management(kernel):
        report.dummy_power_management = True

    if gpu_family in IG_PLATFORM_ID:
        props = merged.setdefault("DeviceProperties", {}) \
                      .setdefault("Add", {}) \
                      .setdefault(IGPU_PATH, {})
        wanted = dict(FRAMEBUFFER_PATCHES)
        wanted["AAPL,ig-platform-id"] = IG_PLATFORM_ID_BY_DEVICE.get(
            gpu_device_id, IG_PLATFORM_ID[gpu_family])
        for key, value in wanted.items():
            if key in props:
                # Tahoe already boots with this value; do not touch it.
                report.gpu_properties_kept.append(key)
            else:
                props[key] = value
                report.gpu_properties_set.append(key)

    return merged, report


def backup_esp(esp_dir: Path, stamp: str | None = None) -> Path:
    """Copy the whole EFI tree beside itself; returns the backup path.

    Refuses to overwrite an existing backup: each merge gets its own.
    """
    esp_dir = Path(esp_dir)
    # Tahoe's config lives at OC/ before the rEFInd shim layout and
    # at OC-Tahoe/ after it (EFI/OC is then only the rEFInd shim).
    if not any((esp_dir / rel).is_file() for rel in (
            f"{SHIM_OC_DIR}/config.plist",
            f"{TAHOE_OC_DIR}/config.plist",
            f"EFI/{SHIM_OC_DIR}/config.plist",
            f"EFI/{TAHOE_OC_DIR}/config.plist")):
        raise FileNotFoundError(f"no OpenCore config under {esp_dir}")
    explicit = stamp is not None
    stamp = stamp or datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = esp_dir.with_name(f"{esp_dir.name}.bak-{stamp}")
    if backup.exists() and explicit:
        raise FileExistsError(f"backup already exists: {backup}")
    n = 2
    while backup.exists():       # same-second re-run: never overwrite
        backup = esp_dir.with_name(f"{esp_dir.name}.bak-{stamp}-{n}")
        n += 1
    shutil.copytree(esp_dir, backup)
    return backup


def merge_config_file(config_path: Path, gpu_family: str = "generic-software",
                      gpu_device_id: int | None = None,
                      backup: bool = True) -> MergeReport:
    """Back up, merge and rewrite one config.plist in place."""
    config_path = Path(config_path)
    config = plistlib.loads(config_path.read_bytes())
    merged, report = merge_config(config, gpu_family, gpu_device_id)
    if not report.changed:
        return report
    if backup:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(config_path,
                     config_path.with_name(f"config.plist.bak-{stamp}"))
    write_plist_if_differs(config_path, merged)
    return report


# --- separate mode -----------------------------------------------------

GG_OC_DIR = "OC-GoldenGate"
# Separate mode after the rEFInd entry is installed: Tahoe's real
# OpenCore tree is EFI/OC-Tahoe and EFI/OC is only the rEFInd shim
# (the firmware boot entry points at \EFI\OC\OpenCore.efi, so that
# path itself has to be rEFInd -- see module docstring). Before the
# entry is installed (and in merge mode) Tahoe is at EFI/OC.
TAHOE_OC_DIR = "OC-Tahoe"
SHIM_OC_DIR = "OC"
# Legacy chainload markers, kept only to recognise and remove entries
# earlier versions wrote into Tahoe's config. OpenCore-to-OpenCore
# chainload does not work (see module docstring); rEFInd is the entry.
LEGACY_CHAINLOAD_SUFFIX = "OC-GoldenGate\\OpenCore.efi"
BLESS_OVERRIDE_PATH = "\\EFI\\OC-GoldenGate\\OpenCore.efi"

# --- rEFInd entry (separate mode default) ------------------------------
# Pinned official release. The zip is fetched at install time from
# SourceForge and both hashes are verified before anything is
# written to the ESP; a mismatch stops the install (fail-closed).
# Measured 2026-12-30 against the downloaded release.
REFIND_VERSION = "0.14.2"
REFIND_ZIP_NAME = f"refind-bin-{REFIND_VERSION}.zip"
REFIND_URL = ("https://sourceforge.net/projects/refind/files/"
              f"{REFIND_VERSION}/{REFIND_ZIP_NAME}/download")
REFIND_ZIP_SHA256 = ("410c7828c4fec2f2179bd956073522415831d27c00416381"
                     "b8f71153c190a311")
REFIND_EFI_MEMBER = f"refind-bin-{REFIND_VERSION}/refind/refind_x64.efi"
REFIND_EFI_SHA256 = ("eac079520d3d263b652dcc5330182ccaf42a1d47b5540dbf"
                     "c545f3eb145a7e74")
REFIND_EFI_SIZE = 278328
# ESP space the entry needs: the same binary three times
# (EFI/OC/OpenCore.efi shim + EFI/BOOT/BOOTx64.efi +
# EFI/refind/refind_x64.efi) plus a refind.conf beside each.
REFIND_ESP_BYTES = 3 * REFIND_EFI_SIZE + 4096
REFIND_TIMEOUT = 5
REFIND_DEFAULT = "macOS Tahoe"
REFIND_ENTRIES = (
    ("macOS Tahoe", "/EFI/OC-Tahoe/OpenCore.efi"),
    ("Golden Gate", "/EFI/OC-GoldenGate/OpenCore.efi"),
)
BOOT_RETREAT_NAME = "BOOTx64-OpenCore.efi"
# The only files the EFI/OC shim directory may hold. Anything else
# there (above all a config.plist, i.e. a real OpenCore) makes the
# layout unexpected and install/restore refuse before writing.
SHIM_FILES = ("OpenCore.efi", "refind.conf")


def refind_conf() -> str:
    """refind.conf beside each rEFInd copy: manual entries only.

    The same text goes to EFI/OC/refind.conf (read by the shim the
    firmware entry starts), EFI/BOOT/refind.conf and
    EFI/refind/refind.conf, so every copy offers the same menu:
    Tahoe from OC-Tahoe by default, Golden Gate from OC-GoldenGate.
    """
    lines = [
        "# GoldenGate Patcher: rEFInd is the boot entry because",
        "# OpenCore cannot chainload OpenCore (Nested ReRun /",
        "# StartImage Already started, measured 2026-12-30), and",
        "# the firmware entry points at \\EFI\\OC\\OpenCore.efi, so",
        "# EFI/OC is this rEFInd shim and Tahoe lives in OC-Tahoe.",
        f"timeout {REFIND_TIMEOUT}",
        f'default_selection "{REFIND_DEFAULT}"',
        "scanfor manual",
        "",
    ]
    for name, loader in REFIND_ENTRIES:
        lines += [f'menuentry "{name}" {{',
                  f"    loader {loader}",
                  "}",
                  ""]
    return "\n".join(lines)


@dataclass
class RefindPlan:
    version: str = REFIND_VERSION
    url: str = REFIND_URL
    zip_sha256: str = REFIND_ZIP_SHA256
    efi_sha256: str = REFIND_EFI_SHA256
    efi_size: int = REFIND_EFI_SIZE
    boot_path: str = "EFI/BOOT/BOOTx64.efi"
    boot_conf_path: str = "EFI/BOOT/refind.conf"
    retreat_path: str = f"EFI/BOOT/{BOOT_RETREAT_NAME}"
    refind_path: str = "EFI/refind/refind_x64.efi"
    conf_path: str = "EFI/refind/refind.conf"
    # The firmware boot entry points at \EFI\OC\OpenCore.efi, so
    # Tahoe's tree moves to OC-Tahoe and EFI/OC becomes the shim.
    tahoe_path: str = f"EFI/{TAHOE_OC_DIR}"
    shim_path: str = f"EFI/{SHIM_OC_DIR}/OpenCore.efi"
    shim_conf_path: str = f"EFI/{SHIM_OC_DIR}/refind.conf"
    timeout: int = REFIND_TIMEOUT
    default: str = REFIND_DEFAULT
    entries: tuple = REFIND_ENTRIES

    def render(self) -> str:
        menu = "; ".join(f'"{name}" -> {loader}'
                         for name, loader in self.entries)
        return "\n".join([
            f"rEFInd {self.version} boot entry (separate mode):",
            f"  download: {self.url}",
            f"  verify: zip sha256 {self.zip_sha256}",
            f"          refind_x64.efi sha256 {self.efi_sha256} "
            f"({self.efi_size} bytes); mismatch stops before any "
            "ESP write",
            "  firmware boot entry points at "
            "\\EFI\\OC\\OpenCore.efi, so that path itself becomes "
            "rEFInd:",
            f"  EFI/{SHIM_OC_DIR} (Tahoe OpenCore) renamed to "
            f"{self.tahoe_path} (contents untouched)",
            f"  {self.shim_path} = rEFInd + {self.shim_conf_path}",
            f"  {self.boot_path} = rEFInd + {self.boot_conf_path} "
            f"(original kept as {self.retreat_path}, restorable)",
            f"  {self.refind_path} + {self.conf_path} "
            f"(timeout {self.timeout}, default \"{self.default}\", "
            "scanfor manual; same menu in all three refind.conf)",
            f"  menu: {menu}",
            "  restore: remove the EFI/OC shim, rename "
            f"{self.tahoe_path} back to EFI/{SHIM_OC_DIR}, put "
            f"{self.retreat_path} back as {self.boot_path}",
            "  Tahoe config (in OC-Tahoe): no chainload entry "
            "(existing chainload entry / BlessOverride removed, "
            "LauncherOption disabled so OpenCore cannot overwrite "
            "the rEFInd entry)",
            "  unexpected layouts (real OpenCore at both EFI/OC "
            "and EFI/OC-Tahoe, shim without Tahoe, ...) are "
            "refused before any write; re-running on the applied "
            "layout is a no-op refresh",
        ])


def refind_plan() -> RefindPlan:
    return RefindPlan()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_refind_efi(data: bytes) -> None:
    """Refuse anything that is not the pinned refind_x64.efi."""
    if len(data) != REFIND_EFI_SIZE or _sha256(data) != REFIND_EFI_SHA256:
        raise ValueError(
            "refind_x64.efi does not match the pinned rEFInd "
            f"{REFIND_VERSION} binary (size {len(data)}, sha256 "
            f"{_sha256(data)}); refusing to write it to the ESP")


def fetch_refind(cache_dir: Path, opener=None) -> bytes:
    """Download (or reuse a verified cache of) rEFInd; return the EFI.

    Both the zip and the extracted refind_x64.efi are SHA256-checked
    against the pins above. Any mismatch raises before the caller
    writes anything to the ESP, and a bad download never replaces a
    verified cache.
    """
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    zip_path = cache_dir / REFIND_ZIP_NAME
    data = zip_path.read_bytes() if zip_path.is_file() else b""
    if _sha256(data) != REFIND_ZIP_SHA256:
        if opener is None:
            request = urllib.request.Request(
                REFIND_URL,
                headers={"User-Agent": "GoldenGate-Patcher"})
            opener = lambda url: urllib.request.urlopen(  # noqa: E731
                request, timeout=120)
        with opener(REFIND_URL) as response:
            data = response.read()
        if _sha256(data) != REFIND_ZIP_SHA256:
            raise ValueError(
                f"downloaded {REFIND_ZIP_NAME} sha256 {_sha256(data)} "
                f"does not match the pin {REFIND_ZIP_SHA256}; "
                "refusing to use it")
        part = zip_path.with_name(zip_path.name + ".part")
        part.write_bytes(data)
        part.replace(zip_path)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            efi = archive.read(REFIND_EFI_MEMBER)
    except (KeyError, zipfile.BadZipFile) as exc:
        raise ValueError(
            f"{REFIND_ZIP_NAME} does not contain {REFIND_EFI_MEMBER}"
        ) from exc
    verify_refind_efi(efi)
    return efi


@dataclass
class RefindReport:
    installed: bool = False
    already_installed: bool = False
    renamed_tahoe: bool = False    # EFI/OC renamed to EFI/OC-Tahoe
    retreated: bool = False        # original BOOTx64.efi kept aside
    retreat_path: str = ""
    boot_path: str = ""
    boot_conf_path: str = ""
    refind_path: str = ""
    conf_path: str = ""
    tahoe_path: str = ""           # EFI/OC-Tahoe (Tahoe's real tree)
    shim_path: str = ""            # EFI/OC/OpenCore.efi (rEFInd)
    shim_conf_path: str = ""       # EFI/OC/refind.conf
    tahoe_config_changed: bool = False


def _case_insensitive_child(directory: Path, name: str) -> Path | None:
    """Existing child matching name case-insensitively (FAT ESP)."""
    if not directory.is_dir():
        return None
    for child in directory.iterdir():
        if child.name.lower() == name.lower():
            return child
    return None


def _is_pinned_refind_file(path: Path) -> bool:
    """True when path is exactly the pinned rEFInd binary."""
    try:
        if path.is_symlink() or not path.is_file() \
                or path.stat().st_size != REFIND_EFI_SIZE:
            return False
        return _sha256(path.read_bytes()) == REFIND_EFI_SHA256
    except OSError:
        return False


def tahoe_oc_dir(efi_dir: Path) -> Path:
    """Where Tahoe's real OpenCore tree is on this ESP.

    EFI/OC-Tahoe once the rEFInd shim layout is applied (EFI/OC is
    then only the shim), EFI/OC before that and in merge mode. This
    is the single resolver for every ESP consumer (separate config,
    ESP assessment, Tahoe import, preflight, recreate); the strict
    layout classification for install/restore is
    _classify_refind_layout below. Exactly one candidate may hold a
    config.plist -- the initial layout qualifies EFI/OC only, the
    rEFInd layout EFI/OC-Tahoe only (the shim has none). Both
    qualifying is ambiguous and raises instead of silently
    preferring one, matching hao-assemble's tahoeOCPath.
    """
    efi_dir = Path(efi_dir)
    tahoe = _case_insensitive_child(efi_dir, TAHOE_OC_DIR)
    oc = _case_insensitive_child(efi_dir, SHIM_OC_DIR)
    tahoe_ok = tahoe is not None and (tahoe / "config.plist").is_file()
    oc_ok = oc is not None and (oc / "config.plist").is_file()
    if tahoe_ok and oc_ok:
        raise ValueError(
            f"EFI/{TAHOE_OC_DIR} と EFI/{SHIM_OC_DIR} の両方に "
            "config.plist があります。TahoeのOpenCoreがどちらか"
            "曖昧なため停止します。")
    if tahoe_ok:
        return tahoe
    if oc_ok:
        return oc
    return tahoe or oc or efi_dir / SHIM_OC_DIR


def _real_oc_problem(directory: Path) -> str:
    """Why directory is not a real OpenCore tree ("" when it is).

    Real means: a real directory (no link) holding a config.plist
    and an OpenCore.efi that is not the pinned rEFInd binary.
    """
    if directory.is_symlink() or not directory.is_dir():
        return "実ディレクトリではありません"
    loader = _case_insensitive_child(directory, "OpenCore.efi")
    if loader is None or loader.is_symlink() or not loader.is_file():
        return "OpenCore.efi がありません"
    if _is_pinned_refind_file(loader):
        return "OpenCore.efi が rEFInd です (実OpenCoreではありません)"
    config = _case_insensitive_child(directory, "config.plist")
    if config is None or config.is_symlink() or not config.is_file():
        return "config.plist がありません"
    return ""


@dataclass
class _RefindLayout:
    # fresh:   Tahoe real at EFI/OC, no OC-Tahoe yet (also the old
    #          BOOTx64-only rEFInd layout, which migrates the same)
    # applied: Tahoe real at EFI/OC-Tahoe, EFI/OC is the pinned
    #          rEFInd shim -- installing again is a refresh
    # partial: Tahoe real at EFI/OC-Tahoe, shim missing/incomplete
    #          (an interrupted install; completing it is safe)
    state: str
    oc_dir: Path | None        # existing EFI/OC, if any
    tahoe_dir: Path | None     # existing EFI/OC-Tahoe, if any


def _classify_refind_layout(efi_dir: Path) -> _RefindLayout:
    """Classify the OC / OC-Tahoe layout, refusing the unexpected.

    Anything that is not fresh / applied / partial raises before
    the caller writes: a real OpenCore at both EFI/OC and
    EFI/OC-Tahoe, an OC-Tahoe that is not a real OpenCore, a shim
    with no Tahoe tree behind it, extra files in the shim
    directory, links in place of either directory.
    """
    efi_dir = Path(efi_dir)
    oc = _case_insensitive_child(efi_dir, SHIM_OC_DIR)
    tahoe = _case_insensitive_child(efi_dir, TAHOE_OC_DIR)
    for directory, name in ((oc, SHIM_OC_DIR), (tahoe, TAHOE_OC_DIR)):
        if directory is not None and (directory.is_symlink()
                                      or not directory.is_dir()):
            raise ValueError(
                f"EFI/{name} が実ディレクトリではありません。"
                "想定外のレイアウトのため書き込み前に停止します。")
    if tahoe is not None:
        problem = _real_oc_problem(tahoe)
        if problem:
            raise ValueError(
                f"EFI/{TAHOE_OC_DIR} がTahoeの実OpenCoreでは"
                f"ありません ({problem})。想定外のレイアウトの"
                "ため書き込み前に停止します。")
        if oc is None:
            return _RefindLayout("partial", None, tahoe)
        extras = sorted(child.name for child in oc.iterdir()
                        if child.name.lower()
                        not in {name.lower() for name in SHIM_FILES})
        if extras:
            raise ValueError(
                f"EFI/{SHIM_OC_DIR} にシム以外のものがあります "
                f"({', '.join(extras)})。EFI/{SHIM_OC_DIR} と "
                f"EFI/{TAHOE_OC_DIR} の両方に実OpenCoreがある等の"
                "想定外レイアウトのため書き込み前に停止します。")
        for child in oc.iterdir():
            if child.is_symlink() or not child.is_file():
                raise ValueError(
                    f"EFI/{SHIM_OC_DIR}/{child.name} が通常ファイル"
                    "ではありません。想定外のレイアウトのため"
                    "書き込み前に停止します。")
        shim = _case_insensitive_child(oc, "OpenCore.efi")
        state = "applied" if shim is not None \
            and _is_pinned_refind_file(shim) else "partial"
        return _RefindLayout(state, oc, tahoe)
    if oc is None:
        raise FileNotFoundError(
            f"Tahoe OpenCore が EFI/{SHIM_OC_DIR} にも "
            f"EFI/{TAHOE_OC_DIR} にもありません。rEFInd入口を"
            "配置しません。")
    problem = _real_oc_problem(oc)
    if problem:
        raise ValueError(
            f"EFI/{SHIM_OC_DIR} がTahoeの実OpenCoreではありません "
            f"({problem})。想定外のレイアウトのため書き込み前に"
            "停止します。")
    return _RefindLayout("fresh", oc, None)


def _boot_paths(efi_dir: Path) -> tuple[Path, Path, Path, Path]:
    """(BOOT dir, BOOTx64.efi, retreat, BOOT/refind.conf)."""
    boot_dir = _case_insensitive_child(efi_dir, "BOOT") or efi_dir / "BOOT"
    boot_path = (_case_insensitive_child(boot_dir, "BOOTx64.efi")
                 or boot_dir / "BOOTx64.efi")
    retreat_path = (_case_insensitive_child(boot_dir, BOOT_RETREAT_NAME)
                    or boot_dir / BOOT_RETREAT_NAME)
    boot_conf = (_case_insensitive_child(boot_dir, "refind.conf")
                 or boot_dir / "refind.conf")
    return boot_dir, boot_path, retreat_path, boot_conf


def _check_plain_dir(path: Path, label: str) -> None:
    if path.exists() and (path.is_symlink() or not path.is_dir()):
        raise ValueError(
            f"{label} が実ディレクトリではありません。"
            "書き込み前に停止します。")


def _write_if_differs(path: Path, data: bytes) -> None:
    if not path.is_file() or path.read_bytes() != data:
        path.write_bytes(data)


def remove_chainload_entry(config: dict) -> tuple[dict, bool]:
    """Remove legacy Golden Gate chainload entries from a config.

    Drops Misc>Entries pointing at OC-GoldenGate/OpenCore.efi (the
    device-path form and the older relative form alike) and the
    matching BlessOverride. rEFInd is the entry now; Tahoe's picker
    must not offer a chainload that cannot start. Idempotent; the
    input dict is not mutated.
    """
    merged = copy.deepcopy(config)
    misc = merged.get("Misc")
    if not isinstance(misc, dict):
        return merged, False
    changed = False
    entries = misc.get("Entries")
    if isinstance(entries, list):
        kept = [e for e in entries
                if not (isinstance(e, dict)
                        and str(e.get("Path", "")).replace("/", "\\")
                        .endswith(LEGACY_CHAINLOAD_SUFFIX))]
        if kept != entries:
            misc["Entries"] = kept
            changed = True
    overrides = misc.get("BlessOverride")
    if isinstance(overrides, list):
        kept = [o for o in overrides
                if not str(o).replace("/", "\\")
                .endswith(LEGACY_CHAINLOAD_SUFFIX)]
        if kept != overrides:
            misc["BlessOverride"] = kept
            changed = True
    return merged, changed


def prepare_tahoe_config_for_refind(config: dict) -> tuple[dict, bool]:
    """Tahoe config changes the separate-mode standard needs.

    Legacy chainload entries are removed; LauncherOption is
    disabled (with Full/System, Tahoe's OpenCore rewrites the
    firmware boot entry / EFI/BOOT/BOOTx64.efi with its own
    launcher on boot, silently replacing the rEFInd shim); and the
    picker is narrowed to Tahoe only (HideAuxiliary,
    InstanceIdentifier=Tahoe unless one is already set, APFS-only
    ScanPolicy keeping Tahoe's device bits, remaining custom
    entries auxiliary). Golden Gate itself is hidden from this
    picker -- spacebar included -- by the .contentVisibility file
    in Golden Gate's Preboot/Recovery (apply_content_visibility,
    after assembly). Everything else (SMBIOS, kexts, ACPI, NVRAM,
    boot-args) is left exactly as Tahoe boots with it.
    """
    merged, changed = remove_chainload_entry(config)
    merged, picker = apply_picker_config(merged, TAHOE_INSTANCE_ID)
    return merged, changed or picker.changed


def install_refind(efi_dir: Path, refind_efi: bytes) -> RefindReport:
    """Install the rEFInd shim layout on an ESP EFI tree.

    The firmware boot entry points at \\EFI\\OC\\OpenCore.efi, so
    that path becomes rEFInd: Tahoe's EFI/OC tree is renamed to
    EFI/OC-Tahoe (contents untouched) and EFI/OC/OpenCore.efi +
    EFI/OC/refind.conf are the shim, offering Tahoe (default,
    /EFI/OC-Tahoe/OpenCore.efi) and Golden Gate
    (/EFI/OC-GoldenGate/OpenCore.efi), timeout 5, scanfor manual.
    EFI/BOOT/BOOTx64.efi is rEFInd as well (original kept as
    BOOTx64-OpenCore.efi, never overwritten: a differing retreat
    already present is a refusal) with EFI/BOOT/refind.conf, and
    EFI/refind/ carries the same binary and menu.

    Everything is validated before any write: the pinned binary,
    the Golden Gate loader, the OC/OC-Tahoe layout (fresh, applied
    and interrupted-partial are accepted -- including the old
    BOOTx64-only layout, which migrates -- anything else, e.g. a
    real OpenCore at both OC and OC-Tahoe, is refused), the retreat
    and a parseable Tahoe config. Tahoe's config is prepared first
    (chainload removed, LauncherOption disabled), then the retreat
    is kept, the tree renamed and the shim written, so every
    interruption point is a state a re-run completes. Idempotent:
    OC-Tahoe plus a pinned shim is already applied (confs are
    refreshed to the current menu either way).
    """
    verify_refind_efi(refind_efi)
    efi_dir = Path(efi_dir)
    layout = _classify_refind_layout(efi_dir)
    gg_dir = _case_insensitive_child(efi_dir, GG_OC_DIR) \
        or efi_dir / GG_OC_DIR
    gg_loader = _case_insensitive_child(gg_dir, "OpenCore.efi")
    if gg_loader is None or not gg_loader.is_file():
        raise FileNotFoundError(
            f"menu loader EFI/{GG_OC_DIR}/OpenCore.efi is missing; "
            "refusing to install a rEFInd entry that points at "
            "nothing")
    if _is_pinned_refind_file(gg_loader):
        raise ValueError(
            f"EFI/{GG_OC_DIR}/OpenCore.efi が rEFInd です。"
            "想定外のレイアウトのため書き込み前に停止します。")
    boot_dir, boot_path, retreat_path, boot_conf = _boot_paths(efi_dir)
    refind_dir = _case_insensitive_child(efi_dir, "refind") \
        or efi_dir / "refind"
    _check_plain_dir(boot_dir, "EFI/BOOT")
    _check_plain_dir(refind_dir, "EFI/refind")
    for path, label in ((boot_path, "EFI/BOOT/BOOTx64.efi"),
                        (boot_conf, "EFI/BOOT/refind.conf"),
                        (refind_dir / "refind_x64.efi",
                         "EFI/refind/refind_x64.efi"),
                        (refind_dir / "refind.conf",
                         "EFI/refind/refind.conf"),
                        (retreat_path, f"EFI/BOOT/{BOOT_RETREAT_NAME}")):
        if path.exists() and (path.is_symlink() or not path.is_file()):
            raise ValueError(
                f"{label} が通常ファイルではありません。"
                "書き込み前に停止します。")
    current = boot_path.read_bytes() if boot_path.is_file() else None
    boot_already = current is not None \
        and _sha256(current) == REFIND_EFI_SHA256
    if current is not None and not boot_already \
            and retreat_path.is_file() \
            and retreat_path.read_bytes() != current:
        raise FileExistsError(
            f"{retreat_path} already exists and differs from the "
            "current BOOTx64.efi; refusing to overwrite the kept "
            "original. Resolve it by hand, then re-run.")
    tahoe_dir = layout.tahoe_dir or efi_dir / TAHOE_OC_DIR
    tahoe_config_path = (layout.oc_dir if layout.state == "fresh"
                         else layout.tahoe_dir) / "config.plist"
    try:
        tahoe_config = plistlib.loads(tahoe_config_path.read_bytes())
    except Exception as exc:
        raise ValueError(
            f"{tahoe_config_path} をplistとして読めません。"
            "書き込み前に停止します。") from exc
    prepared, config_changed = prepare_tahoe_config_for_refind(
        tahoe_config)

    report = RefindReport(
        already_installed=layout.state == "applied",
        boot_path=str(boot_path), boot_conf_path=str(boot_conf),
        retreat_path=str(retreat_path),
        refind_path=str(refind_dir / "refind_x64.efi"),
        conf_path=str(refind_dir / "refind.conf"),
        tahoe_path=str(tahoe_dir),
        shim_path=str(efi_dir / SHIM_OC_DIR / "OpenCore.efi"),
        shim_conf_path=str(efi_dir / SHIM_OC_DIR / "refind.conf"),
        tahoe_config_changed=config_changed)

    # Tahoe config first: wherever the tree currently sits, it is
    # prepared (LauncherOption disabled) before anything moves.
    if config_changed:
        write_plist_if_differs(tahoe_config_path, prepared)
    boot_dir.mkdir(parents=True, exist_ok=True)
    if current is not None and not boot_already \
            and not retreat_path.is_file():
        shutil.copy2(boot_path, retreat_path)
        report.retreated = True
    if layout.state == "fresh":
        layout.oc_dir.rename(tahoe_dir)
        report.renamed_tahoe = True
    shim_dir = layout.oc_dir if layout.state != "fresh" \
        and layout.oc_dir is not None else efi_dir / SHIM_OC_DIR
    shim_dir.mkdir(parents=True, exist_ok=True)
    # Shim binary before its conf: rEFInd without a conf still
    # auto-scans, a conf without the binary boots nothing.
    _write_if_differs(shim_dir / "OpenCore.efi", refind_efi)
    _write_if_differs(shim_dir / "refind.conf",
                      refind_conf().encode())
    report.shim_path = str(shim_dir / "OpenCore.efi")
    report.shim_conf_path = str(shim_dir / "refind.conf")
    # BOOT conf before the BOOT binary, and only now that OC-Tahoe
    # exists: an old-layout rEFInd at BOOTx64.efi reading the new
    # conf must find its Tahoe loader.
    _write_if_differs(boot_conf, refind_conf().encode())
    if not boot_already:
        boot_path.write_bytes(refind_efi)
    refind_dir.mkdir(parents=True, exist_ok=True)
    _write_if_differs(refind_dir / "refind_x64.efi", refind_efi)
    _write_if_differs(refind_dir / "refind.conf",
                      refind_conf().encode())
    report.installed = True
    return report


def restore_refind_entry(efi_dir: Path) -> Path:
    """Undo the rEFInd shim layout; returns the BOOTx64.efi path.

    Removes the EFI/OC shim, renames EFI/OC-Tahoe back to EFI/OC
    and puts the kept BOOTx64-OpenCore.efi back as BOOTx64.efi.
    The retreat, EFI/BOOT/refind.conf and EFI/refind/ are left in
    place, and Tahoe's LauncherOption stays Disabled (harmless;
    re-enable it by hand if wanted).

    Validated before any write: the layout must be applied or an
    interrupted install/restore partial (or the old BOOTx64-only
    layout, where only BOOTx64.efi is put back), the retreat must
    exist, and the current BOOTx64.efi must be the pinned rEFInd
    or already the retreat's contents -- anything else replaced
    the entry and is not clobbered.
    """
    efi_dir = Path(efi_dir)
    layout = _classify_refind_layout(efi_dir)
    boot_dir, boot_path, retreat_path, _ = _boot_paths(efi_dir)
    _check_plain_dir(boot_dir, "EFI/BOOT")
    if not retreat_path.is_file() or retreat_path.is_symlink():
        raise FileNotFoundError(
            f"no kept original at {retreat_path}; nothing to restore")
    retreat = retreat_path.read_bytes()
    current = boot_path.read_bytes() if boot_path.is_file() else None
    if current is not None and current != retreat \
            and _sha256(current) != REFIND_EFI_SHA256:
        raise ValueError(
            f"{boot_path} is not the pinned rEFInd entry; refusing "
            "to overwrite it")
    if layout.state == "fresh" and current is not None \
            and _sha256(current) != REFIND_EFI_SHA256:
        raise ValueError(
            "rEFInd入口は適用されていません (EFI/OC がTahoeの"
            "実OpenCoreで、BOOTx64.efi も rEFInd ではありません)。")
    # BOOT entry back first: while the shim still stands, both the
    # firmware OC entry and the restored launcher reach the menu.
    boot_dir.mkdir(parents=True, exist_ok=True)
    if current != retreat:
        shutil.copy2(retreat_path, boot_path)
    if layout.state != "fresh":
        oc_name = layout.oc_dir.name if layout.oc_dir is not None \
            else SHIM_OC_DIR
        if layout.oc_dir is not None:
            for child in layout.oc_dir.iterdir():
                child.unlink()   # shim files only (classified)
            layout.oc_dir.rmdir()
        layout.tahoe_dir.rename(efi_dir / oc_name)
    return boot_path


def remove_golden_gate_entry(efi_dir: Path) -> list[str]:
    """ESP cleanup for uninstalling Golden Gate (2026-12-31).

    Undoes the rEFInd shim layout (restore_refind_entry: shim
    removed, OC-Tahoe renamed back to EFI/OC, kept BOOTx64.efi
    restored), then removes what restore leaves behind:
    EFI/OC-GoldenGate, EFI/refind, EFI/BOOT/refind.conf and the
    BOOTx64-OpenCore.efi retreat. A layout that never had the
    shim (Tahoe real at EFI/OC) only loses the Golden Gate tree.
    Tahoe's real OpenCore tree must exist before and after;
    anything unexpected refuses before writing. Returns the
    removed/restored paths for the report. Callers take a full
    ESP backup first (uninstall does).
    """
    efi_dir = Path(efi_dir)
    layout = _classify_refind_layout(efi_dir)
    done: list[str] = []
    if layout.state != "fresh":
        restore_refind_entry(efi_dir)
        done.append(f"EFI/{TAHOE_OC_DIR} -> EFI/{SHIM_OC_DIR} "
                    "(rEFInd入口を戻した)")
    tahoe = tahoe_oc_dir(efi_dir)
    problem = _real_oc_problem(tahoe)
    if problem:
        raise ValueError(
            f"Tahoeの実OpenCoreを確認できません ({problem})。"
            "ESP後始末を停止します。")
    gg = _case_insensitive_child(efi_dir, GG_OC_DIR)
    if gg is not None:
        if gg.is_symlink() or not gg.is_dir():
            raise ValueError(
                f"EFI/{GG_OC_DIR} が実ディレクトリではありません。"
                "想定外のため停止します。")
        shutil.rmtree(gg)
        done.append(f"EFI/{GG_OC_DIR} 削除")
    refind = _case_insensitive_child(efi_dir, "refind")
    if refind is not None:
        if refind.is_symlink() or not refind.is_dir():
            raise ValueError(
                "EFI/refind が実ディレクトリではありません。"
                "想定外のため停止します。")
        shutil.rmtree(refind)
        done.append("EFI/refind 削除")
    boot_dir, _boot, retreat, _ = _boot_paths(efi_dir)
    for name in ("refind.conf", BOOT_RETREAT_NAME):
        path = _case_insensitive_child(boot_dir, name)
        if path is not None and path.is_file() \
                and not path.is_symlink():
            path.unlink()
            done.append(f"EFI/BOOT/{name} 削除")
    problem = _real_oc_problem(tahoe_oc_dir(efi_dir))
    if problem:
        raise ValueError(
            f"後始末後にTahoeの実OpenCoreを確認できません "
            f"({problem})。ESPバックアップから戻してください。")
    return done


def golden_gate_oc_problems(efi_dir: Path) -> list[str]:
    """Why EFI/OC-GoldenGate is not a safe assembly write target.

    Mirrors hao-assemble's container-target guard (hao-patcher
    31b86234): on the shared ESP every OpenCore post writes
    EFI/OC-GoldenGate and nothing else, so before assembly that
    directory must already exist as its own real directory with a
    config.plist, distinct from Tahoe's tree (EFI/OC-Tahoe once
    the rEFInd shim layout is applied, EFI/OC before that) and
    from the EFI/OC shim itself. A missing directory, a link/alias
    of either, or a missing config would leave posts nowhere safe
    to write (2026-12-30 sixth failure: posts wrote Tahoe's
    EFI/OC).

    The config itself is checked too, read-only, for the one choice
    this caller adds on top of Tahoe's configuration that hao's
    audit keys by placement (hao-patcher 4ab75acd, seventh failure:
    post hao-opencore stopped on kernel-quirk:DummyPowerManagement):
    DummyPowerManagement must be on under Kernel.Emulate, where
    OpenCore reads it (recorded reason
    kernel-emulate:DummyPowerManagement), with no inert entry left
    under Kernel.Quirks. Catching a stale or hand-edited config
    here refuses before assembly instead of after the System copy.
    The other caller additions need no gate: the Intel iGPU device
    path and WriteFlash absent/false are recorded reasons in
    hao-patcher 4ab75acd, and everything imported from Tahoe is
    inherited by the audit. An empty list means the gate passes.
    """
    import os
    import stat as stat_mod
    efi_dir = Path(efi_dir)
    gg = efi_dir / GG_OC_DIR
    try:
        gg_stat = gg.lstat()
    except OSError:
        return [f"EFI/{GG_OC_DIR} がESPにありません。組立の書き込み先"
                "が無いため停止します (分離構成のOC-GoldenGateを"
                "先に用意してください。Tahoe側EFI/OC-Tahoe"
                "(未移行時はEFI/OC)へは書きません)。"]
    if stat_mod.S_ISLNK(gg_stat.st_mode) \
            or not stat_mod.S_ISDIR(gg_stat.st_mode):
        return [f"EFI/{GG_OC_DIR} が実ディレクトリではありません "
                "(リンク/別名経由ではTahoe側EFI/OC-Tahoeや"
                "rEFIndシムEFI/OCを書き換える"
                "恐れがあるため組立を停止します)。"]
    try:
        cfg_stat = (gg / "config.plist").lstat()
    except OSError:
        cfg_stat = None
    if cfg_stat is None or not stat_mod.S_ISREG(cfg_stat.st_mode):
        return [f"EFI/{GG_OC_DIR}/config.plist がありません "
                "(通常ファイルでない場合を含む)。組立を停止します。"]
    for other, label in ((tahoe_oc_dir(efi_dir), "Tahoe側"),
                         (efi_dir / SHIM_OC_DIR, "rEFIndシム")):
        try:
            other_stat = other.lstat()
        except OSError:
            continue
        if os.path.samestat(gg_stat, other_stat):
            return [f"EFI/{GG_OC_DIR} が{label}EFI/{other.name}"
                    "と同一です。Tahoeの設定やrEFInd入口を書き"
                    "換えないため組立を停止します。"]
    try:
        config = plistlib.loads((gg / "config.plist").read_bytes())
    except Exception:
        return [f"EFI/{GG_OC_DIR}/config.plist をplistとして読め"
                "ません。組立を停止します。"]
    kernel = config.get("Kernel") if isinstance(config, dict) else None
    kernel = kernel if isinstance(kernel, dict) else {}
    emulate = kernel.get("Emulate")
    emulate = emulate if isinstance(emulate, dict) else {}
    quirks = kernel.get("Quirks")
    quirks = quirks if isinstance(quirks, dict) else {}
    problems = []
    if emulate.get("DummyPowerManagement") is not True:
        problems.append(
            f"EFI/{GG_OC_DIR}/config.plist の "
            "Kernel.Emulate.DummyPowerManagement が有効でありません "
            "(OpenCoreが読むのはKernel.Emulate配下です。AICPM無効化"
            "と組で必須のため、OC-GoldenGate構成を作り直してから"
            "組立してください)。")
    if "DummyPowerManagement" in quirks:
        problems.append(
            f"EFI/{GG_OC_DIR}/config.plist の "
            "Kernel.Quirks.DummyPowerManagement は誤配置です "
            "(OpenCoreはそこを読まず無効。Kernel.Emulateへ移し、"
            "Quirks側を除去してから組立してください)。")
    return problems


@dataclass
class SeparateReport:
    gg_config: str = ""
    copied_oc_tree: bool = False
    chainload_removed: bool = False
    tahoe_config_changed: bool = False
    backup: str = ""
    merge: MergeReport = field(default_factory=MergeReport)
    # The rEFInd entry plan always; the install report only when the
    # verified binary was handed in (fetch_refind at install time).
    refind_plan: RefindPlan = field(default_factory=refind_plan)
    refind: RefindReport | None = None
    # Standard behaviour reporting: verbose first boot, ESP cleanup
    # actually performed, and priority-trimmed exclusions by name.
    verbose_boot: bool = True
    cleanup: object = field(default_factory=lambda: CleanupReport())  # noqa: F821
    excluded: list[str] = field(default_factory=list)
    disabled_missing: list[str] = field(default_factory=list)


def make_golden_gate_config(tahoe_config: dict,
                            gpu_family: str = "generic-software",
                            gpu_device_id: int | None = None,
                            kexts: tuple[str, ...] = GG_KEXTS,
                            verbose_boot: bool = True,
                            nvram_boot_args=None,
                            ) -> tuple[dict, MergeReport]:
    """Dedicated Golden Gate config: Tahoe's, plus only GG diffs.

    Standard (user, 2026-12-30): the Golden Gate OpenCore is built
    on Tahoe's working configuration -- kexts, ACPI, drivers,
    settings and SMBIOS identity identical -- with only the Golden
    Gate diffs overwritten: HaoExec (and VirtualSMC) added,
    DummyPowerManagement on under Kernel.Emulate, the AICPM pair
    disabled, GPU properties filled in only where Tahoe has none,
    picker narrowed to Golden Gate only (InstanceIdentifier=
    GoldenGate, HideAuxiliary, APFS-only ScanPolicy, inherited
    Entries/BlessOverride/Tools cleared), LauncherOption disabled
    and AllowSetDefault off so it never fights rEFInd/Tahoe over
    the firmware boot order. Golden Gate kexts need no MinKernel
    gate here: this config only ever boots Golden Gate.

    verbose_boot (default on for the first install) puts -v in
    this config's boot-args so a first-boot stall or panic shows
    where it stopped; turn it off in the GUI after a confirmed
    boot and re-apply (picker apply) to remove it.
    """
    config, report = merge_config(tahoe_config, gpu_family, gpu_device_id,
                                  kexts=kexts, min_kernel="")
    for entry in config.get("Kernel", {}).get("Add", []):
        if not isinstance(entry, dict):
            continue
        bundle = str(entry.get("BundlePath", ""))
        if any(bundle.endswith(a) for a in GG_EXCLUDED_BUNDLES) \
                and entry.get("Enabled", True):
            entry["Enabled"] = False
            report.disabled_kexts.append(bundle)
    config, _ = remove_chainload_entry(config)
    config, _picker = apply_picker_config(
        config, GG_INSTANCE_ID, clear_entries=True,
        verbose_boot=verbose_boot, nvram_boot_args=nvram_boot_args)
    return config, report


def install_separate_config(efi_dir: Path,
                            gpu_family: str = "generic-software",
                            gpu_device_id: int | None = None,
                            backup: bool = True,
                            refind_efi: bytes | None = None,
                            verbose_boot: bool = True,
                            nvram_boot_args=None,
                            esp_free_bytes: int | None = None,
                            ) -> SeparateReport:
    """Create EFI/OC-GoldenGate/ beside the Tahoe OpenCore.

    efi_dir is the EFI folder holding Tahoe's tree (EFI/OC before
    the rEFInd shim layout, EFI/OC-Tahoe after it). The Golden Gate
    tree is Tahoe's configuration (slim copy of what it references)
    plus only the Golden Gate diffs (make_golden_gate_config);
    the HaoExec bundle itself is placed by the assembly. Tahoe's
    config is prepared for the standard (chainload removed,
    LauncherOption disabled, picker narrowed to Tahoe) and
    otherwise untouched. When refind_efi (the SHA256-verified
    binary from fetch_refind) is given, the rEFInd shim layout is
    installed as well; without it the report carries the plan only.

    ESP space is ensured automatically: if the slim tree (+ rEFInd
    entry + backup) does not fit the measured free space, cleanup
    candidates (logs, junk, unreferenced GG files, old backups --
    enumerated in the report, never Tahoe boot material) are
    deleted as far as needed, then the slim copy is priority-
    trimmed (essential > GPU/input > audio > Wi-Fi/Bluetooth >
    other) with excluded entries disabled in the GG config and
    named in the report. An unexpected OC/OC-Tahoe layout is
    refused before any write. Re-running is idempotent, including
    after the shim is applied; an existing GG tree is not recopied
    and entries whose files are absent stay disabled.
    """
    efi_dir = Path(efi_dir)
    if refind_efi is not None:
        verify_refind_efi(refind_efi)   # refuse before any write
    layout = _classify_refind_layout(efi_dir)
    tahoe_dir = layout.oc_dir if layout.state == "fresh" \
        else layout.tahoe_dir
    tahoe_config_path = tahoe_dir / "config.plist"
    gg_dir = _case_insensitive_child(efi_dir, GG_OC_DIR) \
        or efi_dir / GG_OC_DIR
    if refind_efi is not None and gg_dir.exists() \
            and not (gg_dir / "OpenCore.efi").is_file():
        # install_refind would refuse this after the config writes;
        # refuse up front instead, before anything is written.
        raise FileNotFoundError(
            f"menu loader EFI/{GG_OC_DIR}/OpenCore.efi is missing; "
            "refusing to install a rEFInd entry that points at "
            "nothing")
    tahoe_config = plistlib.loads(tahoe_config_path.read_bytes())
    report = SeparateReport(verbose_boot=verbose_boot)
    if nvram_boot_args is None:
        nvram_boot_args = read_nvram_boot_args()

    free = esp_free_bytes if esp_free_bytes is not None \
        else shutil.disk_usage(efi_dir).free
    full_plan = slim_oc_plan(tahoe_dir, tahoe_config)
    backup_bytes = tree_size(efi_dir) if backup else 0
    refind_bytes = REFIND_ESP_BYTES if refind_efi is not None \
        and layout.state != "applied" else 0
    # Backup before any deletion when it fits as-is; only when the
    # backup itself does not fit does cleanup (enumerated, newest
    # backups kept) run first.
    if backup and free >= backup_bytes:
        report.backup = str(backup_esp(efi_dir))
        free -= backup_bytes
        backup_bytes = 0
    needed = (0 if gg_dir.exists() else full_plan.bytes_needed) \
        + backup_bytes + refind_bytes + 1024 * 1024
    report.cleanup = ensure_esp_space(efi_dir, needed, free)
    free += report.cleanup.freed_bytes
    if backup_bytes:
        if free < backup_bytes:
            raise OSError(
                "ESP空き不足でバックアップを取れません "
                f"(必要 {backup_bytes // 1048576}MiB、空き "
                f"{free // 1048576}MiB)。掃除候補: "
                + (report.cleanup.render() or "なし")
                + "。書き込み前に停止します。")
        report.backup = str(backup_esp(efi_dir))
        free -= backup_bytes

    if not gg_dir.exists():
        # Slim copy only: a full OC duplicate does not fit a typical
        # 100MiB ESP that already holds Tahoe's OpenCore. Priority
        # trimming keeps essential/GPU/input first.
        plan = slim_oc_plan(tahoe_dir, tahoe_config, free_bytes=free,
                            reserve_bytes=refind_bytes + 512 * 1024)
        copy_slim_oc_tree(tahoe_dir, gg_dir, tahoe_config, plan)
        report.copied_oc_tree = True
        report.excluded = [i.render() for i in plan.excluded]
    else:
        plan = None

    gg_config, report.merge = make_golden_gate_config(
        tahoe_config, gpu_family, gpu_device_id,
        verbose_boot=verbose_boot, nvram_boot_args=nvram_boot_args)
    if plan is not None:
        apply_slim_exclusions(gg_config, plan)
    report.disabled_missing = disable_missing_gg_entries(
        gg_config, gg_dir)
    gg_config_path = gg_dir / "config.plist"
    write_plist_if_differs(gg_config_path, gg_config)
    report.gg_config = str(gg_config_path)

    _, report.chainload_removed = remove_chainload_entry(tahoe_config)
    prepared, changed = prepare_tahoe_config_for_refind(tahoe_config)
    if changed:
        write_plist_if_differs(tahoe_config_path, prepared)
    report.tahoe_config_changed = changed

    if refind_efi is not None:
        report.refind = install_refind(efi_dir, refind_efi)
    return report


# --- ESP space / slim separate tree ------------------------------------
# Measured on IdeaPad 320 (2026-12-29): ESP disk0s2 is 97MiB with
# 35MiB free and the existing OC tree alone is 52M, so copying the
# whole OC tree for separate mode does not fit. The slim tree copies
# only what the Golden Gate config actually references: OpenCore.efi,
# enabled UEFI drivers, enabled ACPI tables and enabled kext bundles
# (minus the disabled AICPM pair). Resources/Tools/Audio and disabled
# or unreferenced files stay behind. When even the slim tree does
# not fit, ESP space is ensured automatically (user standard,
# 2026-12-30): first cleanup of enumerated junk/old backups (never
# anything Tahoe needs to boot), then priority trimming
# essential > GPU/input > audio > Wi-Fi/Bluetooth > other, with
# every excluded item reported and its config entry disabled.

def _enabled_paths(entries, key):
    return [str(e[key]) for e in entries or []
            if isinstance(e, dict) and e.get("Enabled", True) and e.get(key)]


def slim_oc_files(oc_dir: Path, config: dict) -> list[Path]:
    """Files (relative to oc_dir) the slim GG tree needs.

    Kext plugin entries ride inside their top bundle, counted once.
    """
    oc_dir = Path(oc_dir)
    wanted = ["OpenCore.efi"]
    wanted += [f"Drivers/{p}" for p in _enabled_paths(
        config.get("UEFI", {}).get("Drivers"), "Path")]
    wanted += [f"ACPI/{p}" for p in _enabled_paths(
        config.get("ACPI", {}).get("Add"), "Path")]
    for bundle in _enabled_paths(config.get("Kernel", {}).get("Add"),
                                 "BundlePath"):
        top = bundle.split("/")[0]
        if any(top.endswith(a) for a in
               AICPM_BUNDLES + GG_EXCLUDED_BUNDLES):
            continue  # disabled/excluded for GG; do not copy
        wanted.append(f"Kexts/{top}")
    return [Path(w) for w in dict.fromkeys(wanted)
            if (oc_dir / w).exists()]


def tree_size(path: Path) -> int:
    path = Path(path)
    if path.is_file():
        return path.stat().st_size
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()
               and not f.is_symlink())


def slim_oc_size(oc_dir: Path, config: dict) -> int:
    return sum(tree_size(Path(oc_dir) / rel)
               for rel in slim_oc_files(oc_dir, config))


@dataclass
class SlimItem:
    rel: str               # relative to the Tahoe OC tree
    size_bytes: int
    tier: int              # 0 essential .. 4 other (TIER_NAMES)
    kind: str              # loader | driver | acpi | kext
    key: str               # bundle top / driver path / ACPI path

    def render(self) -> str:
        return (f"{self.rel} [{TIER_NAMES[self.tier]}] "
                f"{self.size_bytes / 1048576:.1f}MiB")


@dataclass
class SlimPlan:
    included: list[SlimItem] = field(default_factory=list)
    excluded: list[SlimItem] = field(default_factory=list)
    free_bytes: int = 0
    reserve_bytes: int = 0

    @property
    def bytes_needed(self) -> int:
        return sum(i.size_bytes for i in self.included)

    @property
    def fits(self) -> bool:
        """Essential+GPU/input all included and within free space."""
        return self.bytes_needed + self.reserve_bytes <= self.free_bytes \
            and all(i.tier > 1 for i in self.excluded)

    def render(self) -> str:
        mib = 1048576
        lines = [f"GG側OCスリム構成: {self.bytes_needed / mib:.1f}MiB"
                 f" (ESP空き {self.free_bytes / mib:.1f}MiB、"
                 f"確保分 {self.reserve_bytes / mib:.1f}MiB)"]
        lines += [f"  含む: {i.render()}" for i in self.included]
        lines += [f"  除外 (ESP不足・優先順位): {i.render()}"
                  for i in self.excluded]
        return "\n".join(lines)


def slim_oc_plan(oc_dir: Path, config: dict,
                 free_bytes: int | None = None,
                 reserve_bytes: int = 0) -> SlimPlan:
    """Priority plan for the slim GG tree within free_bytes.

    Essential items are always included (a shortfall is reported,
    never hidden by dropping them); the rest are taken in priority
    order -- GPU/input, audio, Wi-Fi/Bluetooth, other -- skipping
    an item that does not fit and trying smaller later ones.
    Excluded items are listed so the GUI/CLI can show exactly what
    was left out. free_bytes=None means unconstrained.
    """
    oc_dir = Path(oc_dir)
    items = []
    for order, rel in enumerate(slim_oc_files(oc_dir, config)):
        parts = rel.parts
        if rel.name == "OpenCore.efi" and len(parts) == 1:
            kind, key, tier = "loader", rel.name, 0
        elif parts[0] == "Drivers":
            kind, key = "driver", str(rel.relative_to("Drivers"))
            tier = driver_tier(key)
        elif parts[0] == "ACPI":
            kind, key, tier = "acpi", str(rel.relative_to("ACPI")), 1
        else:
            kind, key = "kext", parts[1]
            tier = kext_tier(key)
        items.append((tier, order, SlimItem(
            rel=str(rel), size_bytes=tree_size(oc_dir / rel),
            tier=tier, kind=kind, key=key)))
    items.sort(key=lambda t: (t[0], t[1]))
    plan = SlimPlan(free_bytes=free_bytes if free_bytes is not None
                    else 1 << 62, reserve_bytes=reserve_bytes)
    budget = plan.free_bytes - reserve_bytes
    for _tier, _order, item in items:
        if item.tier == 0 or plan.bytes_needed + item.size_bytes <= budget:
            plan.included.append(item)
        else:
            plan.excluded.append(item)
    return plan


def apply_slim_exclusions(config: dict, plan: SlimPlan) -> list[str]:
    """Disable GG config entries whose files were trimmed out.

    The config must not reference files the ESP could not hold.
    Golden Gate essentials placed by the assembly (HaoExec) are
    never disabled here. Losing OpenCanopy falls back to the
    builtin picker. Mutates config; returns what was disabled.
    """
    disabled = []
    excluded_kexts = {i.key for i in plan.excluded if i.kind == "kext"}
    for entry in config.get("Kernel", {}).get("Add", []) or []:
        if not isinstance(entry, dict):
            continue
        top = str(entry.get("BundlePath", "")).split("/")[0]
        if top in excluded_kexts and top not in GG_KEXTS \
                and entry.get("Enabled", True):
            entry["Enabled"] = False
            disabled.append(top)
    excluded_drivers = {i.key for i in plan.excluded
                        if i.kind == "driver"}
    for entry in config.get("UEFI", {}).get("Drivers", []) or []:
        if isinstance(entry, dict) \
                and str(entry.get("Path", "")) in excluded_drivers \
                and entry.get("Enabled", True):
            entry["Enabled"] = False
            disabled.append(str(entry["Path"]))
            if Path(str(entry["Path"])).name == "OpenCanopy.efi":
                config.setdefault("Misc", {}).setdefault(
                    "Boot", {})["PickerMode"] = "Builtin"
    excluded_acpi = {i.key for i in plan.excluded if i.kind == "acpi"}
    for entry in config.get("ACPI", {}).get("Add", []) or []:
        if isinstance(entry, dict) \
                and str(entry.get("Path", "")) in excluded_acpi \
                and entry.get("Enabled", True):
            entry["Enabled"] = False
            disabled.append(str(entry["Path"]))
    return disabled


def disable_missing_gg_entries(config: dict, gg_dir: Path) -> list[str]:
    """Disable enabled GG entries whose files are not in the GG tree.

    Used when the tree already exists (re-generation / import):
    Tahoe entries that were never copied (or were trimmed) must not
    be referenced as enabled. HaoExec/VirtualSMC stay enabled --
    the assembly places them. Mutates config.
    """
    gg_dir = Path(gg_dir)
    disabled = []
    for entry in config.get("Kernel", {}).get("Add", []) or []:
        if not isinstance(entry, dict) or not entry.get("Enabled", True):
            continue
        top = str(entry.get("BundlePath", "")).split("/")[0]
        if top and top not in GG_KEXTS \
                and not (gg_dir / "Kexts" / top).exists():
            entry["Enabled"] = False
            disabled.append(top)
    for section, key, folder in (("UEFI", "Drivers", "Drivers"),
                                 ("ACPI", "Add", "ACPI")):
        for entry in config.get(section, {}).get(key, []) or []:
            if not isinstance(entry, dict) \
                    or not entry.get("Enabled", True):
                continue
            path = str(entry.get("Path", ""))
            if path and not (gg_dir / folder / path).exists():
                entry["Enabled"] = False
                disabled.append(path)
                if Path(path).name == "OpenCanopy.efi":
                    config.setdefault("Misc", {}).setdefault(
                        "Boot", {})["PickerMode"] = "Builtin"
    return disabled


# --- ESP cleanup (automatic space ensuring) -----------------------------
# Deletion candidates, in the order they are sacrificed. Never
# candidates: anything in Tahoe's tree except logs/junk/old config
# backups, the rEFInd shim/BOOT/refind trees, the kept original
# BOOTx64-OpenCore.efi, and enabled/referenced Golden Gate files.

@dataclass
class CleanupItem:
    path: str
    size_bytes: int
    category: str          # junk | log | gg-unreferenced | old-backup
    reason: str

    def render(self) -> str:
        return (f"{self.path} [{self.category}] "
                f"{self.size_bytes / 1048576:.1f}MiB -- {self.reason}")


@dataclass
class CleanupPlan:
    items: list[CleanupItem] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(i.size_bytes for i in self.items)

    def render(self) -> str:
        if not self.items:
            return "ESP掃除候補: なし"
        lines = [f"ESP掃除候補 (削除前に列挙、合計 "
                 f"{self.total_bytes / 1048576:.1f}MiB):"]
        lines += [f"  {i.render()}" for i in self.items]
        lines.append("  Tahoe起動に必要なものは候補に含まれません")
        return "\n".join(lines)


_JUNK_NAMES = {".DS_Store", ".fseventsd", ".Spotlight-V100", ".Trashes",
               "System Volume Information"}
_LOG_RE = re.compile(r"^opencore[-_].*\.txt$", re.IGNORECASE)


def _cleanup_item(path: Path, category: str, reason: str):
    if path.is_symlink() or not path.exists():
        return None
    return CleanupItem(path=str(path), size_bytes=tree_size(path),
                       category=category, reason=reason)


def esp_cleanup_plan(efi_dir: Path, keep_backups: int = 1) -> CleanupPlan:
    """Enumerate ESP deletion candidates; deletes nothing.

    Order is sacrifice order: macOS junk, OpenCore logs,
    unreferenced Golden Gate tree files, then old backups (the
    newest keep_backups of each kind are kept). Tahoe's tree only
    contributes junk/logs/old config backups -- its kexts, drivers,
    ACPI and Resources are never candidates, referenced or not.
    """
    efi_dir = Path(efi_dir)
    plan = CleanupPlan()
    if not efi_dir.is_dir():
        return plan
    seen = set()

    def add(item):
        if item and item.path not in seen:
            seen.add(item.path)
            plan.items.append(item)

    # Junk anywhere under EFI (not inside kext bundles: their
    # contents are Tahoe/GG boot material, leave them alone).
    for path in sorted(efi_dir.rglob("*")):
        if any(part.endswith(".kext") for part in path.parts):
            continue
        if path.name in _JUNK_NAMES or path.name.startswith("._"):
            add(_cleanup_item(path, "junk", "macOSのゴミファイル"))
    # OpenCore debug logs in EFI root and each OC tree, and at the
    # ESP root beside EFI/ (OpenCore writes opencore-*.txt there;
    # measured 2026-12-30: ~13MiB of them starved the ESP).
    folders = [efi_dir] + [d for d in efi_dir.iterdir()
                           if d.is_dir() and not d.is_symlink()]
    if efi_dir.name.upper() == "EFI" and efi_dir.parent.is_dir():
        folders.append(efi_dir.parent)
        for path in sorted(efi_dir.parent.iterdir()):
            if path.name in _JUNK_NAMES or path.name.startswith("._"):
                add(_cleanup_item(path, "junk",
                                  "ESPルートのmacOSゴミ"))
    for folder in folders:
        for path in sorted(folder.iterdir()):
            if path.is_file() and _LOG_RE.match(path.name):
                add(_cleanup_item(path, "log", "OpenCoreログ"))
    # Unreferenced Golden Gate tree files (GG tree only).
    gg_dir = _case_insensitive_child(efi_dir, GG_OC_DIR)
    if gg_dir is not None and not gg_dir.is_symlink():
        try:
            gg_config = plistlib.loads(
                (gg_dir / "config.plist").read_bytes())
        except Exception:
            gg_config = None
        if gg_config is not None:
            enabled_kexts = {str(e.get("BundlePath", "")).split("/")[0]
                             for e in gg_config.get("Kernel", {})
                             .get("Add", []) or []
                             if isinstance(e, dict)
                             and e.get("Enabled", True)}
            enabled_kexts |= set(GG_KEXTS)
            kexts_dir = gg_dir / "Kexts"
            if kexts_dir.is_dir():
                for bundle in sorted(kexts_dir.iterdir()):
                    if bundle.name not in enabled_kexts:
                        add(_cleanup_item(
                            bundle, "gg-unreferenced",
                            "GG configで無効/未参照のkext"))
            enabled_drivers = {Path(str(e.get("Path", ""))).name
                               for e in gg_config.get("UEFI", {})
                               .get("Drivers", []) or []
                               if isinstance(e, dict)
                               and e.get("Enabled", True)}
            drivers_dir = gg_dir / "Drivers"
            if drivers_dir.is_dir():
                for driver in sorted(drivers_dir.iterdir()):
                    if driver.is_file() \
                            and driver.name not in enabled_drivers:
                        add(_cleanup_item(
                            driver, "gg-unreferenced",
                            "GG configで無効/未参照のドライバ"))
            picker_external = gg_config.get("Misc", {}).get(
                "Boot", {}).get("PickerMode") == "External" \
                and "OpenCanopy.efi" in enabled_drivers
            for folder, reason in (
                    ("Tools", "GG側Toolsは標準で空"),
                    ("Audio", "GG側Audioは未使用"),
                    ("Resources", "Builtinピッカーでは不要")):
                if folder == "Resources" and picker_external:
                    continue
                target = gg_dir / folder
                if target.is_dir():
                    for child in sorted(target.iterdir()):
                        add(_cleanup_item(child, "gg-unreferenced",
                                          reason))
    # Old config backups per OC tree, newest kept.
    for name in (SHIM_OC_DIR, TAHOE_OC_DIR, GG_OC_DIR):
        folder = _case_insensitive_child(efi_dir, name)
        if folder is None or folder.is_symlink() or not folder.is_dir():
            continue
        backups = sorted(
            (p for p in folder.glob("config.plist.bak-*")
             if p.is_file() and not p.is_symlink()),
            key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[keep_backups:]:
            add(_cleanup_item(old, "old-backup",
                              "古いconfigバックアップ (最新は保持)"))
    # Whole-EFI backups beside EFI/ (backup_esp), newest kept.
    siblings = sorted(
        (p for p in efi_dir.parent.glob(f"{efi_dir.name}.bak-*")
         if p.is_dir() and not p.is_symlink()),
        key=lambda p: p.stat().st_mtime, reverse=True)
    for old in siblings[keep_backups:]:
        add(_cleanup_item(old, "old-backup",
                          "古いESP全体バックアップ (最新は保持)"))
    order = {"junk": 0, "log": 1, "gg-unreferenced": 2, "old-backup": 3}
    plan.items.sort(key=lambda i: (order[i.category], -i.size_bytes))
    return plan


@dataclass
class CleanupReport:
    planned: list[CleanupItem] = field(default_factory=list)
    deleted: list[CleanupItem] = field(default_factory=list)
    freed_bytes: int = 0
    needed_bytes: int = 0
    free_bytes: int = 0

    @property
    def sufficient(self) -> bool:
        return self.free_bytes + self.freed_bytes >= self.needed_bytes

    def lines(self) -> list[str]:
        rendered = self.render()
        return rendered.splitlines() if rendered else []

    def render(self) -> str:
        lines = []
        if self.planned:
            lines.append(CleanupPlan(self.planned).render())
        if self.deleted:
            lines.append(
                f"ESP自動掃除: {len(self.deleted)}件削除、"
                f"{self.freed_bytes / 1048576:.1f}MiB確保")
            lines += [f"  削除: {i.render()}" for i in self.deleted]
        return "\n".join(lines)


def _delete_cleanup_item(efi_dir: Path, item: CleanupItem) -> int:
    path = Path(item.path)
    # Re-validate scope at deletion time: inside EFI/, or a sibling
    # whole-EFI backup; never a link, never Tahoe boot material
    # (categories are the only ones esp_cleanup_plan produces).
    inside = efi_dir in path.parents
    sibling_backup = path.parent == efi_dir.parent \
        and path.name.startswith(f"{efi_dir.name}.bak-")
    esp_root_junk = path.parent == efi_dir.parent \
        and item.category in ("junk", "log")
    if not (inside or sibling_backup or esp_root_junk) \
            or path.is_symlink() \
            or item.category not in ("junk", "log", "gg-unreferenced",
                                     "old-backup"):
        raise ValueError(f"掃除対象として不正です: {item.path}")
    if not path.exists():
        return 0
    size = tree_size(path)
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()
    return size


def esp_cleanup_apply(efi_dir: Path, plan: CleanupPlan,
                      needed_bytes: int | None = None,
                      free_bytes: int = 0) -> CleanupReport:
    """Delete enumerated candidates, only as far as needed.

    With needed_bytes set, deletion stops once free+freed reaches
    it (backups are sacrificed last and kept when possible).
    """
    efi_dir = Path(efi_dir)
    report = CleanupReport(planned=list(plan.items),
                           needed_bytes=needed_bytes or 0,
                           free_bytes=free_bytes)
    for item in plan.items:
        if needed_bytes is not None and report.sufficient:
            break
        freed = _delete_cleanup_item(efi_dir, item)
        if freed or not Path(item.path).exists():
            report.deleted.append(item)
            report.freed_bytes += freed
    return report


def ensure_esp_space(efi_dir: Path, needed_bytes: int,
                     free_bytes: int | None = None) -> CleanupReport:
    """Automatic ESP space ensuring (standard behaviour).

    No-op when free space already suffices -- nothing is deleted
    speculatively. Otherwise the candidates are enumerated (in the
    report, for the GUI/CLI to show) and deleted in sacrifice
    order until the need is met or candidates run out; the caller
    then priority-trims whatever still does not fit.
    """
    efi_dir = Path(efi_dir)
    if free_bytes is None:
        free_bytes = shutil.disk_usage(efi_dir).free
    report = CleanupReport(needed_bytes=needed_bytes,
                           free_bytes=free_bytes)
    if free_bytes >= needed_bytes:
        return report
    plan = esp_cleanup_plan(efi_dir)
    return esp_cleanup_apply(efi_dir, plan, needed_bytes, free_bytes)


@dataclass
class EspAssessment:
    free_bytes: int
    slim_bytes: int
    full_bytes: int
    separate_fits: bool
    recommendation: str   # "separate" | "merge"
    refind_bytes: int = REFIND_ESP_BYTES
    cleanup_bytes: int = 0
    excluded: tuple = ()          # SlimItems priority-trimmed out

    def render(self) -> str:
        mib = 1024 * 1024
        text = (f"ESP free {self.free_bytes / mib:.0f}MiB; separate "
                f"(slim) needs {self.slim_bytes / mib:.0f}MiB + rEFInd "
                f"entry {self.refind_bytes / mib:.1f}MiB, full OC "
                f"copy would need {self.full_bytes / mib:.0f}MiB; "
                f"recommended config mode: {self.recommendation}")
        if self.cleanup_bytes:
            text += (f"; ESP自動掃除候補 "
                     f"{self.cleanup_bytes / mib:.1f}MiB"
                     " (ログ/旧バックアップ等、必要時のみ削除)")
        if self.excluded:
            text += "; 優先順位で除外: " + ", ".join(
                i.render() for i in self.excluded)
        return text


def assess_esp(efi_dir: Path, free_bytes: int,
               headroom_bytes: int = 8 * 1024 * 1024) -> EspAssessment:
    """Decide separate vs merge from measured ESP free space.

    Separate mode is preferred and now fits whenever essential +
    GPU/input fit after automatic cleanup (logs/old backups) and
    priority trimming of audio/Wi-Fi/Bluetooth/other; excluded
    items are named in the assessment. Merge is recommended only
    when even that core does not fit.
    """
    efi_dir = Path(efi_dir)
    tahoe_dir = tahoe_oc_dir(efi_dir)   # OC, or OC-Tahoe post-shim
    config = plistlib.loads((tahoe_dir / "config.plist").read_bytes())
    slim = slim_oc_size(tahoe_dir, config)
    full = tree_size(tahoe_dir)
    cleanup = esp_cleanup_plan(efi_dir).total_bytes
    # An existing GG tree already occupies its space: reinstall
    # reuses it, so it is not new demand (measured 2026-12-30:
    # ESP free 8MiB with GG tree present, preflight demanded the
    # full slim size again and refused the reinstall).
    gg_dir = efi_dir / GG_OC_DIR
    existing_gg = tree_size(gg_dir) if gg_dir.is_dir() else 0
    plan = slim_oc_plan(tahoe_dir, config,
                        free_bytes=free_bytes + cleanup
                        + existing_gg,
                        reserve_bytes=REFIND_ESP_BYTES + headroom_bytes)
    fits = plan.fits
    return EspAssessment(free_bytes=free_bytes, slim_bytes=slim,
                         full_bytes=full, separate_fits=fits,
                         recommendation="separate" if fits else "merge",
                         cleanup_bytes=cleanup,
                         excluded=tuple(plan.excluded))


def copy_slim_oc_tree(oc_dir: Path, gg_dir: Path, config: dict,
                      plan: SlimPlan | None = None) -> int:
    """Copy the slim plan's included files; returns bytes copied."""
    oc_dir, gg_dir = Path(oc_dir), Path(gg_dir)
    if plan is None:
        plan = slim_oc_plan(oc_dir, config)
    copied = 0
    for item in plan.included:
        src, dst = oc_dir / item.rel, gg_dir / item.rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        copied += tree_size(src)
    return copied
