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


# Userspace binaries Tahoe keeps only in its dyld shared cache.
# Extracted with the ipsw tool (dyld extract) from the Tahoe
# donor cache; kernel kext binaries already travel with the
# hao donor set, so only these are missing on GG.
CACHE_BINARIES = {
    "intel-kbl": (
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsMTLDriver.bundle/Contents/MacOS/"
        "AppleIntelKBLGraphicsMTLDriver",
        "System/Library/Extensions/"
        "AppleIntelKBLGraphicsGLDriver.bundle/Contents/MacOS/"
        "AppleIntelKBLGraphicsGLDriver",
    ),
    "intel-cfl": (
        "System/Library/Extensions/"
        "AppleIntelCFLGraphicsMTLDriver.bundle/Contents/MacOS/"
        "AppleIntelCFLGraphicsMTLDriver",
        "System/Library/Extensions/"
        "AppleIntelCFLGraphicsGLDriver.bundle/Contents/MacOS/"
        "AppleIntelCFLGraphicsGLDriver",
    ),
    "intel-icl": (
        "System/Library/Extensions/"
        "AppleIntelICLGraphicsMTLDriver.bundle/Contents/MacOS/"
        "AppleIntelICLGraphicsMTLDriver",
        "System/Library/Extensions/"
        "AppleIntelICLGraphicsGLDriver.bundle/Contents/MacOS/"
        "AppleIntelICLGraphicsGLDriver",
    ),
    "intel-skl": (
        "System/Library/Extensions/"
        "AppleIntelSKLGraphicsMTLDriver.bundle/Contents/MacOS/"
        "AppleIntelSKLGraphicsMTLDriver",
        "System/Library/Extensions/"
        "AppleIntelSKLGraphicsGLDriver.bundle/Contents/MacOS/"
        "AppleIntelSKLGraphicsGLDriver",
    ),
}


def find_dyld_cache(tahoe_root: Path) -> Path | None:
    """Tahoe dyld shared cache (OS cryptex or classic path)."""
    root = Path(tahoe_root)
    for rel in (
            "System/Cryptexes/OS/System/Library/dyld",
            "System/Library/dyld"):
        folder = root / rel
        if folder.is_dir():
            caches = sorted(
                p for p in folder.glob("dyld_shared_cache_*")
                if p.is_file() and "." not in p.name
                .replace("dyld_shared_cache_", ""))
            if caches:
                return caches[0]
    return None


def find_ipsw_tool(explicit: str = "") -> Path | None:
    """ipsw tool: explicit, PATH, or gg-build store inputs."""
    import shutil as _shutil
    import tarfile
    if explicit and Path(explicit).is_file():
        return Path(explicit)
    found = _shutil.which("ipsw")
    if found:
        return Path(found)
    home = Path.home()
    for cand in (home / "gg-build/gpu-donor/tools/ipsw",):
        if cand.is_file():
            return cand
    store = home / "gg-build/store/inputs"
    if store.is_dir():
        for tarball in sorted(store.glob("ipsw-tool-*/"
                                         "ipsw_*_macOS_*.tar.gz")):
            dest = home / "gg-build/gpu-donor/tools"
            dest.mkdir(parents=True, exist_ok=True)
            with tarfile.open(tarball) as tar:
                members = [m for m in tar.getmembers()
                           if Path(m.name).name == "ipsw"
                           and m.isfile()]
                if members:
                    tar.extract(members[0], dest)
                    tool = dest / "ipsw"
                    tool.chmod(0o755)
                    return tool
    return None


def extract_cache_binaries(plan: DonorPlan, tahoe_root: Path,
                           dest: Path,
                           ipsw_tool: str = "") -> list:
    """Extract MTL/GL binaries from the Tahoe dyld cache.

    Returns staged relative paths. Refuses when the cache or
    the ipsw tool is missing; never guesses.
    """
    import subprocess
    if not plan.family or plan.family not in CACHE_BINARIES:
        raise ValueError(
            f"{plan.family} のcache抽出対象が未定義")
    cache = find_dyld_cache(Path(tahoe_root))
    if cache is None:
        raise ValueError("Tahoe dyld shared cacheが見つからない")
    tool = find_ipsw_tool(ipsw_tool)
    if tool is None:
        raise ValueError(
            "ipsw toolが見つからない (PATHかgg-build store)")
    dest = Path(dest)
    out = []
    for rel in CACHE_BINARIES[plan.family]:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest / ".extract-tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [str(tool), "dyld", "extract", str(cache),
             "/" + rel, "-o", str(tmp), "--force"],
            capture_output=True, text=True, timeout=600)
        extracted = tmp / Path(rel).name
        if proc.returncode != 0 or not extracted.is_file():
            raise ValueError(
                f"dyld cache抽出失敗: {rel}: "
                f"{proc.stdout[-300:]} {proc.stderr[-300:]}")
        shutil.copy2(extracted, target)
        target.chmod(0o755)
        out.append(rel)
    shutil.rmtree(dest / ".extract-tmp", ignore_errors=True)
    return out


def stage_complete_donor_set(plan: DonorPlan, tahoe_root: Path,
                             dest: Path,
                             ipsw_tool: str = "") -> dict:
    """Stage the full donor set incl. dyld-cache binaries.

    Copies the on-disk bundles, extracts the MTL/GL main
    binaries Tahoe keeps in its dyld cache, injects them into
    the staged bundles, and records a SHA256 manifest. This is
    the complete set boot-profile needs for acceleration.
    """
    if plan.problems or plan.missing:
        raise ValueError(
            "ドナーセットを選択できない: "
            + "; ".join(plan.problems + plan.missing))
    tahoe_root = Path(tahoe_root)
    dest = Path(dest)
    for rel in plan.files:
        src = tahoe_root / rel
        dst = dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            # Sealed Tahoe bundles reject metadata copies;
            # copy file contents only, no copystat.
            for path in sorted(src.rglob("*")):
                rel_path = path.relative_to(src)
                target = dst / rel_path
                if path.is_symlink():
                    target.parent.mkdir(parents=True,
                                        exist_ok=True)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    target.symlink_to(path.readlink())
                elif path.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                elif path.is_file():
                    target.parent.mkdir(parents=True,
                                        exist_ok=True)
                    shutil.copyfile(path, target)
        else:
            shutil.copyfile(src, dst)
    extracted = extract_cache_binaries(
        plan, tahoe_root, dest, ipsw_tool)
    entries = []
    for rel in plan.files:
        dst = dest / rel
        paths = sorted(dst.rglob("*")) if dst.is_dir() else [dst]
        for path in paths:
            if path.is_file() and not path.is_symlink():
                entries.append({
                    "path": str(path.relative_to(dest)),
                    "sha256": hashlib.sha256(
                        path.read_bytes()).hexdigest(),
                    "size": path.stat().st_size,
                })
    manifest = {
        "format": 2,
        "family": plan.family,
        "cpu_generation": plan.cpu.generation,
        "cpu_name": plan.cpu.name,
        "gpu": f"{plan.gpu.vendor_id:04x}:"
               f"{plan.gpu.device_id:04x}",
        "gpu_name": plan.gpu.name,
        "cache_extracted": extracted,
        "files": entries,
    }
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "gpu-donor.json").write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False) + "\n")
    problems = verify_staged(dest)
    if problems:
        raise ValueError("staging検証失敗: " + "; ".join(problems))
    return manifest


def install_donor_set(staged: Path, gg_system_root: Path) -> list:
    """Install staged MTL/GL binaries into the GG System.

    Only the dyld-cache binaries are written (kernel kexts and
    bundle resources already travel with the hao donor set).
    Ad-hoc signs when codesign is available. Returns lines.
    Refuses a staged set that fails manifest verification or a
    GG root that is not a Golden Gate System (27.x).
    """
    import subprocess
    staged = Path(staged)
    gg = Path(gg_system_root)
    problems = verify_staged(staged)
    if problems:
        raise ValueError("staging検証失敗: " + "; ".join(problems))
    manifest = json.loads((staged / "gpu-donor.json").read_text())
    version_plist = gg / ("System/Library/CoreServices/"
                          "SystemVersion.plist")
    if not version_plist.is_file():
        raise ValueError(f"GG Systemではない: {gg}")
    import plistlib
    version = plistlib.loads(
        version_plist.read_bytes()).get("ProductVersion", "")
    if not str(version).startswith("27."):
        raise ValueError(
            f"GG Systemではない (ProductVersion={version}): {gg}")
    if is_sealed_system_root(gg):
        raise ValueError(
            "sealed Systemへの直接組み込みは禁止 "
            "(snapshot/seal不整合で早期panic、2026-12-30実測)。"
            "gpu-donor overlayで組立パイプライン経由にすること")
    lines = []
    for rel in manifest.get("cache_extracted", []):
        src = staged / rel
        dst = gg / rel
        if not src.is_file():
            raise ValueError(f"staging欠落: {rel}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        dst.chmod(0o755)
        try:
            subprocess.run(
                ["codesign", "-f", "-s", "-", str(dst)],
                capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            pass
        lines.append(f"GPU driver組み込み: {rel} "
                     f"({src.stat().st_size / 1048576:.1f}MiB)")
    if not lines:
        raise ValueError("組み込むcache抽出バイナリが無い")
    return lines


def is_sealed_system_root(gg: Path) -> bool:
    """True for a mounted sealed APFS System volume.

    Writing donor binaries into the live sealed System and then
    bless --create-snapshot broke seal/Preboot consistency and
    panicked before launchd (IdeaPad, 2026-12-30). Donor files
    must enter through the assembly pipeline (oclp-hook overlay)
    before the snapshot is created. A plain directory tree (the
    assembly overlay root, tests) is not sealed.
    """
    gg = Path(gg)
    if (gg / ".ggpatcher-overlay-root").exists():
        return False
    parts = gg.resolve().parts if gg.exists() else gg.parts
    if len(parts) >= 2 and parts[1] == "Volumes":
        return True
    return (gg / ".fseventsd").exists() or \
        (gg / "System" / ".dat.nosync").exists()


def write_donor_overlay(staged: Path, overlay_root: Path) -> list:
    """Write the staged donor set as an assembly overlay patch.

    Produces <overlay_root>/golden-gate-gpu-donor-<family>/
    with patch.json (oclp-hook stage: files land on the System
    before the snapshot is created) plus the donor binaries.
    This is the only supported incorporation route; direct
    writes to a sealed System are refused above.
    """
    staged = Path(staged)
    problems = verify_staged(staged)
    if problems:
        raise ValueError("staging検証失敗: " + "; ".join(problems))
    manifest = json.loads((staged / "gpu-donor.json").read_text())
    family = manifest.get("family", "unknown")
    dest = Path(overlay_root) / f"golden-gate-gpu-donor-{family}"
    files = []
    for rel in manifest.get("cache_extracted", []):
        src = staged / rel
        if not src.is_file():
            raise ValueError(f"staging欠落: {rel}")
        dst = dest / "files" / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        dst.chmod(0o755)
        files.append({"path": rel, "file": f"files/{rel}",
                      "install": {"mode": "0755",
                                  "owner": "root:wheel"}})
    if not files:
        raise ValueError("組み込むcache抽出バイナリが無い")
    patch = {
        "stage": "oclp-hook", "pack": "base", "status": "experiment",
        "requires": {"os": "any", "donor": "any", "cpu": "any",
                     "gpu": [family], "firmware": "any"},
        "files": files,
        "note": "Tahoe donor GPU MTL/GL binaries; incorporated "
                "pre-snapshot via assembly, never bless by hand",
    }
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "patch.json").write_text(
        json.dumps(patch, indent=1, ensure_ascii=False))
    (Path(overlay_root) / ".ggpatcher-overlay-root").write_text(
        "assembly overlay root")
    return [f"GPU driver overlay: {dest} ({len(files)} files, "
            "組立パイプライン経由でsnapshot前に組み込む)"]


def parse_snapshots(text: str) -> list:
    """Parse `diskutil apfs listSnapshots` output.

    Returns [{uuid, name, xid, boot}] in listed order. The boot
    snapshot is the one marked "Will root to (boot from)".
    """
    import re
    snaps = []
    current = None
    for line in text.splitlines():
        m = re.match(r"\s*\+--\s+([0-9A-Fa-f-]{36})\s*$", line)
        if m:
            current = {"uuid": m.group(1), "name": "",
                       "xid": None, "boot": False}
            snaps.append(current)
            continue
        if current is None:
            continue
        m = re.match(r"[\s|]*Name:\s+(\S+)", line)
        if m:
            current["name"] = m.group(1)
        m = re.match(r"[\s|]*XID:\s+(\d+)", line)
        if m:
            current["xid"] = int(m.group(1))
            if "Will root to" in line:
                current["boot"] = True
    return snaps


def rollback_target(snaps: list, wanted: str = "") -> dict:
    """Pick the snapshot to roll back to.

    Explicit UUID wins (must exist, must not be the boot one).
    Otherwise the newest non-boot snapshot (highest XID below
    the boot snapshot) -- i.e. the state before the last bless,
    which is how a donor install that panics early is undone
    without touching the assembly snapshot.
    """
    if not snaps:
        raise ValueError("snapshotが無い")
    boot = [s for s in snaps if s["boot"]]
    if wanted:
        for s in snaps:
            if s["uuid"].lower() == wanted.lower():
                if s["boot"]:
                    raise ValueError(
                        "指定snapshotは現在の起動snapshot")
                return s
        raise ValueError(f"snapshotが見つからない: {wanted}")
    others = [s for s in snaps if not s["boot"]]
    if not others:
        raise ValueError("戻せるsnapshotが無い (起動snapshotのみ)")
    if boot and boot[0]["xid"] is not None:
        below = [s for s in others
                 if s["xid"] is not None
                 and s["xid"] < boot[0]["xid"]]
        if below:
            return max(below, key=lambda s: s["xid"])
    return max(others, key=lambda s: s["xid"] or 0)
