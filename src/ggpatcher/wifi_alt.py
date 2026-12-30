"""Alternative Intel Wi-Fi/Bluetooth kexts for Golden Gate.

ForbiddenItlwm and BTLEAdvFixup are Tahoe-build-only (see
boot_profile.TAHOE_ONLY_KEXTS) and the OCLP Wi-Fi root patch
targets legacy Broadcom, not Intel cards, so Golden Gate needs
Darwin 27 builds:

- Wi-Fi: minhnhan-tran/AirportItlwm "Golden Gate" target
  (v2.7.115-alpha, RELEASE). Explicit Darwin 27 build; the same
  build family drives an AX210 on a Golden Gate desktop in
  macOS27-HacktinMac, and its Info.plist carries the AX200
  (8086:2723) match measured on the IdeaPad 320. Eric-
  AirportItlwm also claims macOS 14-27, but publishes no Golden
  Gate release asset (Tahoe/Sequoia BE200 builds only, checked
  2026-12-30), so it is not pinned here.
- Bluetooth: Ersiter/Eric-BlueToolFixup 2.8.1 (macOS 14-27),
  replacing the stock BlueToolFixup. It forbids IntelBTPatcher
  alongside (already CONFLICT_KEXTS in boot_profile).

Both assets are pinned by tag + SHA256 (GitHub release digest,
re-verified on every fetch). Selection is per environment:
``auto`` infers from the Tahoe configuration (an enabled Intel
Wi-Fi kext there means this machine has Intel Wi-Fi that Tahoe
proves, so the alternative is on; Broadcom/OCLP or no Wi-Fi
means off). Explicit ``minhnhan`` / ``none`` always win.
"""
from __future__ import annotations

import hashlib
import plistlib
import shutil
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

WIFI_ALT_CHOICES = ("auto", "minhnhan", "none")

INTEL_WIFI_KEXTS = {
    "ForbiddenItlwm.kext", "itlwm.kext", "AirportItlwm.kext",
}


@dataclass(frozen=True)
class KextPin:
    repo: str
    tag: str
    asset: str
    sha256: str
    bundle: str          # kext bundle name inside the zip
    version: str
    min_kernel: str
    max_kernel: str

    @property
    def url(self) -> str:
        return (f"https://github.com/{self.repo}/releases/"
                f"download/{self.tag}/{self.asset}")


WIFI_PIN = KextPin(
    repo="minhnhan-tran/AirportItlwm",
    tag="v2.7.115-alpha",
    asset="AirportItlwm-Golden-Gate-v2.7.115-RELEASE-alpha-"
          "8ed6928.zip",
    sha256="eb5b79a155d4855f677e6bc670175bf1c7ab2c845f198284"
           "165f481224134f5a",
    bundle="AirportItlwm.kext",
    version="2.7.115",
    min_kernel="27.0.0",
    max_kernel="27.99.99",
)

ERIC_BT_PIN = KextPin(
    repo="Ersiter/Eric-BlueToolFixup",
    tag="2.8.1",
    asset="BlueToolFixup-2.8.1-Release.zip",
    sha256="185fac90bc97f408e273ad4c8903ac83e427bd786130b5ac"
           "dae96d8bec59860f",
    bundle="BlueToolFixup.kext",
    version="2.8.1",
    min_kernel="21.0.0",
    max_kernel="",
)


def infer_wifi_alt(tahoe_config: dict) -> str:
    """auto -> minhnhan when Tahoe proves Intel Wi-Fi, else none."""
    for entry in (tahoe_config or {}).get("Kernel", {}) \
            .get("Add", []):
        base = entry.get("BundlePath", "").rsplit("/", 1)[-1]
        if entry.get("Enabled") and base in INTEL_WIFI_KEXTS:
            return "minhnhan"
    return "none"


def resolve_wifi_alt(choice: str, tahoe_config: dict) -> str:
    if choice not in WIFI_ALT_CHOICES:
        raise ValueError(f"unknown wifi-alt choice: {choice}")
    if choice == "auto":
        return infer_wifi_alt(tahoe_config)
    return choice


def fetch_pin(pin: KextPin, cache_dir: Path, *,
              opener=None) -> Path:
    """Download (or reuse) the pinned asset; SHA256 verified.

    Returns the extracted kext bundle path. A cached zip whose
    digest matches is reused; anything else is re-fetched and a
    digest mismatch raises before extraction."""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    archive = cache_dir / pin.asset
    if not (archive.is_file()
            and hashlib.sha256(archive.read_bytes()).hexdigest()
            == pin.sha256):
        open_url = opener or (
            lambda url: urllib.request.urlopen(url, timeout=120))
        with open_url(pin.url) as response:
            data = response.read()
        digest = hashlib.sha256(data).hexdigest()
        if digest != pin.sha256:
            raise ValueError(
                f"{pin.asset}: SHA256不一致 "
                f"(pin {pin.sha256[:12]}…, 取得 {digest[:12]}…)。"
                "書き込み前に停止します")
        archive.write_bytes(data)
    extract_dir = cache_dir / f"{pin.tag}-{pin.bundle}"
    bundle = extract_dir / pin.bundle
    if bundle.is_dir():
        return bundle
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True)
    with zipfile.ZipFile(archive) as zf:
        for name in zf.namelist():
            parts = Path(name).parts
            if name.startswith("/") or ".." in parts:
                raise ValueError(f"unsafe zip entry: {name}")
            if parts and parts[0] == pin.bundle:
                zf.extract(name, extract_dir)
    if not bundle.is_dir():
        raise ValueError(
            f"{pin.asset}: {pin.bundle} が入っていません")
    info = bundle / "Contents" / "Info.plist"
    version = plistlib.loads(info.read_bytes()).get(
        "CFBundleShortVersionString")
    if str(version) != pin.version:
        raise ValueError(
            f"{pin.bundle}: version {version} != pin "
            f"{pin.version}。書き込み前に停止します")
    return bundle


def bundle_size(bundle: Path) -> int:
    return sum(f.stat().st_size
               for f in Path(bundle).rglob("*") if f.is_file())


def installed_version(efi_dir: Path, bundle: str):
    info = (Path(efi_dir) / "OC-GoldenGate" / "Kexts" / bundle
            / "Contents" / "Info.plist")
    try:
        return str(plistlib.loads(info.read_bytes()).get(
            "CFBundleShortVersionString"))
    except Exception:
        return None


def install_plan(efi_dir: Path, wifi_alt: str,
                 eric_bt: bool) -> list:
    """[(pin, already_installed)] for the selected alternatives."""
    plan = []
    if wifi_alt == "minhnhan":
        plan.append((WIFI_PIN,
                     installed_version(efi_dir, WIFI_PIN.bundle)
                     == WIFI_PIN.version))
    if eric_bt:
        plan.append((ERIC_BT_PIN,
                     installed_version(efi_dir, ERIC_BT_PIN.bundle)
                     == ERIC_BT_PIN.version))
    return plan


def install_kext(efi_dir: Path, pin: KextPin,
                 source_bundle: Path) -> str:
    """Replace OC-GoldenGate/Kexts/<bundle> with the pinned copy.

    The caller takes the ESP backup and ensures space first
    (removing the gated-off ForbiddenItlwm copy from the GG tree
    is what makes room on a 97MiB ESP; Tahoe's tree is never
    touched)."""
    dst = (Path(efi_dir) / "OC-GoldenGate" / "Kexts"
           / pin.bundle)
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source_bundle, dst)
    return (f"{pin.bundle} {pin.version} 配置 "
            f"({pin.repo} {pin.tag}、SHA256検証済み)")
