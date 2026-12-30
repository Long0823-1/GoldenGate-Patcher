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
  So EFI/BOOT/BOOTx64.efi becomes rEFInd 0.14.2 (fetched from the
  official SourceForge release at install time, SHA256-verified
  before any ESP write; the original BOOTx64.efi is kept beside it
  as BOOTx64-OpenCore.efi so the entry can be restored), with
  EFI/refind/refind.conf offering "macOS Tahoe"
  (/EFI/OC/OpenCore.efi, the default) and "Golden Gate"
  (/EFI/OC-GoldenGate/OpenCore.efi). Tahoe's config gets no
  chainload entry -- an existing one (and its BlessOverride) is
  removed -- and its LauncherOption is disabled so Tahoe's OpenCore
  cannot overwrite the rEFInd BOOTx64.efi on boot.
- "merge": the merge_config path above, one config for both systems,
  Golden Gate kexts gated by MinKernel=27.0.0.

Either way NVRAM variables (boot-args, csr-active-config) are shared
between the two systems -- they live in firmware, not in config.plist --
and the SMBIOS identity must stay identical, or iServices and the
volume ownership see two different Macs.
"""
from __future__ import annotations

import copy
import hashlib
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
# ESP space the entry needs: BOOTx64.efi + refind/refind_x64.efi
# (the same binary twice) plus refind.conf.
REFIND_ESP_BYTES = 2 * REFIND_EFI_SIZE + 4096
REFIND_TIMEOUT = 5
REFIND_DEFAULT = "macOS Tahoe"
REFIND_ENTRIES = (
    ("macOS Tahoe", "/EFI/OC/OpenCore.efi"),
    ("Golden Gate", "/EFI/OC-GoldenGate/OpenCore.efi"),
)
BOOT_RETREAT_NAME = "BOOTx64-OpenCore.efi"


def refind_conf() -> str:
    """EFI/refind/refind.conf: manual entries only, Tahoe default."""
    lines = [
        "# GoldenGate Patcher: rEFInd is the boot entry because",
        "# OpenCore cannot chainload OpenCore (Nested ReRun /",
        "# StartImage Already started, measured 2026-12-30).",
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
    retreat_path: str = f"EFI/BOOT/{BOOT_RETREAT_NAME}"
    refind_path: str = "EFI/refind/refind_x64.efi"
    conf_path: str = "EFI/refind/refind.conf"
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
            f"  {self.boot_path} = rEFInd (original kept as "
            f"{self.retreat_path}, restorable)",
            f"  {self.refind_path} + {self.conf_path} "
            f"(timeout {self.timeout}, default \"{self.default}\", "
            "scanfor manual)",
            f"  menu: {menu}",
            "  Tahoe config: no chainload entry (existing chainload "
            "entry / BlessOverride removed, LauncherOption "
            "disabled so OpenCore cannot overwrite BOOTx64.efi)",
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
    retreated: bool = False        # original BOOTx64.efi kept aside
    retreat_path: str = ""
    boot_path: str = ""
    refind_path: str = ""
    conf_path: str = ""
    tahoe_config_changed: bool = False


def _case_insensitive_child(directory: Path, name: str) -> Path | None:
    """Existing child matching name case-insensitively (FAT ESP)."""
    if not directory.is_dir():
        return None
    for child in directory.iterdir():
        if child.name.lower() == name.lower():
            return child
    return None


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
    """Tahoe config changes the rEFInd entry needs, and no others.

    Legacy chainload entries are removed, and LauncherOption is
    disabled: with Full/System, Tahoe's OpenCore rewrites
    EFI/BOOT/BOOTx64.efi with its own launcher on boot, which would
    silently replace the rEFInd entry. Everything else (SMBIOS,
    kexts, ACPI, NVRAM) is left exactly as Tahoe boots with it.
    """
    merged, changed = remove_chainload_entry(config)
    boot = merged.setdefault("Misc", {}).setdefault("Boot", {})
    if boot.get("LauncherOption") != "Disabled":
        boot["LauncherOption"] = "Disabled"
        changed = True
    return merged, changed


def install_refind(efi_dir: Path, refind_efi: bytes) -> RefindReport:
    """Install rEFInd as EFI/BOOT/BOOTx64.efi on an ESP EFI tree.

    The pinned binary is verified before any write, both OpenCore
    loaders the menu points at must already exist, and the original
    BOOTx64.efi is copied to BOOTx64-OpenCore.efi first (never
    overwritten: a differing retreat already present is a refusal),
    so restore_refind_entry can put it back. refind.conf and
    EFI/refind/refind_x64.efi are written before BOOTx64.efi is
    replaced, so an interruption leaves the old entry bootable.
    Tahoe's config is prepared (chainload removed, LauncherOption
    disabled). Idempotent.
    """
    verify_refind_efi(refind_efi)
    efi_dir = Path(efi_dir)
    for loader in ("OC/OpenCore.efi", f"{GG_OC_DIR}/OpenCore.efi"):
        if not (efi_dir / loader).is_file():
            raise FileNotFoundError(
                f"menu loader EFI/{loader} is missing; refusing to "
                "install a rEFInd entry that points at nothing")
    boot_dir = _case_insensitive_child(efi_dir, "BOOT") or efi_dir / "BOOT"
    boot_path = (_case_insensitive_child(boot_dir, "BOOTx64.efi")
                 or boot_dir / "BOOTx64.efi")
    retreat_path = boot_dir / BOOT_RETREAT_NAME
    refind_dir = efi_dir / "refind"
    report = RefindReport(
        boot_path=str(boot_path), retreat_path=str(retreat_path),
        refind_path=str(refind_dir / "refind_x64.efi"),
        conf_path=str(refind_dir / "refind.conf"))

    current = boot_path.read_bytes() if boot_path.is_file() else None
    already = current is not None and _sha256(current) == REFIND_EFI_SHA256
    if current is not None and not already \
            and retreat_path.is_file() \
            and retreat_path.read_bytes() != current:
        raise FileExistsError(
            f"{retreat_path} already exists and differs from the "
            "current BOOTx64.efi; refusing to overwrite the kept "
            "original. Resolve it by hand, then re-run.")

    boot_dir.mkdir(parents=True, exist_ok=True)
    refind_dir.mkdir(parents=True, exist_ok=True)
    if current is not None and not already \
            and not retreat_path.is_file():
        shutil.copy2(boot_path, retreat_path)
        report.retreated = True
    (refind_dir / "refind_x64.efi").write_bytes(refind_efi)
    (refind_dir / "refind.conf").write_text(refind_conf())
    if not already:
        boot_path.write_bytes(refind_efi)
    report.installed = True
    report.already_installed = already

    tahoe_config_path = efi_dir / "OC" / "config.plist"
    if tahoe_config_path.is_file():
        config = plistlib.loads(tahoe_config_path.read_bytes())
        prepared, changed = prepare_tahoe_config_for_refind(config)
        if changed:
            tahoe_config_path.write_bytes(plistlib.dumps(prepared))
        report.tahoe_config_changed = changed
    return report


def restore_refind_entry(efi_dir: Path) -> Path:
    """Put the kept original BOOTx64-OpenCore.efi back as BOOTx64.efi.

    Refuses when there is no retreat, or when the current
    BOOTx64.efi is not the pinned rEFInd (something else replaced
    the entry; do not clobber it). The retreat and EFI/refind/ are
    left in place.
    """
    efi_dir = Path(efi_dir)
    boot_dir = _case_insensitive_child(efi_dir, "BOOT") or efi_dir / "BOOT"
    boot_path = (_case_insensitive_child(boot_dir, "BOOTx64.efi")
                 or boot_dir / "BOOTx64.efi")
    retreat_path = boot_dir / BOOT_RETREAT_NAME
    if not retreat_path.is_file():
        raise FileNotFoundError(
            f"no kept original at {retreat_path}; nothing to restore")
    if boot_path.is_file() \
            and _sha256(boot_path.read_bytes()) != REFIND_EFI_SHA256:
        raise ValueError(
            f"{boot_path} is not the pinned rEFInd entry; refusing "
            "to overwrite it")
    shutil.copy2(retreat_path, boot_path)
    return boot_path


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
    chainload_removed: bool = False
    tahoe_config_changed: bool = False
    backup: str = ""
    merge: MergeReport = field(default_factory=MergeReport)
    # The rEFInd entry plan always; the install report only when the
    # verified binary was handed in (fetch_refind at install time).
    refind_plan: RefindPlan = field(default_factory=refind_plan)
    refind: RefindReport | None = None


def make_golden_gate_config(tahoe_config: dict,
                            gpu_family: str = "generic-software",
                            gpu_device_id: int | None = None,
                            kexts: tuple[str, ...] = GG_KEXTS,
                            ) -> tuple[dict, MergeReport]:
    """Dedicated Golden Gate config, cloned from Tahoe's.

    Cloning keeps the SMBIOS identity, ACPI patches and hardware kexts
    that already work on this machine identical between the systems.
    Golden Gate kexts need no MinKernel gate here: this config only
    ever boots Golden Gate. A legacy chainload entry (if the clone
    carries one) is removed: rEFInd selects between the two
    OpenCores, neither picker offers the other system.
    """
    config, report = merge_config(tahoe_config, gpu_family, gpu_device_id,
                                  kexts=kexts, min_kernel="")
    # Slim tree: Tools are not copied, so do not reference them.
    config.setdefault("Misc", {})["Tools"] = []
    config, _ = remove_chainload_entry(config)
    # The dedicated OpenCore must not fight rEFInd / Tahoe's over the
    # firmware boot order, the default entry, or BOOTx64.efi.
    config["Misc"].setdefault("Boot", {})["LauncherOption"] = "Disabled"
    config["Misc"].setdefault("Security", {})["AllowSetDefault"] = False
    # Distinct instance identity from Tahoe's OpenCore, so the two
    # instances on one ESP never share NVRAM/picker state. (This did
    # not make chainload work -- Nested ReRun is unconditional --
    # which is why rEFInd is the entry.)
    config["Misc"]["Boot"]["InstanceIdentifier"] = "GoldenGate"
    # Keep the picker to the systems themselves; Recovery (dmg) and
    # tools stay behind the spacebar (measured clutter, 2026-12-30).
    config["Misc"]["Boot"]["HideAuxiliary"] = True
    return config, report


def install_separate_config(efi_dir: Path,
                            gpu_family: str = "generic-software",
                            gpu_device_id: int | None = None,
                            backup: bool = True,
                            refind_efi: bytes | None = None,
                            ) -> SeparateReport:
    """Create EFI/OC-GoldenGate/ beside the Tahoe OpenCore.

    efi_dir is the EFI folder containing OC/config.plist. The OC tree
    is copied once (slim: only what the config references); the
    Golden Gate kext bundles themselves are placed by the assembly,
    this only writes configuration. Tahoe's config is prepared for
    the rEFInd entry (legacy chainload entry / BlessOverride
    removed, LauncherOption disabled) and otherwise untouched. When
    refind_efi (the SHA256-verified binary from fetch_refind) is
    given, the rEFInd entry is installed as well; without it the
    report carries the plan only and BOOTx64.efi is not touched.
    Re-running is idempotent.
    """
    efi_dir = Path(efi_dir)
    tahoe_config_path = efi_dir / "OC" / "config.plist"
    if not tahoe_config_path.is_file():
        raise FileNotFoundError(f"no OpenCore config at {tahoe_config_path}")
    if refind_efi is not None:
        verify_refind_efi(refind_efi)   # refuse before any write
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

    _, report.chainload_removed = remove_chainload_entry(tahoe_config)
    prepared, changed = prepare_tahoe_config_for_refind(tahoe_config)
    if changed:
        tahoe_config_path.write_bytes(plistlib.dumps(prepared))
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
    refind_bytes: int = REFIND_ESP_BYTES

    def render(self) -> str:
        mib = 1024 * 1024
        return (f"ESP free {self.free_bytes / mib:.0f}MiB; separate "
                f"(slim) needs {self.slim_bytes / mib:.0f}MiB + rEFInd "
                f"entry {self.refind_bytes / mib:.1f}MiB, full OC "
                f"copy would need {self.full_bytes / mib:.0f}MiB; "
                f"recommended config mode: {self.recommendation}")


def assess_esp(efi_dir: Path, free_bytes: int,
               headroom_bytes: int = 8 * 1024 * 1024) -> EspAssessment:
    """Decide separate vs merge from measured ESP free space.

    Separate mode is preferred, but only when the slim tree plus the
    rEFInd entry fits with headroom left for config backups;
    otherwise merge mode (one config, a few kexts added) is the
    recommendation.
    """
    efi_dir = Path(efi_dir)
    config = plistlib.loads((efi_dir / "OC" / "config.plist").read_bytes())
    slim = slim_oc_size(efi_dir / "OC", config)
    full = tree_size(efi_dir / "OC")
    fits = slim + REFIND_ESP_BYTES + headroom_bytes <= free_bytes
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
