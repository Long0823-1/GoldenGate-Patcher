"""Automatic selection of partitions, ESP, kit and work folder.

User decision 2026-12-30: the GUI must not make the user type
disk numbers (対象コンテナ disk1 / ESP disk0s2 / kitパス were asked
by hand during the real recreate). Detection is read-only
(diskutil list/info) and fail-closed: anything ambiguous or
missing is reported as a problem and left unselected, never
guessed. The destructive confirmations (GUI dialog, CLI
--confirm-container) still apply on top of the detected values,
and every write path re-identifies its target immediately before
writing, so a stale detection cannot redirect a write.

The same detection backs the GUI (on launch + 「自動検出」button,
via `ggpatcher autodetect --json`) and the CLI (empty fields of
install/pipeline/recreate are filled from it). USB devices are
never auto-selected: erasing a disk always needs an explicit
choice.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .container import STORE_RE, find_volume_groups
from .plan import GIB
from .recreate import identify_recreate_target

# Fields detection may fill; keys match Options / GUI state names.
FIELDS = ("container", "esp_device", "kit", "work", "whole_disk",
          "tahoe_container", "tahoe_container_gib", "tahoe_free_gib",
          "efi_dir", "gg_data_dir", "gg_system_dir", "gg_device",
          "running_container", "gg_size_gb", "usb_candidates",
          "gg_candidates", "basesystem")


@dataclass
class Detection:
    values: dict = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def to_dict(self) -> dict:
        return {"values": self.values, "problems": self.problems,
                "notes": self.notes, "ok": self.ok}

    def render(self) -> str:
        labels = {
            "container": "対象コンテナ (Golden Gate)",
            "esp_device": "ESPデバイス",
            "kit": "kitパス",
            "work": "作業フォルダ",
            "whole_disk": "Tahoeのディスク",
            "tahoe_container": "Tahoeコンテナ (store)",
            "tahoe_container_gib": "Tahoeコンテナ容量 GiB",
            "tahoe_free_gib": "Tahoe空き容量 GiB",
            "efi_dir": "EFIフォルダ",
            "gg_data_dir": "GG Data",
            "gg_system_dir": "GG System",
            "gg_device": "GG System device",
            "running_container": "起動中コンテナ (Tahoe、対象にしない)",
            "gg_size_gb": "Golden Gate容量 GB",
        }
        lines = ["自動検出結果 (読み取りのみ、何も書き込んでいません)"]
        for key in FIELDS:
            if key in self.values:
                lines.append(f"  {labels.get(key, key)}: "
                             f"{self.values[key]}")
        for note in self.notes:
            lines.append(f"  {note}")
        for problem in self.problems:
            lines.append(f"  未選択: {problem}")
        return "\n".join(lines)


def _store(container: dict) -> str:
    stores = container.get("PhysicalStores") or []
    if len(stores) != 1:
        return ""
    return str(stores[0].get("DeviceIdentifier") or "")


def _esp_candidates(disk_list: dict, whole_disk: str) -> list[dict]:
    """EFI partitions on WHOLE_DISK from `diskutil list -plist`."""
    found = []
    for disk in disk_list.get("AllDisksAndPartitions") or []:
        if disk.get("DeviceIdentifier") != whole_disk:
            continue
        for part in disk.get("Partitions") or []:
            content = str(part.get("Content") or "")
            volume = str(part.get("VolumeName") or "")
            if content == "EFI" or volume == "EFI":
                found.append(part)
    return found


def gg_candidates(apfs_list: dict, running_container: str,
                  partition_name: str = "Golden Gate",
                  size_gib: int = 86) -> list[dict]:
    """Every container recognisable as Golden Gate, for the
    install-disk choice. The running Tahoe container is never
    a candidate."""
    found = []
    for container in apfs_list.get("Containers") or []:
        ref = container.get("ContainerReference", "")
        if not ref or ref == running_container:
            continue
        stores = container.get("PhysicalStores") or []
        if len(stores) != 1:
            continue
        names = [v.get("Name", "")
                 for v in container.get("Volumes") or []]
        if f"{partition_name} - Data" not in names \
                and names != [partition_name]:
            continue
        store = str(stores[0].get("DeviceIdentifier") or "")
        match = STORE_RE.fullmatch(store)
        found.append({
            "container": ref, "store": store,
            "whole_disk": match.group(1) if match else "",
            "size_gb": round(int(container.get(
                "CapacityCeiling") or 0) / 1e9, 1),
            "volumes": names})
    return found


def detect(apfs_list: dict, disk_list: dict, running_container: str,
           kit_candidates: list[str] | None = None,
           work: str = "", partition_name: str = "Golden Gate",
           size_gib: int = 86,
           selected_container: str = "") -> Detection:
    """Pure detection over diskutil-shaped data. Fail-closed."""
    result = Detection()
    values = result.values
    if work:
        values["work"] = work
    if not running_container:
        result.problems.append(
            "起動中コンテナを特定できません。Tahoeを誤って対象に"
            "しないため、パーティションは自動選択しません。")
        return result
    values["running_container"] = running_container

    containers = apfs_list.get("Containers") or []
    tahoe = next((c for c in containers
                  if c.get("ContainerReference") == running_container),
                 None)
    if tahoe is None:
        result.problems.append(
            f"起動中コンテナ {running_container} がAPFS一覧に"
            "ありません。自動選択しません。")
        return result
    tahoe_store = _store(tahoe)
    match = STORE_RE.fullmatch(tahoe_store or "")
    if not match:
        result.problems.append(
            f"Tahoeのphysical store {tahoe_store!r} を特定"
            "できません。自動選択しません。")
        return result
    values["whole_disk"] = match.group(1)
    values["tahoe_container"] = tahoe_store
    ceiling = int(tahoe.get("CapacityCeiling") or 0)
    free = int(tahoe.get("CapacityFree") or 0)
    if ceiling:
        values["tahoe_container_gib"] = round(ceiling / GIB)
    if free:
        values["tahoe_free_gib"] = round(free / GIB)

    # Golden Gate target: the same identification recreate uses
    # (Data name / placeholder / unrenamed five-volume shape,
    # never the running container, ambiguity refused).
    candidates = gg_candidates(apfs_list, running_container,
                               partition_name, size_gib)
    values["gg_candidates"] = candidates
    if selected_container and any(
            c["container"] == selected_container
            for c in candidates):
        # The one meaningful choice: which disk/container to
        # install into. Everything else is auto-detected.
        chosen = next(c for c in candidates
                      if c["container"] == selected_container)
        values["container"] = chosen["container"]
        values["gg_size_gb"] = chosen["size_gb"]
        result.notes.append(
            f"インストール先として {chosen['container']} "
            f"({chosen['whole_disk']}, {chosen['size_gb']}GB) "
            "を選択しました。")
        target = None
    elif selected_container:
        result.problems.append(
            f"選択された {selected_container} はGolden Gate候補"
            "にありません。自動選択しません。")
        target = None
    else:
        target = identify_recreate_target(
            apfs_list, running_container, partition_name, size_gib)
    if target is not None and target.ok:
        if target.whole_disk != values["whole_disk"]:
            result.problems.append(
                f"Golden Gate候補 {target.container} はTahoeと"
                f"別ディスク ({target.whole_disk}) です。"
                "自動選択しません。")
        else:
            values["container"] = target.container
            if target.size_bytes:
                values["gg_size_gb"] = round(
                    target.size_bytes / 1e9, 1)
            result.notes.append(
                f"対象は {target.container} "
                f"(store {target.store}、volumes: "
                + ", ".join(target.volume_names) + ")")
    elif target is not None:
        result.problems.extend(target.refusals)

    # ESP: exactly one EFI partition on Tahoe's disk, or none.
    esp_disk = values["whole_disk"]
    chosen = next((c for c in values.get("gg_candidates") or []
                   if c["container"] == values.get("container")),
                  None)
    if chosen and chosen["whole_disk"]:
        esp_disk = chosen["whole_disk"]
    esps = _esp_candidates(disk_list, esp_disk)
    if len(esps) == 1:
        esp = esps[0]
        values["esp_device"] = str(esp.get("DeviceIdentifier") or "")
        mount = str(esp.get("MountPoint") or "")
        if mount:
            values["efi_dir"] = str(Path(mount) / "EFI")
    elif not esps:
        result.problems.append(
            f"{esp_disk} にEFIパーティションが"
            "見つかりません。ESPは自動選択しません。")
    else:
        names = ", ".join(str(p.get("DeviceIdentifier"))
                          for p in esps)
        result.problems.append(
            f"EFIパーティションが複数あります ({names})。"
            "推測しないためESPは自動選択しません。")

    # USB candidates for explicit selection (never auto-picked:
    # creating a USB installer erases the device).
    usb = []
    for disk in disk_list.get("AllDisksAndPartitions") or []:
        if disk.get("DeviceIdentifier") == values["whole_disk"]:
            continue
        if disk.get("Internal") is False or \
                str(disk.get("BusProtocol") or "") == "USB":
            usb.append(str(disk.get("DeviceIdentifier") or ""))
    values["usb_candidates"] = [u for u in usb if u]

    # GG volume mount points / System device, when a group exists.
    _tahoe_group, gg_group, _problems = find_volume_groups(
        apfs_list, running_container, partition_name)
    if gg_group is not None:
        if gg_group.device("System"):
            values["gg_device"] = gg_group.device("System")
        for role, key in (("Data", "gg_data_dir"),
                          ("System", "gg_system_dir")):
            mount = str(gg_group.volumes.get(role, {})
                        .get("MountPoint") or "")
            if mount:
                values[key] = mount

    kits = [k for k in (kit_candidates or []) if k]
    if len(kits) == 1:
        values["kit"] = kits[0]
    elif len(kits) > 1:
        result.problems.append(
            "kit候補が複数あります (" + ", ".join(kits)
            + ")。推測しないためkitは自動選択しません。")
    elif work:
        # No kit yet: assign the build output path; the pipeline
        # builds the kit there automatically. Nobody types paths
        # (user decision 2026-12-30).
        values["kit"] = str(Path(work) / "work" / "kit-out")
        result.notes.append(
            "kitは未生成のため、ビルド先 "
            + values["kit"]
            + " を割り当てました (パイプラインが自動生成)。")
    return result


def kit_candidates(work: Path) -> list[str]:
    """Existing staged kits under the usual work folders."""
    roots = [work, Path("~/gg-build").expanduser()]
    found = []
    for root in roots:
        kit = root / "work" / "kit-out"
        if (kit / "kit.json").is_file() \
                and str(kit) not in found:
            found.append(str(kit))
    return found


def collect(work: str = "", partition_name: str = "Golden Gate",
            size_gib: int = 86, plist_reader=None,
            selected_container: str = "") -> Detection:
    """Live read-only detection via diskutil. Never writes."""
    from .pipeline import _diskutil_plist
    from .recreate import _running_container
    reader = plist_reader or _diskutil_plist
    work_path = Path(work or "~/gg-build").expanduser()
    try:
        apfs_list = reader(["apfs", "list", "-plist"])
        disk_list = reader(["list", "-plist"])
    except (OSError, ValueError) as exc:
        result = Detection()
        result.values["work"] = str(work_path)
        result.problems.append(
            f"diskutilで確認できません ({exc})。"
            "パーティションは自動選択しません。")
        return result
    running = _running_container(reader)
    result = detect(apfs_list, disk_list, running,
                    kit_candidates=kit_candidates(work_path),
                    work=str(work_path),
                    partition_name=partition_name,
                    size_gib=size_gib,
                    selected_container=selected_container)
    # EFI folder only when it really exists on the mounted ESP.
    # BaseSystem.dmg for the USB installer: found, never typed.
    for root in (work_path / "inputs", work_path):
        hits = sorted(root.glob("**/BaseSystem.dmg")) \
            if root.is_dir() else []
        if len(hits) == 1:
            result.values["basesystem"] = str(hits[0])
            break
    efi_dir = result.values.get("efi_dir", "")
    if efi_dir and not Path(efi_dir).is_dir():
        del result.values["efi_dir"]
    return result


def fill_options(opts, detection: Detection) -> list[str]:
    """Fill empty Options fields from DETECTION; return filled keys.

    Explicit user values always win. Only partition-mode fields
    are filled; usb_device is never auto-selected.
    """
    filled = []
    for key in ("container", "esp_device", "kit", "work",
                "whole_disk", "tahoe_container"):
        if not getattr(opts, key, "") \
                and detection.values.get(key):
            setattr(opts, key, detection.values[key])
            filled.append(key)
    for key in ("tahoe_container_gib", "tahoe_free_gib"):
        if not getattr(opts, key, 0) \
                and detection.values.get(key):
            setattr(opts, key, detection.values[key])
            filled.append(key)
    return filled
