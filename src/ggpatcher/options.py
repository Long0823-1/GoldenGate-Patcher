"""Install options, shared by the CLI and the SwiftUI app.

The GUI never writes anything itself: it collects these options and
hands them to the ggpatcher core as JSON (or CLI flags). One schema,
one validation path, one set of safety gates.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .gpu import FAMILIES
from .plan import MIN_SIZE_GIB

MODES = ("partition", "usb")
CONFIG_MODES = ("separate", "merge")
CONTAINER_RE = re.compile(r"disk[0-9]+$")
PARTITION_RE = re.compile(r"disk[0-9]+s[0-9]+$")


@dataclass
class Options:
    mode: str = "partition"          # partition | usb
    size_gib: int = 80
    gpu_family: str = "auto"         # auto | one of gpu.FAMILIES
    kit: str = ""
    esp_device: str = ""             # e.g. disk0s1
    container: str = ""              # e.g. disk5 (target APFS container)
    partition_name: str = "Golden Gate"
    usb_device: str = ""             # e.g. disk4 (whole USB disk)
    esp_dir: str = ""                # EFI tree for the USB image
    basesystem: str = ""             # Tahoe BaseSystem.dmg for USB
    work: str = ""                   # assembly work folder
    config_mode: str = "separate"    # separate (recommended) | merge
    # First Golden Gate boot verbose (-v) so a stall/panic shows
    # where it stopped; GUI toggle, default on, turn off after a
    # confirmed boot (separate mode only -- NVRAM is shared).
    verbose_boot: bool = True
    # Bundle GoldenGatePatcher.app into the Golden Gate Data
    # volume's /Applications at first assembly, so patch work
    # (Tahoe import, Wi-Fi choice, ESP/picker adjustment) can be
    # done from inside Golden Gate. GUI standard, default on.
    bundle_assistant_app: bool = True
    assistant_app: str = ""          # .app path; empty = auto-detect
    whole_disk: str = "disk0"        # disk holding Tahoe, e.g. disk0
    tahoe_container: str = ""        # Tahoe APFS container store, disk0s2
    tahoe_container_gib: int = 0     # 0 = not measured yet
    tahoe_free_gib: int = 0          # free inside Tahoe's container
    # Delete kit/work artifacts and rebuild from scratch
    # (user decision 2026-12-30). Tahoe is never touched;
    # toolchain, ESP backup and builder scripts are kept.
    fresh_build: bool = False

    def validate(self) -> list[str]:
        problems = []
        if self.mode not in MODES:
            problems.append(f"mode must be one of {MODES}")
        if self.config_mode not in CONFIG_MODES:
            problems.append(f"config_mode must be one of {CONFIG_MODES}")
        if not isinstance(self.verbose_boot, bool):
            problems.append("verbose_boot must be true or false")
        if not isinstance(self.bundle_assistant_app, bool):
            problems.append("bundle_assistant_app must be true or false")
        if not isinstance(self.fresh_build, bool):
            problems.append("fresh_build must be true or false")
        # Volume naming standard: the Golden Gate side is always
        # recognisable as "Golden Gate" (System/Data/entry name),
        # never confused with Tahoe's volumes.
        if "Golden Gate" not in (self.partition_name or ""):
            problems.append(
                "partition_name must contain 'Golden Gate' "
                "(volume naming standard)")
        if self.size_gib < MIN_SIZE_GIB:
            problems.append(f"size_gib below the {MIN_SIZE_GIB}GiB minimum")
        if self.gpu_family != "auto" and self.gpu_family not in FAMILIES:
            problems.append(f"gpu_family must be auto or one of {FAMILIES}")
        if self.container and not CONTAINER_RE.fullmatch(self.container):
            problems.append("container must look like diskN")
        if self.esp_device and not PARTITION_RE.fullmatch(self.esp_device):
            problems.append("esp_device must look like diskXsY")
        if self.whole_disk and not CONTAINER_RE.fullmatch(self.whole_disk):
            problems.append("whole_disk must look like diskN")
        if self.tahoe_container and \
                not PARTITION_RE.fullmatch(self.tahoe_container):
            problems.append("tahoe_container must look like diskXsY")
        if self.tahoe_container_gib < 0 or self.tahoe_free_gib < 0:
            problems.append("tahoe sizes must not be negative")
        if self.usb_device and not CONTAINER_RE.fullmatch(self.usb_device):
            problems.append("usb_device must be a whole disk (diskN)")
        if self.mode == "usb" and not self.usb_device:
            problems.append("usb mode requires an explicit usb_device; "
                            "the target device is never guessed")
        if self.mode == "partition" and self.container \
                and not self.esp_device:
            problems.append("partition mode with a container requires "
                            "esp_device (the existing OpenCore ESP)")
        return problems

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=1, ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict) -> "Options":
        known = {f.name for f in fields(cls)}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"unknown options: {sorted(unknown)}")
        return cls(**data)

    def save(self, path: str | Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json())
        return path

    @classmethod
    def load(cls, path: str | Path) -> "Options":
        return cls.from_dict(json.loads(Path(path).read_text()))
