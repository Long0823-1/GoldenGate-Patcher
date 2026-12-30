"""Import the working Tahoe OpenCore configuration into Golden Gate.

Final goal (user, 2026-12-30): once Golden Gate boots, reuse the
configuration that already boots Tahoe on this machine -- its kexts
and ACPI tables -- by copying selected entries into the Golden Gate
OpenCore tree (EFI/OC-GoldenGate/), instead of maintaining a second
hand-tuned config. The Wi-Fi kext is selectable, with candidates
inferred from the Tahoe setup.

Safety rules, same as everywhere else in this product:

- Tahoe's tree (EFI/OC-Tahoe in separate mode once the rEFInd
  shim layout is applied, EFI/OC before that) is read-only here.
  Nothing writes to it.
- Before any copy, the whole ESP tree is backed up (tar, outside the
  ESP -- the ESP itself rarely has room for a second copy).
- ESP free space is assessed first; if the selection does not fit,
  the shortfall and the largest candidates to drop are reported and
  nothing is written.
- Golden Gate essentials (HaoExec, VirtualSMC) are never replaced by
  Tahoe copies; a conflict is reported, not silently resolved.
- Kexts Golden Gate must not load (the AICPM pair) are excluded.
- Entries whose MaxKernel is below Darwin 27 cannot load on Golden
  Gate; selecting one is reported as a conflict.
- Applying is idempotent: re-running copies/updates in place and
  does not duplicate config entries.

Measured on IdeaPad 320 (2026-12-30): Tahoe config has 32 kext
entries (ForbiddenItlwm 16.4MiB enabled MinKernel 25.0.0,
IntelBluetoothFirmware 11.2MiB, SimpleHDA 8.0MiB, VoodooI2C family,
SSDT-TPD0/GPRW/PTS among 13 ACPI entries); the GG slim tree already
carries most small kexts and all ACPI, with the three big ones
present in config but disabled and not copied. ESP free ~27MiB.
"""
from __future__ import annotations

import copy
import plistlib
import shutil
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

from .esp import (AICPM_BUNDLES, GG_KEXTS, GG_OC_DIR,
                  fix_dummy_power_management, tahoe_oc_dir, tree_size)

GG_DARWIN = (27, 0, 0)

# Wi-Fi kexts known to the itlwm family and friends. "present" is
# filled from the Tahoe tree; candidates not present are still shown
# (marked as needing to be obtained) because the user may prefer a
# different one than Tahoe currently uses.
WIFI_KEXTS = {
    "ForbiddenItlwm.kext": {
        "label": "ForbiddenItlwm",
        "note": "itlwm系。Tahoe実働構成で有効なら第一候補",
        "companion": "HeliPort要否は版によるため要確認",
    },
    "AirportItlwm.kext": {
        "label": "AirportItlwm",
        "note": "ネイティブWi-Fiとして見えるitlwm系。macOS版ごとの"
                "ビルドが必要",
        "companion": "HeliPort不要",
    },
    "itlwm.kext": {
        "label": "itlwm",
        "note": "汎用itlwm",
        "companion": "HeliPortが必要",
    },
    "AirportBrcmFixup.kext": {
        "label": "AirportBrcmFixup",
        "note": "Broadcom用。Intel無線では使わない",
        "companion": "Lilu必須",
    },
}
WIFI_NONE = "none"


def _kernel_tuple(value: str):
    parts = []
    for piece in str(value or "").split("."):
        if not piece.isdigit():
            return None
        parts.append(int(piece))
    return tuple(parts) if parts else None


@dataclass
class KextEntry:
    bundle: str
    enabled: bool
    min_kernel: str = ""
    max_kernel: str = ""
    size_bytes: int = 0
    present: bool = False
    in_gg_config: bool = False
    in_gg_tree: bool = False
    wifi: bool = False

    @property
    def top_bundle(self) -> str:
        """Top-level .kext dir a (plugin) BundlePath lives in."""
        return self.bundle.split("/")[0]

    @property
    def excluded_reason(self) -> str:
        if any(self.bundle.endswith(a) for a in AICPM_BUNDLES):
            return "Golden Gateでは無効化必須 (AICPM)"
        if self.top_bundle in GG_KEXTS:
            return "Golden Gate必須kextのためGG側を維持"
        maxk = _kernel_tuple(self.max_kernel)
        if maxk and maxk < GG_DARWIN:
            return f"MaxKernel {self.max_kernel} < 27.0.0 でGGでは読込不可"
        return ""


@dataclass
class AcpiEntry:
    path: str
    enabled: bool
    size_bytes: int = 0
    present: bool = False
    in_gg_config: bool = False
    in_gg_tree: bool = False


@dataclass
class Inventory:
    kexts: list[KextEntry] = field(default_factory=list)
    acpi: list[AcpiEntry] = field(default_factory=list)
    wifi_candidates: list[dict] = field(default_factory=list)
    wifi_inferred: str = WIFI_NONE
    wifi_reason: str = ""

    def to_dict(self) -> dict:
        return {
            "kexts": [vars(k) for k in self.kexts],
            "acpi": [vars(a) for a in self.acpi],
            "wifi_candidates": self.wifi_candidates,
            "wifi_inferred": self.wifi_inferred,
            "wifi_reason": self.wifi_reason,
        }


def _load_config(path: Path) -> dict:
    return plistlib.loads(Path(path).read_bytes())


def inventory(efi_dir: Path) -> Inventory:
    """Extract Tahoe kext/ACPI entries and infer Wi-Fi candidates.

    efi_dir contains Tahoe's tree (OC-Tahoe/ after the rEFInd shim
    layout, OC/ before it) and optionally OC-GoldenGate/.
    Read-only.
    """
    efi_dir = Path(efi_dir)
    tahoe_dir = tahoe_oc_dir(efi_dir)
    tahoe = _load_config(tahoe_dir / "config.plist")
    gg_path = efi_dir / GG_OC_DIR / "config.plist"
    gg = _load_config(gg_path) if gg_path.is_file() else {}
    gg_kexts = {str(e.get("BundlePath", ""))
                for e in gg.get("Kernel", {}).get("Add", [])
                if isinstance(e, dict)}
    gg_acpi = {str(e.get("Path", ""))
               for e in gg.get("ACPI", {}).get("Add", [])
               if isinstance(e, dict)}

    inv = Inventory()
    seen_top: dict[str, int] = {}
    for entry in tahoe.get("Kernel", {}).get("Add", []):
        if not isinstance(entry, dict) or not entry.get("BundlePath"):
            continue
        bundle = str(entry["BundlePath"])
        top = bundle.split("/")[0]
        src = tahoe_dir / "Kexts" / top
        if top not in seen_top:
            seen_top[top] = tree_size(src) if src.exists() else 0
        inv.kexts.append(KextEntry(
            bundle=bundle,
            enabled=bool(entry.get("Enabled", True)),
            min_kernel=str(entry.get("MinKernel", "") or ""),
            max_kernel=str(entry.get("MaxKernel", "") or ""),
            # Plugin entries share the top bundle; count size once.
            size_bytes=seen_top[top] if bundle == top else 0,
            present=src.exists(),
            in_gg_config=bundle in gg_kexts,
            in_gg_tree=(efi_dir / GG_OC_DIR / "Kexts" / top).exists(),
            wifi=top in WIFI_KEXTS,
        ))
    for entry in tahoe.get("ACPI", {}).get("Add", []):
        if not isinstance(entry, dict) or not entry.get("Path"):
            continue
        path = str(entry["Path"])
        src = tahoe_dir / "ACPI" / path
        inv.acpi.append(AcpiEntry(
            path=path,
            enabled=bool(entry.get("Enabled", True)),
            size_bytes=tree_size(src) if src.exists() else 0,
            present=src.exists(),
            in_gg_config=path in gg_acpi,
            in_gg_tree=(efi_dir / GG_OC_DIR / "ACPI" / path).exists(),
        ))

    present_wifi = {k.top_bundle: k for k in inv.kexts if k.wifi}
    for bundle, meta in WIFI_KEXTS.items():
        entry = present_wifi.get(bundle)
        inv.wifi_candidates.append({
            "bundle": bundle,
            "label": meta["label"],
            "note": meta["note"],
            "companion": meta["companion"],
            "present_in_tahoe": bool(entry and entry.present),
            "enabled_in_tahoe": bool(entry and entry.enabled),
            "size_bytes": entry.size_bytes if entry else 0,
        })
    inv.wifi_candidates.append({
        "bundle": WIFI_NONE, "label": "Wi-Fi kextなし",
        "note": "有線のみ/後で追加", "companion": "",
        "present_in_tahoe": False, "enabled_in_tahoe": False,
        "size_bytes": 0,
    })
    enabled = [c for c in inv.wifi_candidates
               if c["enabled_in_tahoe"] and c["present_in_tahoe"]]
    if enabled:
        inv.wifi_inferred = enabled[0]["bundle"]
        inv.wifi_reason = (f"Tahoe configで {enabled[0]['label']} が"
                           "有効かつ実体あり。これが現行の無線構成と推測")
    elif present_wifi:
        inv.wifi_inferred = next(iter(present_wifi))
        inv.wifi_reason = ("Tahoe側にWi-Fi kext実体はあるが無効。"
                           "候補として提示")
    else:
        inv.wifi_reason = "Tahoe構成にWi-Fi kextが見当たらない"
    return inv


@dataclass
class ImportPlan:
    copy_kexts: list[str] = field(default_factory=list)    # top bundles
    copy_acpi: list[str] = field(default_factory=list)
    enable_kexts: list[str] = field(default_factory=list)  # BundlePaths
    conflicts: list[str] = field(default_factory=list)
    bytes_needed: int = 0
    esp_free_bytes: int = 0

    @property
    def fits(self) -> bool:
        return self.bytes_needed <= self.esp_free_bytes

    @property
    def shortfall(self) -> int:
        return max(0, self.bytes_needed - self.esp_free_bytes)

    def render(self) -> str:
        mib = 1024 * 1024
        lines = [
            f"copy kexts: {', '.join(self.copy_kexts) or '(none)'}",
            f"copy ACPI: {', '.join(self.copy_acpi) or '(none)'}",
            f"needed {self.bytes_needed / mib:.1f}MiB / ESP free "
            f"{self.esp_free_bytes / mib:.1f}MiB",
        ]
        if not self.fits:
            lines.append(f"SHORTFALL {self.shortfall / mib:.1f}MiB: "
                         "選択を減らすかESPを空けてください")
        lines += [f"CONFLICT: {c}" for c in self.conflicts]
        return "\n".join(lines)


def plan_import(inv: Inventory, selected_kexts, selected_acpi,
                wifi_choice: str, esp_free_bytes: int) -> ImportPlan:
    """Plan copying the selection into OC-GoldenGate. Pure function.

    selected_kexts are BundlePaths; the Wi-Fi choice overrides any
    Wi-Fi bundle in the selection (exactly one Wi-Fi kext, or none).
    """
    plan = ImportPlan(esp_free_bytes=esp_free_bytes)
    by_bundle = {k.bundle: k for k in inv.kexts}
    chosen = [b for b in selected_kexts
              if b.split("/")[0] not in WIFI_KEXTS]
    if wifi_choice and wifi_choice != WIFI_NONE:
        if wifi_choice not in WIFI_KEXTS:
            plan.conflicts.append(f"未知のWi-Fi選択: {wifi_choice}")
        elif wifi_choice not in by_bundle:
            plan.conflicts.append(
                f"{wifi_choice} はTahoe構成に無いため入手が必要")
        else:
            chosen.append(wifi_choice)
    tops: dict[str, int] = {}
    for bundle in dict.fromkeys(chosen):
        entry = by_bundle.get(bundle)
        if entry is None:
            plan.conflicts.append(f"Tahoe構成に無いkext: {bundle}")
            continue
        if entry.excluded_reason:
            plan.conflicts.append(f"{bundle}: {entry.excluded_reason}")
            continue
        if not entry.present:
            plan.conflicts.append(f"{bundle}: Tahoe側に実体が無い")
            continue
        plan.enable_kexts.append(bundle)
        if not entry.in_gg_tree and entry.top_bundle not in tops:
            tops[entry.top_bundle] = entry.size_bytes
    # Plugin entries of a copied top bundle ride along in config.
    for entry in inv.kexts:
        if entry.top_bundle in tops and entry.bundle not in \
                plan.enable_kexts and not entry.excluded_reason \
                and entry.enabled:
            plan.enable_kexts.append(entry.bundle)
    plan.copy_kexts = sorted(tops)
    plan.bytes_needed += sum(tops.values())

    by_acpi = {a.path: a for a in inv.acpi}
    for path in dict.fromkeys(selected_acpi):
        entry = by_acpi.get(path)
        if entry is None:
            plan.conflicts.append(f"Tahoe構成に無いACPI: {path}")
            continue
        if not entry.present:
            plan.conflicts.append(f"{path}: Tahoe側に実体が無い")
            continue
        if not entry.in_gg_tree:
            plan.copy_acpi.append(path)
            plan.bytes_needed += entry.size_bytes
    return plan


def default_selection(inv: Inventory):
    """Enabled Tahoe entries, minus excluded and Wi-Fi (separate)."""
    kexts = [k.bundle for k in inv.kexts
             if k.enabled and not k.excluded_reason and not k.wifi]
    acpi = [a.path for a in inv.acpi if a.enabled]
    return kexts, acpi


def apply_import(efi_dir: Path, plan: ImportPlan, inv: Inventory,
                 backup_path: Path) -> dict:
    """Copy the planned selection into OC-GoldenGate and update its
    config. Backs up the whole ESP tree to backup_path (tar, outside
    the ESP) first. Refuses when the plan does not fit or conflicts
    remain. Tahoe's tree is never written. Idempotent.
    """
    efi_dir = Path(efi_dir)
    if plan.conflicts:
        raise ValueError("conflicts remain: " + "; ".join(plan.conflicts))
    if not plan.fits:
        raise ValueError(
            f"ESP space shortfall {plan.shortfall} bytes; "
            "nothing written")
    gg_dir = efi_dir / GG_OC_DIR
    if not (gg_dir / "config.plist").is_file():
        raise FileNotFoundError(
            f"no Golden Gate OpenCore at {gg_dir}; install first")
    backup_path = Path(backup_path)
    if backup_path.exists():
        raise FileExistsError(f"backup already exists: {backup_path}")
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(backup_path, "w") as tar:
        tar.add(efi_dir, arcname="EFI")

    tahoe_dir = tahoe_oc_dir(efi_dir)
    copied = []
    for top in plan.copy_kexts:
        src = tahoe_dir / "Kexts" / top
        dst = gg_dir / "Kexts" / top
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(src, dst)
        copied.append(f"Kexts/{top}")
    for path in plan.copy_acpi:
        src = tahoe_dir / "ACPI" / path
        dst = gg_dir / "ACPI" / path
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(f"ACPI/{path}")

    tahoe = _load_config(tahoe_dir / "config.plist")
    tahoe_entries = {str(e.get("BundlePath", "")): e
                     for e in tahoe.get("Kernel", {}).get("Add", [])
                     if isinstance(e, dict)}
    tahoe_acpi = {str(e.get("Path", "")): e
                  for e in tahoe.get("ACPI", {}).get("Add", [])
                  if isinstance(e, dict)}
    gg = _load_config(gg_dir / "config.plist")
    gg = copy.deepcopy(gg)
    # Migrate a DummyPowerManagement left inert under Kernel.Quirks
    # by an older merge into Kernel.Emulate, where OpenCore reads
    # it (2026-12-30 seventh failure); re-running the import is
    # the GUI path that repairs an existing OC-GoldenGate config.
    fix_dummy_power_management(gg.setdefault("Kernel", {}))
    add = gg.setdefault("Kernel", {}).setdefault("Add", [])
    by_bundle = {str(e.get("BundlePath", "")): e for e in add
                 if isinstance(e, dict)}
    for bundle in plan.enable_kexts:
        src_entry = tahoe_entries[bundle]
        if bundle in by_bundle:
            entry = by_bundle[bundle]
            for key in ("Arch", "ExecutablePath", "PlistPath",
                        "MinKernel", "MaxKernel"):
                if key in src_entry:
                    entry[key] = src_entry[key]
            entry["Enabled"] = True
        else:
            entry = copy.deepcopy(src_entry)
            entry["Enabled"] = True
            add.append(entry)
            by_bundle[bundle] = entry
    # Exactly one Wi-Fi kext enabled in GG config.
    chosen_wifi = {b.split("/")[0] for b in plan.enable_kexts
                   if b.split("/")[0] in WIFI_KEXTS}
    for entry in add:
        if not isinstance(entry, dict):
            continue
        top = str(entry.get("BundlePath", "")).split("/")[0]
        if top in WIFI_KEXTS and top not in chosen_wifi:
            entry["Enabled"] = False
    acpi_add = gg.setdefault("ACPI", {}).setdefault("Add", [])
    acpi_by_path = {str(e.get("Path", "")): e for e in acpi_add
                    if isinstance(e, dict)}
    for path in plan.copy_acpi:
        if path in acpi_by_path:
            acpi_by_path[path]["Enabled"] = True
        else:
            entry = copy.deepcopy(tahoe_acpi[path])
            entry["Enabled"] = True
            acpi_add.append(entry)
    (gg_dir / "config.plist").write_bytes(plistlib.dumps(gg))
    return {"backup": str(backup_path), "copied": copied,
            "enabled_kexts": plan.enable_kexts}
