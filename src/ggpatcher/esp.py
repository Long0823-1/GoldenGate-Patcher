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
- "separate" (recommended): Tahoe's EFI/OC/config.plist is left alone
  except for one optional chainload entry; Golden Gate gets its own
  OpenCore tree at EFI/OC-GoldenGate/ with a dedicated config. No
  MinKernel gating is needed there, and Tahoe's boot path cannot be
  broken by a Golden Gate kext.
- "merge": the merge_config path above, one config for both systems,
  Golden Gate kexts gated by MinKernel=27.0.0.

Either way NVRAM variables (boot-args, csr-active-config) are shared
between the two systems -- they live in firmware, not in config.plist --
and the SMBIOS identity must stay identical, or iServices and the
volume ownership see two different Macs.
"""
from __future__ import annotations

import copy
import plistlib
import shutil
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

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

# Kexts Golden Gate needs injected by OpenCore. Bundle paths are relative
# to EFI/OC/Kexts, as in the hao generic ESP.
GG_KEXTS = (
    "HaoExec.kext",
    "VirtualSMC.kext",
)

AICPM_BUNDLES = (
    "AppleIntelCPUPowerManagement.kext",
    "AppleIntelCPUPowerManagementClient.kext",
)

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
    if not (esp_dir / "OC" / "config.plist").is_file() \
            and not (esp_dir / "EFI" / "OC" / "config.plist").is_file():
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
    config_path.write_bytes(plistlib.dumps(merged))
    return report


# --- separate mode -----------------------------------------------------

GG_OC_DIR = "OC-GoldenGate"
# Legacy relative path. OpenCore Misc>Entries take *device paths*, not
# file paths: an entry with this value shows in the picker but
# selecting it returns straight to the picker (measured on IdeaPad
# 320, 2026-12-30). Kept only to recognise and rewrite old entries.
CHAINLOAD_PATH = "EFI\\OC-GoldenGate\\OpenCore.efi"
BLESS_OVERRIDE_PATH = "\\EFI\\OC-GoldenGate\\OpenCore.efi"


def chainload_device_path(partition_index: int, partition_guid: str,
                          offset_bytes: int, size_bytes: int,
                          pci_path: str = "PciRoot(0x0)/Pci(0x17,0x0)"
                                          "/Sata(0x0,0x0,0x0)",
                          block_size: int = 512) -> str:
    """UEFI device path of EFI/OC-GoldenGate/OpenCore.efi on the ESP.

    partition_guid/offset/size come from `diskutil info -plist` on
    the ESP (DiskUUID, PartitionMapPartitionOffset, IOKitSize).
    The SATA node must match the firmware's own device path exactly:
    on IdeaPad 320 the boot-device-path carries Sata(0x0,0x0,0x0)
    (port-multiplier port 0, not the 0xFFFF in many examples), and
    0xFFFF made LoadImage fail with Not Found (2026-12-30).
    """
    return (f"{pci_path}/HD({partition_index},GPT,{partition_guid},"
            f"0x{offset_bytes // block_size:X},"
            f"0x{size_bytes // block_size:X})"
            r"/\EFI\OC-GoldenGate\OpenCore.efi")


def golden_gate_oc_problems(efi_dir: Path) -> list[str]:
    """Why EFI/OC-GoldenGate is not a safe assembly write target.

    Mirrors hao-assemble's container-target guard (hao-patcher
    31b86234): on the shared ESP every OpenCore post writes
    EFI/OC-GoldenGate and nothing else, so before assembly that
    directory must already exist as its own real directory with a
    config.plist, distinct from Tahoe's EFI/OC. A missing directory,
    a link/alias of EFI/OC, or a missing config would leave posts
    nowhere safe to write (2026-12-30 sixth failure: posts wrote
    Tahoe's EFI/OC).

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
                "先に用意してください。Tahoe側EFI/OCへは書きません)。"]
    if stat_mod.S_ISLNK(gg_stat.st_mode) \
            or not stat_mod.S_ISDIR(gg_stat.st_mode):
        return [f"EFI/{GG_OC_DIR} が実ディレクトリではありません "
                "(リンク/別名経由ではTahoe側EFI/OCを書き換える"
                "恐れがあるため組立を停止します)。"]
    try:
        cfg_stat = (gg / "config.plist").lstat()
    except OSError:
        cfg_stat = None
    if cfg_stat is None or not stat_mod.S_ISREG(cfg_stat.st_mode):
        return [f"EFI/{GG_OC_DIR}/config.plist がありません "
                "(通常ファイルでない場合を含む)。組立を停止します。"]
    tahoe = efi_dir / "OC"
    try:
        tahoe_stat = tahoe.lstat()
    except OSError:
        tahoe_stat = None
    if tahoe_stat is not None and os.path.samestat(gg_stat, tahoe_stat):
        return [f"EFI/{GG_OC_DIR} がTahoe側EFI/OCと同一です。"
                "Tahoeの設定を書き換えないため組立を停止します。"]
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
    chainload_added: bool = False
    backup: str = ""
    merge: MergeReport = field(default_factory=MergeReport)


def make_golden_gate_config(tahoe_config: dict,
                            gpu_family: str = "generic-software",
                            gpu_device_id: int | None = None,
                            kexts: tuple[str, ...] = GG_KEXTS,
                            ) -> tuple[dict, MergeReport]:
    """Dedicated Golden Gate config, cloned from Tahoe's.

    Cloning keeps the SMBIOS identity, ACPI patches and hardware kexts
    that already work on this machine identical between the systems.
    Golden Gate kexts need no MinKernel gate here: this config only
    ever boots Golden Gate. The chainload entry (if the clone carries
    one) is removed so Golden Gate does not offer to boot itself.
    """
    config, report = merge_config(tahoe_config, gpu_family, gpu_device_id,
                                  kexts=kexts, min_kernel="")
    # Slim tree: Tools are not copied, so do not reference them.
    config.setdefault("Misc", {})["Tools"] = []
    entries = config.get("Misc", {}).get("Entries", [])
    config.setdefault("Misc", {})["Entries"] = [
        e for e in entries
        if not (isinstance(e, dict)
                and str(e.get("Path", "")).endswith(
                    "OC-GoldenGate\\OpenCore.efi"))]
    # The dedicated OpenCore must not fight Tahoe's over the firmware
    # boot order or the default entry.
    config["Misc"].setdefault("Boot", {})["LauncherOption"] = "Disabled"
    config["Misc"].setdefault("Security", {})["AllowSetDefault"] = False
    # Two OpenCore instances on one ESP must not share an instance
    # identifier: with the key absent both default to the same
    # identity and the chainloaded instance returns straight to the
    # first picker (measured on IdeaPad 320, 2026-12-30).
    config["Misc"]["Boot"]["InstanceIdentifier"] = "GoldenGate"
    # Keep the picker to the systems themselves; Recovery (dmg) and
    # tools stay behind the spacebar (measured clutter, 2026-12-30).
    config["Misc"]["Boot"]["HideAuxiliary"] = True
    return config, report


def add_chainload_entry(config: dict,
                        device_path: str | None = None,
                        ) -> tuple[dict, bool]:
    """Add the Golden Gate chainload entry to Tahoe's config.

    This is the only change separate mode makes to Tahoe's config, and
    it is optional (a UEFI boot entry for OC-GoldenGate/OpenCore.efi
    works instead). Misc>Entries take device paths, so device_path
    (see chainload_device_path) is required for the entry to actually
    launch. A BlessOverride for OC-GoldenGate is deliberately not
    added (and an existing one is removed): it surfaces in the
    picker as a confusing extra "EFI" entry (measured on IdeaPad
    320, 2026-12-30). Tahoe's instance identifier is set when absent
    so it cannot collide with the Golden Gate instance. A legacy
    relative entry is rewritten in place. Idempotent.
    """
    merged = copy.deepcopy(config)
    misc = merged.setdefault("Misc", {})
    entries = misc.setdefault("Entries", [])
    changed = False
    existing = [e for e in entries if isinstance(e, dict)
                and str(e.get("Path", "")).endswith(
                    "OC-GoldenGate\\OpenCore.efi")]
    if device_path:
        if existing:
            for e in existing:
                if e.get("Path") != device_path:
                    e["Path"] = device_path
                    changed = True
        else:
            entries.append({
                "Name": "Golden Gate",
                "Path": device_path,
                "Arguments": "",
                "Flavour": "Auto",
                "Enabled": True,
                "Auxiliary": False,
                "TextMode": False,
                "Comment": "GoldenGate Patcher: chainload dedicated "
                           "OpenCore",
            })
            changed = True
    overrides = misc.setdefault("BlessOverride", [])
    kept = [o for o in overrides if o != BLESS_OVERRIDE_PATH]
    if kept != overrides:
        misc["BlessOverride"] = kept
        changed = True
    boot = misc.setdefault("Boot", {})
    if boot.get("InstanceIdentifier") in (None, "", "GoldenGate"):
        boot["InstanceIdentifier"] = "Tahoe"
        changed = True
    if boot.get("HideAuxiliary") is not True:
        boot["HideAuxiliary"] = True
        changed = True
    return merged, changed


def install_separate_config(efi_dir: Path,
                            gpu_family: str = "generic-software",
                            gpu_device_id: int | None = None,
                            add_entry: bool = True,
                            backup: bool = True,
                            esp_device_path: str | None = None,
                            ) -> SeparateReport:
    """Create EFI/OC-GoldenGate/ beside the untouched Tahoe OpenCore.

    efi_dir is the EFI folder containing OC/config.plist. The OC tree
    is copied once (drivers, tools, hardware kexts); the Golden Gate
    kext bundles themselves are placed by the assembly, this only
    writes configuration. Re-running updates the GG config in place
    and does not duplicate the chainload entry.
    """
    efi_dir = Path(efi_dir)
    tahoe_config_path = efi_dir / "OC" / "config.plist"
    if not tahoe_config_path.is_file():
        raise FileNotFoundError(f"no OpenCore config at {tahoe_config_path}")
    report = SeparateReport()
    if backup:
        report.backup = str(backup_esp(efi_dir))

    tahoe_config = plistlib.loads(tahoe_config_path.read_bytes())
    gg_dir = efi_dir / GG_OC_DIR
    if not gg_dir.exists():
        # Slim copy only: a full OC duplicate does not fit a typical
        # 100MiB ESP that already holds Tahoe's OpenCore.
        copy_slim_oc_tree(efi_dir / "OC", gg_dir, tahoe_config)
        report.copied_oc_tree = True

    gg_config, report.merge = make_golden_gate_config(
        tahoe_config, gpu_family, gpu_device_id)
    gg_config_path = gg_dir / "config.plist"
    gg_config_path.write_bytes(plistlib.dumps(gg_config))
    report.gg_config = str(gg_config_path)

    if add_entry:
        merged, added = add_chainload_entry(tahoe_config,
                                           esp_device_path)
        if added:
            tahoe_config_path.write_bytes(plistlib.dumps(merged))
        report.chainload_added = added
    return report


# --- ESP space / slim separate tree ------------------------------------
# Measured on IdeaPad 320 (2026-12-29): ESP disk0s2 is 97MiB with
# 35MiB free and the existing OC tree alone is 52M, so copying the
# whole OC tree for separate mode does not fit. The slim tree copies
# only what the Golden Gate config actually references: OpenCore.efi,
# enabled UEFI drivers, enabled ACPI tables and enabled kext bundles
# (minus the disabled AICPM pair). Resources/Tools/Audio and disabled
# or unreferenced files stay behind.

def _enabled_paths(entries, key):
    return [str(e[key]) for e in entries or []
            if isinstance(e, dict) and e.get("Enabled", True) and e.get(key)]


def slim_oc_files(oc_dir: Path, config: dict) -> list[Path]:
    """Files (relative to oc_dir) the slim GG tree needs."""
    oc_dir = Path(oc_dir)
    wanted = ["OpenCore.efi"]
    wanted += [f"Drivers/{p}" for p in _enabled_paths(
        config.get("UEFI", {}).get("Drivers"), "Path")]
    wanted += [f"ACPI/{p}" for p in _enabled_paths(
        config.get("ACPI", {}).get("Add"), "Path")]
    for bundle in _enabled_paths(config.get("Kernel", {}).get("Add"),
                                 "BundlePath"):
        if any(bundle.endswith(a) for a in AICPM_BUNDLES):
            continue  # disabled for Golden Gate; do not copy
        wanted.append(f"Kexts/{bundle}")
    return [Path(w) for w in dict.fromkeys(wanted)
            if (oc_dir / w).exists()]


def tree_size(path: Path) -> int:
    path = Path(path)
    if path.is_file():
        return path.stat().st_size
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def slim_oc_size(oc_dir: Path, config: dict) -> int:
    return sum(tree_size(Path(oc_dir) / rel)
               for rel in slim_oc_files(oc_dir, config))


@dataclass
class EspAssessment:
    free_bytes: int
    slim_bytes: int
    full_bytes: int
    separate_fits: bool
    recommendation: str   # "separate" | "merge"

    def render(self) -> str:
        mib = 1024 * 1024
        return (f"ESP free {self.free_bytes / mib:.0f}MiB; separate "
                f"(slim) needs {self.slim_bytes / mib:.0f}MiB, full OC "
                f"copy would need {self.full_bytes / mib:.0f}MiB; "
                f"recommended config mode: {self.recommendation}")


def assess_esp(efi_dir: Path, free_bytes: int,
               headroom_bytes: int = 8 * 1024 * 1024) -> EspAssessment:
    """Decide separate vs merge from measured ESP free space.

    Separate mode is preferred, but only when the slim tree fits with
    headroom left for config backups; otherwise merge mode (one
    config, a few kexts added) is the recommendation.
    """
    efi_dir = Path(efi_dir)
    config = plistlib.loads((efi_dir / "OC" / "config.plist").read_bytes())
    slim = slim_oc_size(efi_dir / "OC", config)
    full = tree_size(efi_dir / "OC")
    fits = slim + headroom_bytes <= free_bytes
    return EspAssessment(free_bytes=free_bytes, slim_bytes=slim,
                         full_bytes=full, separate_fits=fits,
                         recommendation="separate" if fits else "merge")


def copy_slim_oc_tree(oc_dir: Path, gg_dir: Path, config: dict) -> int:
    """Copy only slim_oc_files into gg_dir; returns bytes copied."""
    oc_dir, gg_dir = Path(oc_dir), Path(gg_dir)
    copied = 0
    for rel in slim_oc_files(oc_dir, config):
        src, dst = oc_dir / rel, gg_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        copied += tree_size(src)
    return copied
