"""Merge Golden Gate entries into the existing OpenCore config.plist.

The existing ESP already boots Tahoe on this machine; it must keep doing
so. So this never regenerates an EFI (that is what OpCore-Simplify does,
and it is a reference for hardware detection / property values only).
Instead it merges, preserving every existing entry:

- Golden Gate kexts are added with MinKernel=27.0.0 so Tahoe (Darwin 25)
  never loads them; adding twice is a no-op (idempotent).
- The AppleIntelCPUPowerManagement pair is disabled and
  DummyPowerManagement is turned on (the LSM fixups: AICPM stalls the
  Darwin 27 boot, DummyPowerManagement boots cleanly).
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
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

MIN_KERNEL = "27.0.0"   # Darwin 27 = Golden Gate; Tahoe is Darwin 25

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

    quirks = kernel.setdefault("Quirks", {})
    if quirks.get("DummyPowerManagement") is not True:
        quirks["DummyPowerManagement"] = True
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
CHAINLOAD_PATH = "EFI\\OC-GoldenGate\\OpenCore.efi"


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
    entries = config.get("Misc", {}).get("Entries", [])
    config.setdefault("Misc", {})["Entries"] = [
        e for e in entries
        if not (isinstance(e, dict) and e.get("Path") == CHAINLOAD_PATH)]
    return config, report


def add_chainload_entry(config: dict) -> tuple[dict, bool]:
    """Add the Golden Gate chainload entry to Tahoe's config.

    This is the only change separate mode makes to Tahoe's config, and
    it is optional (a UEFI boot entry for OC-GoldenGate/OpenCore.efi
    works instead). Idempotent: an existing entry is left as is.
    """
    merged = copy.deepcopy(config)
    entries = merged.setdefault("Misc", {}).setdefault("Entries", [])
    if any(isinstance(e, dict) and e.get("Path") == CHAINLOAD_PATH
           for e in entries):
        return merged, False
    entries.append({
        "Name": "Golden Gate",
        "Path": CHAINLOAD_PATH,
        "Arguments": "",
        "Flavour": "Auto",
        "Enabled": True,
        "Auxiliary": False,
        "TextMode": False,
        "Comment": "GoldenGate Patcher: chainload dedicated OpenCore",
    })
    return merged, True


def install_separate_config(efi_dir: Path,
                            gpu_family: str = "generic-software",
                            gpu_device_id: int | None = None,
                            add_entry: bool = True,
                            backup: bool = True) -> SeparateReport:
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

    gg_dir = efi_dir / GG_OC_DIR
    if not gg_dir.exists():
        shutil.copytree(efi_dir / "OC", gg_dir)
        report.copied_oc_tree = True

    tahoe_config = plistlib.loads(tahoe_config_path.read_bytes())
    gg_config, report.merge = make_golden_gate_config(
        tahoe_config, gpu_family, gpu_device_id)
    gg_config_path = gg_dir / "config.plist"
    gg_config_path.write_bytes(plistlib.dumps(gg_config))
    report.gg_config = str(gg_config_path)

    if add_entry:
        merged, added = add_chainload_entry(tahoe_config)
        if added:
            tahoe_config_path.write_bytes(plistlib.dumps(merged))
        report.chainload_added = added
    return report
