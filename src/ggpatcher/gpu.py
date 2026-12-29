"""GPU detection and family classification for real Intel PCs.

The LSM Golden Gate install targets a virtual GPU (reims-vgpu). On real
hardware the GPU is whatever Tahoe already drives, so the patcher must
classify the physical GPU and select a pack (packs/gpu/*.json).

Families follow hao-patcher's GPUS vocabulary where it exists
(intel-ivb ... intel-kbl, amd-polaris/vega/navi). intel-cfl is new:
hao-patcher has no Coffee/Comet Lake vocabulary yet, and adding it
upstream is a prerequisite for that pack (see docs/gpu.md).
"""
from __future__ import annotations

from dataclasses import dataclass

# (vendor_id, device_id) -> (family, marketing name)
# Only devices Tahoe drives natively (or hao-patcher proves) are listed.
# Unknown devices fall back to software rendering, never to a guess.
KNOWN = {
    # Intel Ivy Bridge -- proven upstream (MacBookPro9,2, HD 4000)
    (0x8086, 0x0166): ("intel-ivb", "Intel HD Graphics 4000"),
    (0x8086, 0x0162): ("intel-ivb", "Intel HD Graphics 4000"),
    (0x8086, 0x0156): ("intel-ivb", "Intel HD Graphics 2500"),
    # Intel Skylake
    (0x8086, 0x1912): ("intel-skl", "Intel HD Graphics 530"),
    (0x8086, 0x1916): ("intel-skl", "Intel HD Graphics 520"),
    (0x8086, 0x1926): ("intel-skl", "Intel Iris Graphics 540"),
    (0x8086, 0x1927): ("intel-skl", "Intel Iris Graphics 550"),
    # Intel Kaby Lake / Kaby Lake-R
    (0x8086, 0x5916): ("intel-kbl", "Intel UHD Graphics 620"),  # IdeaPad 320 measured
    (0x8086, 0x5917): ("intel-kbl", "Intel UHD Graphics 620"),
    (0x8086, 0x591B): ("intel-kbl", "Intel HD Graphics 630"),
    (0x8086, 0x5926): ("intel-kbl", "Intel Iris Plus Graphics 640"),
    (0x8086, 0x5927): ("intel-kbl", "Intel Iris Plus Graphics 650"),
    # Intel Coffee Lake / Comet Lake (new vocabulary, see module docstring)
    (0x8086, 0x3E9B): ("intel-cfl", "Intel UHD Graphics 630"),
    (0x8086, 0x3EA0): ("intel-cfl", "Intel UHD Graphics 620"),
    (0x8086, 0x3EA5): ("intel-cfl", "Intel Iris Plus Graphics 655"),
    (0x8086, 0x9B41): ("intel-cfl", "Intel UHD Graphics 630"),
    (0x8086, 0x9BC4): ("intel-cfl", "Intel UHD Graphics 630"),
    # AMD Polaris
    (0x1002, 0x67DF): ("amd-polaris", "AMD Radeon RX 570/580"),
    (0x1002, 0x67EF): ("amd-polaris", "AMD Radeon RX 560"),
    (0x1002, 0x67FF): ("amd-polaris", "AMD Radeon RX 560"),
    # AMD Vega
    (0x1002, 0x687F): ("amd-vega", "AMD Radeon RX Vega 56/64"),
    (0x1002, 0x69AF): ("amd-vega", "AMD Radeon VII"),
    # AMD Navi (RDNA1, the last Navi Tahoe drives)
    (0x1002, 0x731F): ("amd-navi", "AMD Radeon RX 5700/5700 XT"),
    (0x1002, 0x7340): ("amd-navi", "AMD Radeon RX 5500 XT"),
}

FAMILIES = (
    "intel-ivb", "intel-skl", "intel-kbl", "intel-cfl",
    "amd-polaris", "amd-vega", "amd-navi", "generic-software",
)

# Proven on real hardware by hao-patcher upstream; everything else is a
# defined-but-unverified pack and must be reported as such.
PROVEN = frozenset({"intel-ivb"})


@dataclass(frozen=True)
class Gpu:
    vendor_id: int
    device_id: int
    family: str
    name: str

    @property
    def proven(self) -> bool:
        return self.family in PROVEN

    @property
    def pack(self) -> str:
        return f"packs/gpu/{self.family}.json"


def classify(vendor_id: int, device_id: int) -> Gpu:
    family, name = KNOWN.get(
        (vendor_id, device_id),
        ("generic-software", f"Unknown GPU {vendor_id:04x}:{device_id:04x}"),
    )
    return Gpu(vendor_id, device_id, family, name)


def parse_pci_id(text: str) -> int:
    """Parse an ioreg/system_profiler PCI id like '0x5917' or '5917'."""
    return int(text.strip(), 16)
