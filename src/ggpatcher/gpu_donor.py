"""Tahoe-donor GPU driver selection by CPU + GPU generation.

User decision 2026-12-30: GPU drivers come from the Tahoe donor,
identified by CPU generation, and the GPU generation is likewise
identified and used to select the driver set. LSM's Golden Gate
method already copies Tahoe donor dylibs/kexts into the GG system
(tahoe donors: native/extensions/boot/driverkit/recovery); this
module applies the same idea to the real-hardware GPU stack.

Measured facts behind this (IdeaPad 320, i5-8250U / UHD 620
8086:5916, Tahoe 26.7.5, 2026-12-30):

- Darwin 27 ships no Intel GPU driver. GG reaches
  WindowServer/loginwindow but no GUI: the KBL framebuffer /
  accelerator may load, yet the Metal userspace driver
  (AppleIntelKBLGraphicsMTLDriver) has no binary in the GG
  system, so WindowServer cannot create a MetalDevice and the
  Metal-only hello/Setup Assistant screen never appears
  (hao-patcher docs/own-opencore.md, Surface Book HD 520
  measured 2026-12-03; same KBL stack).
- Tahoe still carries the KBL/CFL/ICL driver sets in
  /System/Library/Extensions, but the MTLDriver bundle's main
  binary lives in Tahoe's dyld shared cache (the bundle on disk
  holds only libigdmd.dylib), so a plain bundle copy is NOT a
  complete donor set. Completeness is therefore checked file by
  file and reported, never assumed.
- HD 620 (Kaby Lake GT2, same driver family as UHD 620) is
  reported running Metal 3 on Golden Gate with Tahoe-donor
  drivers (chris1111 Golden, EliteBook 840 G4); 5916 itself is
  unverified until measured here.

Selection rules:

- CPU generation is parsed from the brand string (i5-8250U ->
  8th gen Kaby Lake-R) with family/model as a cross-check.
- GPU generation is classified by PCI id (gpu.py, exact match
  only). The driver set is selected by GPU generation; the CPU
  generation must agree with it (integrated GPU) or the plan
  refuses instead of guessing. A discrete GPU (AMD) is selected
  by GPU generation alone.
- Donor files are staged with a SHA256 manifest (LSM donor
  style: record what was copied, verify before use). Staging
  never modifies the Tahoe donor.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from . import gpu as gpu_mod

# CPU generation -> (name, integrated GPU family)
# Brand-string generation digit(s) for Core i3/i5/i7/i9.
CPU_GENERATIONS = {
    3: ("Ivy Bridge", "intel-ivb"),
    4: ("Haswell", "intel-hsw"),
    5: ("Broadwell", "intel-bdw"),
    6: ("Skylake", "intel-skl"),
    7: ("Kaby Lake", "intel-kbl"),
    8: ("Kaby Lake-R / Coffee Lake", "intel-kbl"),
    9: ("Coffee Lake Refresh", "intel-cfl"),
    10: ("Ice Lake / Comet Lake", "intel-icl"),
    11: ("Tiger Lake", "intel-tgl"),
    12: ("Alder Lake", "intel-adl"),
    13: ("Raptor Lake", "intel-rpl"),
    14: ("Raptor Lake Refresh", "intel-rpl"),
}

# GPU family -> Tahoe donor driver set, relative to the Tahoe
# System root. Kernel side (framebuffer + accelerator kexts),
# userspace side (Metal/GL/VA bundles + shared bundle). The
# MTLDriver main binary is required: without it WindowServer
# cannot create a MetalDevice (see module docstring).
DONOR_SETS = {
    "intel-ivb": (
        "System/Library/Extensions/AppleIntelHD4000Graphics.kext",
        "System/Library/Extensions/"
        "AppleIntelHD4000GraphicsMTLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelHD4000GraphicsGLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelHD4000GraphicsVADriver.bundle",
        "System/Library/Extensions/AppleIntelGraphicsShared.bundle",
    ),
    "intel-skl": (
        "System/Library/Extensions/"
        "AppleIntelSKLGraphicsFramebuffer.kext",
        "System/Library/Extensions/AppleIntelSKLGraphics.kext",
        "System/Library/Extensions/"
        "AppleIntelSKLGraphicsMTLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelSKLGraphicsGLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelSKLGraphicsVADriver.bundle",
        "System/Library/Extensions/AppleIntelGraphicsShared.bundle",
    ),
    "intel-kbl": (
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsFramebuffer.kext",
        "System/Library/Extensions/AppleIntelKBLGraphics.kext",
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsMTLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsGLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsVADriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsVAME.bundle",
        "System/Library/Extensions/AppleIntelGraphicsShared.bundle",
        "System/Library/Extensions/AppleMCCSControl.kext",
    ),
    "intel-cfl": (
        "System/Library/Extensions/"
        "AppleIntelCFLGraphicsFramebuffer.kext",
        "System/Library/Extensions/AppleIntelCFLGraphics.kext",
        "System/Library/Extensions/"
        "AppleIntelCFLGraphicsMTLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelCFLGraphicsGLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelCFLGraphicsVADriver.bundle",
        "System/Library/Extensions/AppleIntelGraphicsShared.bundle",
        "System/Library/Extensions/AppleMCCSControl.kext",
    ),
    "intel-icl": (
        "System/Library/Extensions/"
        "AppleIntelICLLPGraphicsFramebuffer.kext",
        "System/Library/Extensions/AppleIntelICLGraphics.kext",
        "System/Library/Extensions/"
        "AppleIntelICLGraphicsMTLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelICLGraphicsGLDriver.bundle",
        "System/Library/Extensions/"
        "AppleIntelICLGraphicsVADriver.bundle",
        "System/Library/Extensions/AppleIntelGraphicsShared.bundle",
        "System/Library/Extensions/AppleMCCSControl.kext",
    ),
}

# Bundles whose main executable must exist on disk for the donor
# set to be complete. On Tahoe the MTLDriver executable is in
# the dyld shared cache, so this is the usual missing piece.
REQUIRED_BINARIES = {
    "intel-kbl": (
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsMTLDriver.bundle/Contents/MacOS/"
        "AppleIntelKBLGraphicsMTLDriver",
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsFramebuffer.kext/Contents/MacOS/"
        "AppleIntelKBLGraphicsFramebuffer",
        "System/Library/Extensions/AppleIntelKBLGraphics.kext/"
        "Contents/MacOS/AppleIntelKBLGraphics",
    ),
}


@dataclass(frozen=True)
class CpuGeneration:
    generation: int | None
    name: str
    igpu_family: str | None
    brand: str


_BRAND_RE = re.compile(
    r"Core\(TM\)\s+i[3579]-(\d{4,5})|Core\s+i[3579]-(\d{4,5})"
    r"|Core\(TM\)\s+Ultra\s+[3579]\s+(\d{3})")


def cpu_generation(brand: str) -> CpuGeneration:
    """Identify the CPU generation from its brand string.

    i5-8250U -> 8th gen (Kaby Lake-R, KBL iGPU). Unknown brands
    return generation None; callers must not guess.
    """
    brand = (brand or "").strip()
    m = _BRAND_RE.search(brand)
    if not m:
        return CpuGeneration(None, "unknown", None, brand)
    model = next(g for g in m.groups() if g)
    if len(model) == 3:            # Core Ultra 1xx = Meteor Lake
        return CpuGeneration(14, "Meteor Lake", "intel-mtl", brand)
    gen = int(model[:2]) if len(model) == 5 else int(model[0])
    name, family = CPU_GENERATIONS.get(
        gen, ("unknown", None))
    # 8th-gen desktop Coffee Lake (e.g. i7-8700K) carries CFL
    # graphics; U/Y parts are Kaby Lake-R (KBL). The GPU PCI id
    # cross-check in select_donor_set decides, not this guess.
    return CpuGeneration(gen, name, family, brand)


@dataclass
class DonorPlan:
    cpu: CpuGeneration
    gpu: gpu_mod.Gpu
    family: str | None
    files: tuple = ()
    present: list = field(default_factory=list)
    missing: list = field(default_factory=list)
    missing_binaries: list = field(default_factory=list)
    problems: list = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return bool(self.family) and not self.problems \
            and not self.missing and not self.missing_binaries

    def lines(self) -> list:
        out = [
            f"CPU: {self.cpu.brand or 'unknown'} -> "
            f"第{self.cpu.generation}世代 {self.cpu.name}"
            if self.cpu.generation else
            f"CPU: {self.cpu.brand or 'unknown'} -> 世代不明",
            f"GPU: {self.gpu.name} "
            f"({self.gpu.vendor_id:04x}:{self.gpu.device_id:04x})"
            f" -> {self.gpu.family}",
        ]
        if self.family:
            out.append(
                f"Tahoeドナー driverセット: {self.family} "
                f"({len(self.present)}/{len(self.files)} 件存在)")
        for path in self.missing:
            out.append(f"  ドナー欠落: {path}")
        for path in self.missing_binaries:
            out.append(
                f"  ドナー本体バイナリ欠落 (dyld cache内): {path}")
        for problem in self.problems:
            out.append(f"  問題: {problem}")
        out.append(
            "ドナー完全性: " + ("完全" if self.complete else
                                "不完全 (Metal driver本体が"
                                "揃うまでGUIは出ない)"))
        return out


def select_donor_set(cpu_brand: str, vendor_id: int,
                     device_id: int,
                     tahoe_root: Path | None = None) -> DonorPlan:
    """Select the Tahoe donor set by CPU + GPU generation.

    Integrated Intel GPU: CPU and GPU generations must agree
    (8th-gen U + UHD 620 -> intel-kbl). 8th-gen desktop CFL
    graphics classify as intel-cfl by PCI id and are accepted
    for an 8th-gen CPU. Anything else refuses with a reason.
    """
    cpu = cpu_generation(cpu_brand)
    gpu = gpu_mod.classify(vendor_id, device_id)
    plan = DonorPlan(cpu=cpu, gpu=gpu, family=None)
    if gpu.family == "generic-software":
        plan.problems.append(
            "未知のGPUのためドナーセットを選択しない "
            "(ソフトウェア描画)")
        return plan
    if gpu.family not in DONOR_SETS:
        plan.problems.append(
            f"{gpu.family} のTahoeドナーセットは未定義")
        return plan
    if vendor_id == 0x8086:
        if cpu.generation is None:
            plan.problems.append(
                "CPU世代を特定できないため選択しない")
            return plan
        accepted = {cpu.igpu_family}
        if cpu.generation == 8:
            accepted.add("intel-cfl")   # desktop Coffee Lake
        if cpu.generation == 10:
            accepted.add("intel-cfl")   # Comet Lake
        if gpu.family not in accepted:
            plan.problems.append(
                f"CPU世代 ({cpu.name} -> {cpu.igpu_family}) と"
                f"GPU世代 ({gpu.family}) が一致しない")
            return plan
    plan.family = gpu.family
    plan.files = DONOR_SETS[gpu.family]
    if tahoe_root is not None:
        root = Path(tahoe_root)
        for rel in plan.files:
            (plan.present if (root / rel).exists()
             else plan.missing).append(rel)
        for rel in REQUIRED_BINARIES.get(gpu.family, ()):
            if not (root / rel).is_file():
                plan.missing_binaries.append(rel)
    return plan


def stage_donor_set(plan: DonorPlan, tahoe_root: Path,
                    dest: Path) -> dict:
    """Copy the donor set into dest with a SHA256 manifest.

    LSM donor style: record exactly what was copied and verify
    it before use. The Tahoe donor is only read. Refuses an
    incomplete set so a half driver never reaches assembly.
    """
    if not plan.complete:
        raise ValueError(
            "ドナーセットが不完全なため staging しない: "
            + "; ".join(plan.problems + plan.missing
                        + plan.missing_binaries))
    tahoe_root = Path(tahoe_root)
    dest = Path(dest)
    entries = []
    for rel in plan.files:
        src = tahoe_root / rel
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True,
                            dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
        for path in sorted(dst.rglob("*")) if dst.is_dir() \
                else [dst]:
            if path.is_file() and not path.is_symlink():
                entries.append({
                    "path": str(path.relative_to(dest)),
                    "sha256": hashlib.sha256(
                        path.read_bytes()).hexdigest(),
                    "size": path.stat().st_size,
                })
    manifest = {
        "format": 1,
        "family": plan.family,
        "cpu_generation": plan.cpu.generation,
        "cpu_name": plan.cpu.name,
        "gpu": f"{plan.gpu.vendor_id:04x}:"
               f"{plan.gpu.device_id:04x}",
        "gpu_name": plan.gpu.name,
        "files": entries,
    }
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "gpu-donor.json").write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")
    return manifest


def verify_staged(dest: Path) -> list:
    """Return manifest mismatches for a staged donor set."""
    dest = Path(dest)
    manifest_path = dest / "gpu-donor.json"
    if not manifest_path.is_file():
        return ["gpu-donor.json が無い"]
    manifest = json.loads(manifest_path.read_text())
    problems = []
    for entry in manifest.get("files", []):
        path = dest / entry["path"]
        if not path.is_file():
            problems.append(f"欠落: {entry['path']}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() \
                != entry["sha256"]:
            problems.append(f"不一致: {entry['path']}")
    return problems


def detect_cpu_brand() -> str:
    """Brand string via sysctl (macOS); empty elsewhere."""
    import subprocess
    try:
        return subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"],
            capture_output=True, text=True,
            timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def detect_gpu_pci() -> tuple:
    """(vendor, device) of the display GPU via ioreg.

    Exact PCI ids only; (0, 0) when undetectable so selection
    refuses instead of guessing.
    """
    import subprocess
    try:
        out = subprocess.run(
            ["ioreg", "-r", "-c", "IOPCIDevice", "-l"],
            capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return (0, 0)
    # Display class 0x03xxxx; vendor/device are little-endian
    # data blobs in ioreg output.
    blocks = out.split("+-o ")
    for block in blocks:
        cls = re.search(
            r'"class-code" = <([0-9a-fA-F]{8})>', block)
        if not cls:
            continue
        raw = bytes.fromhex(cls.group(1))
        if raw[2] != 0x03:      # base class display
            continue
        ven = re.search(r'"vendor-id" = <([0-9a-fA-F]{8})>',
                        block)
        dev = re.search(r'"device-id" = <([0-9a-fA-F]{8})>',
                        block)
        if ven and dev:
            vendor = int.from_bytes(
                bytes.fromhex(ven.group(1)), "little")
            device = int.from_bytes(
                bytes.fromhex(dev.group(1)), "little")
            return (vendor, device)
    return (0, 0)
