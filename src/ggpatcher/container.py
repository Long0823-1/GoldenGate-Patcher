"""Validate a target APFS container before assembly writes to it.

Pure functions over `diskutil apfs list -plist` shaped data, so the
refusal logic is testable without a Mac. The invariant, re-checked here
the way hao-patcher's bound_disk re-checks its disk: assembly may write
only inside the one container the user confirmed, that container is not
Tahoe's, and it holds nothing but the placeholder volume a fresh
partition starts with. Anything else is refused, never "fixed".
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .plan import GIB, MIN_SIZE_GIB

CONTAINER_RE = re.compile(r"disk[0-9]+$")
STORE_RE = re.compile(r"(disk[0-9]+)s[0-9]+$")


@dataclass
class ContainerTarget:
    container: str                 # e.g. "disk5" (synthesized APFS disk)
    store: str                     # e.g. "disk0s3" (physical partition)
    whole_disk: str                # e.g. "disk0"
    esp_candidate: str             # e.g. "disk0s1" (first partition)
    size_bytes: int
    refusals: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.refusals


def _containers(apfs_list: dict) -> list[dict]:
    return apfs_list.get("Containers", []) or []


RESUME_ROLES = {"System", "Data", "Preboot", "Recovery", "VM"}


def validate_container(apfs_list: dict, target: str,
                       running_container: str,
                       min_size_gib: int = MIN_SIZE_GIB,
                       placeholder_names: tuple[str, ...] = ("Golden Gate",),
                       resume: bool = False,
                       ) -> ContainerTarget:
    """Check TARGET (a container reference like "disk5") for assembly.

    running_container is Tahoe's APFSContainerReference. The returned
    target carries every refusal found; ok means assembly may proceed.
    """
    result = ContainerTarget(container=target, store="", whole_disk="",
                             esp_candidate="", size_bytes=0)

    if not CONTAINER_RE.fullmatch(target or ""):
        result.refusals.append(f"{target!r} is not a container name (diskN)")
        return result
    if target == running_container:
        result.refusals.append(
            "target is Tahoe's own container; refusing to write to the "
            "running system")
        return result

    matches = [c for c in _containers(apfs_list)
               if c.get("ContainerReference") == target]
    if not matches:
        result.refusals.append(f"container {target} does not exist")
        return result
    if len(matches) > 1:
        result.refusals.append(f"container {target} is ambiguous")
        return result
    container = matches[0]

    stores = container.get("PhysicalStores", []) or []
    if len(stores) != 1:
        result.refusals.append(
            f"expected exactly one physical store, found {len(stores)}")
        return result
    store = stores[0].get("DeviceIdentifier", "")
    m = STORE_RE.fullmatch(store)
    if not m:
        result.refusals.append(f"physical store {store!r} is not a partition")
        return result
    result.store = store
    result.whole_disk = m.group(1)
    result.esp_candidate = f"{result.whole_disk}s1"

    # The store must not be Tahoe's store either (same partition, other name).
    for other in _containers(apfs_list):
        if other.get("ContainerReference") == running_container:
            running_stores = {s.get("DeviceIdentifier")
                              for s in other.get("PhysicalStores", [])}
            if store in running_stores:
                result.refusals.append(
                    "target store is Tahoe's physical store")

    size = container.get("CapacityCeiling") or stores[0].get("Size") or 0
    result.size_bytes = int(size)
    if result.size_bytes and result.size_bytes < min_size_gib * GIB:
        result.refusals.append(
            f"container is {result.size_bytes // GIB}GiB, below the "
            f"{min_size_gib}GiB minimum")

    volumes = container.get("Volumes", []) or []
    if resume:
        # A half-assembled container from a failed run: exactly the
        # five OS volumes group-volumes created, nothing else.
        # hao-assemble still verifies its own build record against
        # the container before writing; this only lets the GUI gate
        # recognise the resume shape instead of refusing it as an
        # existing install.
        roles = [tuple(v.get("Roles", []) or []) for v in volumes]
        flat = [r for role in roles for r in role]
        if sorted(flat) != sorted(RESUME_ROLES) or \
                any(len(role) != 1 for role in roles):
            result.refusals.append(
                "container is not a resumable half-assembled target "
                f"(volume roles: {flat}); refusing")
        return result
    unexpected = []
    for volume in volumes:
        roles = volume.get("Roles", []) or []
        name = volume.get("Name", "")
        if roles:                      # System/Data/Preboot/... = in use
            unexpected.append(f"{name or volume.get('DeviceIdentifier')} "
                              f"(roles {','.join(roles)})")
        elif name and name not in placeholder_names:
            unexpected.append(name)
    if unexpected:
        result.refusals.append(
            "container is not empty (existing volumes: "
            + ", ".join(unexpected)
            + "); refusing to overwrite an install that is already there")

    return result
