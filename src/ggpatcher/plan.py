"""Install planning: a separate APFS container beside Tahoe.

The user requirement is explicit: Golden Gate goes on its own partition,
Tahoe stays. That means a dedicated APFS container (its own System/Data/
Preboot/Recovery volume group), not extra volumes inside Tahoe's container
and never a whole-disk erase (which is all upstream golden-assemble does
today -- see docs/partition.md).

This module only *plans*. It returns the exact diskutil commands an
executor would run, plus refusals. Nothing here writes to a disk.
"""
from __future__ import annotations

from dataclasses import dataclass, field

GIB = 1024 ** 3
MIN_SIZE_GIB = 60          # Golden Gate System/Data + cryptex caches
TAHOE_KEEP_GIB = 40        # never shrink Tahoe's container below this


@dataclass
class DiskState:
    """What preflight measured on the Tahoe machine."""
    whole_disk: str            # e.g. "disk0"
    tahoe_container: str       # e.g. "disk0s2"
    tahoe_container_bytes: int
    tahoe_free_bytes: int      # free inside Tahoe's container
    unallocated_bytes: int = 0  # free GPT space outside any partition


@dataclass
class Plan:
    size_gib: int
    steps: list[str] = field(default_factory=list)
    commands: list[list[str]] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.refusals


def make_plan(disk: DiskState, size_gib: int, name: str = "Golden Gate") -> Plan:
    plan = Plan(size_gib=size_gib)
    want = size_gib * GIB

    if size_gib < MIN_SIZE_GIB:
        plan.refusals.append(
            f"{size_gib}GiB is below the {MIN_SIZE_GIB}GiB minimum")
        return plan

    if disk.unallocated_bytes >= want:
        plan.steps.append(
            f"Use {size_gib}GiB of unallocated GPT space on {disk.whole_disk}; "
            "Tahoe's container is not resized.")
    else:
        shrink_to = disk.tahoe_container_bytes - (want - disk.unallocated_bytes)
        if shrink_to < TAHOE_KEEP_GIB * GIB:
            plan.refusals.append(
                "Not enough room: shrinking Tahoe's container to fit "
                f"{size_gib}GiB would leave it below {TAHOE_KEEP_GIB}GiB.")
            return plan
        if disk.tahoe_free_bytes < want - disk.unallocated_bytes:
            plan.refusals.append(
                "Tahoe's container does not have enough free space to "
                f"shrink by {(want - disk.unallocated_bytes) // GIB}GiB; "
                "free space inside Tahoe first.")
            return plan
        plan.steps.append(
            f"Shrink Tahoe container {disk.tahoe_container} to "
            f"{shrink_to // GIB}GiB, freeing space for a new partition. "
            "Tahoe's volumes are not erased.")
        plan.commands.append(
            ["diskutil", "apfs", "resizeContainer",
             disk.tahoe_container, f"{shrink_to // GIB}G"])

    plan.steps.append(
        f"Create a dedicated APFS container partition '{name}' "
        f"({size_gib}GiB) on {disk.whole_disk}.")
    plan.commands.append(
        ["diskutil", "addPartition", disk.whole_disk,
         "APFS", name, f"{size_gib}G"])

    plan.steps += [
        "Back up the existing ESP (OpenCore) before touching it; "
        "the Tahoe boot path must survive every step.",
        "Assemble Golden Gate into the new container only "
        "(kit assembly, container-target mode). Tahoe's container, "
        "Preboot and Recovery are never written.",
        "Give Golden Gate its own OpenCore (EFI/OC-GoldenGate, slim "
        "copy of Tahoe's, dedicated config; AICPM pair disabled and "
        "DummyPowerManagement on, per the LSM fixups). Tahoe's config "
        "keeps no chainload entry: OpenCore cannot chainload OpenCore "
        "(Nested ReRun / Already started).",
        "Install rEFInd 0.14.2 as the boot entry (official "
        "SourceForge download, SHA256-verified). The firmware "
        "boot entry points at \\EFI\\OC\\OpenCore.efi, so "
        "Tahoe's EFI/OC tree is renamed to EFI/OC-Tahoe and "
        "EFI/OC/OpenCore.efi + EFI/OC/refind.conf become the "
        "rEFInd shim; EFI/BOOT/BOOTx64.efi is rEFInd too "
        "(original kept as BOOTx64-OpenCore.efi) with "
        "EFI/BOOT/refind.conf and EFI/refind/ carrying the same "
        "menu: timeout 5, default 'macOS Tahoe' "
        "(/EFI/OC-Tahoe/OpenCore.efi), 'Golden Gate' "
        "(/EFI/OC-GoldenGate/OpenCore.efi), scanfor manual. "
        "Restore removes the shim, renames OC-Tahoe back to OC "
        "and puts the kept BOOTx64.efi back.",
        "Picker narrowing: each OpenCore shows only its own system "
        "(HideAuxiliary, InstanceIdentifier, APFS-only ScanPolicy, "
        ".contentVisibility in both Preboot/Recovery -- spacebar "
        "included); first Golden Gate boot verbose (-v).",
        "ESP space ensured automatically: cleanup of logs/old "
        "backups (enumerated first, never Tahoe boot material), "
        "then priority trimming essential > GPU/input > audio > "
        "Wi-Fi/Bluetooth > other, exclusions reported.",
        "Volume names: 'Golden Gate' / 'Golden Gate - Data'; "
        "bundle GoldenGatePatcher.app into the Golden Gate Data "
        "volume's /Applications for patch work inside Golden Gate.",
        "bless the Golden Gate System snapshot; the rEFInd menu then "
        "offers both Tahoe (default) and Golden Gate.",
    ]
    return plan
