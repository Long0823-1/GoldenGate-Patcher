"""Recreate Golden Gate: delete its container, recreate it with a
clear name, and reassemble from the existing kit.

GUI/CLI equivalent of the verified real-machine script
~/gg-build/sudo-recreate.sh (2026-12-30), extended to the standard
behaviour: after reassembly the pipeline's picker narrowing,
first-boot verbose, ESP space ensuring (gg-config) and assistant
app bundling run again. One admin authorization at the start
(--elevate, macOS system dialog); the password is never seen or
stored here.

Safety: the target is re-identified immediately before deletion by
volume name ("Golden Gate - Data", or a lone "Golden Gate"
placeholder), single physical store and not-the-running-container.
Ambiguity is a refusal, never a guess. There is no path that deletes
Tahoe's container: the running container is excluded during
identification and re-checked against the explicit confirmation.
Dry-run by default; execution requires --execute and
--confirm-container repeating the identified container.
"""
from __future__ import annotations

import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .container import STORE_RE
from .options import Options
from .plan import MIN_SIZE_GIB

# Stages whose completion no longer holds after the container is
# recreated; reset so the pipeline re-runs them (kit, inputs and
# hao-assemble provenance are reused as-is).
RESET_STAGES = ("gg-config", "assemble", "picker",
                "boot-profile", "assistant-app")


@dataclass
class RecreateTarget:
    container: str = ""
    store: str = ""
    whole_disk: str = ""
    size_bytes: int = 0
    volume_names: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.refusals


def identify_recreate_target(apfs_list: dict, running_container: str,
                             partition_name: str = "Golden Gate",
                             size_gib: int = 86,
                             ) -> RecreateTarget:
    """The one Golden Gate container, or a refusal.

    Mirrors sudo-recreate.sh: not the running (Tahoe) container,
    exactly one physical store, and recognisable as Golden Gate by
    its Data volume name or a lone placeholder volume. A completed
    assembly whose Data volume has not been renamed yet (still
    "macOS - Data", exactly the five OS roles) is also recognised
    when its ceiling matches the planned size; the explicit
    confirmation and ambiguity refusal still apply.
    """
    result = RecreateTarget()
    if not running_container:
        result.refusals.append(
            "起動中コンテナを特定できません。Tahoeを誤って削除"
            "しないため停止します。")
        return result
    candidates = []
    for container in apfs_list.get("Containers", []) or []:
        ref = container.get("ContainerReference", "")
        if not ref or ref == running_container:
            continue
        stores = container.get("PhysicalStores", []) or []
        if len(stores) != 1:
            continue
        volumes = container.get("Volumes", []) or []
        names = [v.get("Name", "") for v in volumes]
        roles = sorted(r for v in volumes
                       for r in (v.get("Roles") or []))
        ceiling = int(container.get("CapacityCeiling") or 0)
        planned = size_gib * 1000 ** 3
        unrenamed = roles == ["Data", "Preboot", "Recovery",
                              "System", "VM"] \
            and "macOS - Data" in names \
            and planned * 0.95 <= ceiling <= planned * 1.1
        if f"{partition_name} - Data" not in names \
                and names != [partition_name] and not unrenamed:
            continue
        candidates.append((ref, container, names))
    if not candidates:
        result.refusals.append(
            "Golden Gateコンテナを再特定できません "
            f"(Data {partition_name + ' - Data'!r} または "
            f"placeholder {partition_name!r} のみ、起動中コンテナ"
            "以外)。何も削除しません。")
        return result
    if len(candidates) > 1:
        names = ", ".join(ref for ref, _, _ in candidates)
        result.refusals.append(
            f"Golden Gate候補コンテナが複数あります ({names})。"
            "推測しないため何も削除しません。")
        return result
    ref, container, names = candidates[0]
    store = (container.get("PhysicalStores") or [{}])[0] \
        .get("DeviceIdentifier", "")
    match = STORE_RE.fullmatch(store or "")
    if not match:
        result.refusals.append(
            f"physical store {store!r} is not a partition")
        return result
    result.container = ref
    result.store = store
    result.whole_disk = match.group(1)
    result.size_bytes = int(container.get("CapacityCeiling") or 0)
    result.volume_names = names
    return result


def recreate_plan(opts: Options, target: RecreateTarget,
                  running_container: str) -> str:
    size = opts.size_gib
    lines = [
        "Golden Gate再生成計画",
        f"  削除対象: {target.container} (store {target.store}, "
        f"{target.size_bytes / 1e9:.1f}GB, volumes: "
        + ", ".join(target.volume_names) + ")",
        f"  起動中Tahoeコンテナ: {running_container} (削除しません)",
        f"  再作成: diskutil addPartition {target.whole_disk} APFS "
        f"{opts.partition_name!r} {size}GB",
        "  手順: ESPバックアップ更新 -> GGコンテナ削除 -> "
        "同名・指定サイズで再作成 -> 旧組立状態を退避 -> "
        "kit再利用で再組立 -> GG側OC再生成 (Tahoe構成基礎、"
        "ESP空き自動確保、初回verbose "
        + ("ON" if opts.verbose_boot else "OFF")
        + ") -> ピッカー絞り込み・ボリューム名 -> "
        "アシスタントApp同梱 "
        + ("ON" if opts.bundle_assistant_app else "OFF"),
        "  管理者パスワードは開始時に1回だけ求められます。",
        "  警告: Golden Gate側のデータは消えます。Tahoeは消えません。",
    ]
    return "\n".join(lines)


def _running_container(plist_reader) -> str:
    for path in ("/System/Volumes/Data", "/"):
        try:
            info = plist_reader(["info", "-plist", path])
        except (OSError, ValueError):
            continue
        ref = (info.get("APFSContainerReference")
               or info.get("ContainerReference") or "")
        if ref:
            return ref
    return ""


def _esp_backup(opts: Options, work: Path, stamp: str) -> str:
    """Refresh the ESP backup before deletion (script parity)."""
    from . import esp as esp_mod
    if not opts.esp_device:
        return "ESPデバイス未指定のためESPバックアップを取れません。"
    out = work / "backup" / f"esp-predelete-{stamp}.tar"
    with esp_mod.borrow_esp_mount(opts.esp_device) as mount_point:
        if not mount_point:
            return f"ESP {opts.esp_device} を確認できません。"
        efi = Path(mount_point) / "EFI"
        if not efi.is_dir():
            return f"{efi} がありません。ESP指定を確認してください。"
        out.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(out, "w") as tar:
            tar.add(efi, arcname="EFI")
    print(f"ESP backup written: {out}", flush=True)
    return ""


def run_recreate(opts: Options, work: Path, execute: bool,
                 confirm_container: str = "",
                 runner=None, plist_reader=None,
                 esp_backuper=None, pipeline_runner=None,
                 is_root: bool | None = None,
                 original_user: str = "",
                 sleep=time.sleep, stamp: str = "") -> int:
    """Dry-run (plan) or execute the recreate flow. Exit code."""
    from . import pipeline
    runner = runner or pipeline.default_runner
    plist_reader = plist_reader or pipeline._diskutil_plist
    esp_backuper = esp_backuper or _esp_backup
    if is_root is None:
        import os
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0

    problems = opts.validate()
    if problems:
        for problem in problems:
            print(f"REFUSED: {problem}", file=sys.stderr)
        return 2
    if opts.size_gib < MIN_SIZE_GIB:
        print(f"REFUSED: size {opts.size_gib} below the "
              f"{MIN_SIZE_GIB}GiB minimum", file=sys.stderr)
        return 2

    try:
        apfs_list = plist_reader(["apfs", "list", "-plist"])
    except (OSError, ValueError) as exc:
        print(f"REFUSED: diskutilで対象を確認できません ({exc})。"
              "何も削除しません。", file=sys.stderr)
        return 3
    running = _running_container(plist_reader)
    target = identify_recreate_target(apfs_list, running,
                                      opts.partition_name,
                                      opts.size_gib)
    if not target.ok:
        for refusal in target.refusals:
            print(f"REFUSED: {refusal}", file=sys.stderr)
        return 3
    print(recreate_plan(opts, target, running), flush=True)

    if not execute:
        print("Dry run. Nothing was deleted. 実行は --execute "
              f"--confirm-container {target.container} "
              "(管理者パスワードは開始時に1回)。")
        return 0
    if confirm_container != target.container:
        print(f"REFUSED: --confirm-container must repeat the "
              f"identified Golden Gate container "
              f"({target.container}). Nothing was deleted.",
              file=sys.stderr)
        return 2
    if target.container == running:
        print("REFUSED: 対象が起動中Tahoeコンテナです。即停止します。",
              file=sys.stderr)
        return 3
    if not is_root:
        print("REFUSED: 再生成には管理者権限が必要です。--elevate で"
              "開始時に1回だけ管理者認可してください。",
              file=sys.stderr)
        return 3

    pipeline.emit("recreate", "running",
                  "GGコンテナ削除・再作成")
    stamp = stamp or time.strftime("%Y%m%d%H%M%S")
    error = esp_backuper(opts, work, stamp)
    if error:
        pipeline.emit("recreate", "failed", error)
        print(f"REFUSED: {error} 何も削除しません。", file=sys.stderr)
        return 3

    if opts.fresh_build:
        # Delete kit/work artifacts and rebuild from scratch
        # (user decision 2026-12-30). Tahoe/ESP/toolchain/ESP
        # backup stay; the pipeline re-fetches and re-builds.
        try:
            removed = pipeline.fresh_purge(work)
        except (OSError, ValueError) as exc:
            pipeline.emit("recreate", "failed", str(exc))
            print(f"REFUSED: {exc} 何も削除しません。",
                  file=sys.stderr)
            return 3
        print(f"fresh: kit/作業成果物{len(removed)}件を削除し、"
              "一からビルドします (Tahoeは消しません)。",
              flush=True)

    rc = runner(["diskutil", "apfs", "deleteContainer",
                 target.container])
    if rc != 0:
        pipeline.emit("recreate", "failed",
                      f"deleteContainer failed (rc={rc})")
        return rc if rc > 0 else 1
    rc = runner(["diskutil", "addPartition", target.whole_disk,
                 "APFS", opts.partition_name, f"{opts.size_gib}GB"])
    if rc != 0:
        pipeline.emit("recreate", "failed",
                      f"addPartition failed (rc={rc}); GGコンテナは"
                      "削除済みです。再実行前にパーティション状態を"
                      "確認してください。")
        return rc if rc > 0 else 1
    sleep(3)

    # Fresh assembly state; the old one is kept aside (script parity:
    # assemble-local -> assemble-local.previous-<timestamp>).
    local = work / "work" / "assemble-local"
    if local.exists():
        local.rename(work / "work"
                     / f"assemble-local.previous-{stamp}")
    for marker in ("work/assemble-complete",
                   "picker/picker-applied.json",
                   "assistant-app/assistant.json",
                   "gg-config/gg-config.json"):
        (work / marker).unlink(missing_ok=True)
    state = pipeline.State(work)
    for name in RESET_STAGES:
        state.set(name, "pending", "recreate: container recreated")

    # Re-identify the fresh placeholder container; numbers may have
    # changed after delete/recreate.
    try:
        apfs_list = plist_reader(["apfs", "list", "-plist"])
    except (OSError, ValueError) as exc:
        pipeline.emit("recreate", "failed",
                      f"再作成後のコンテナを確認できません ({exc})")
        return 3
    container, error = pipeline.identify_assemble_target(
        apfs_list, running, opts.partition_name, opts.size_gib)
    if error:
        pipeline.emit("recreate", "failed", error)
        print(f"REFUSED: {error}", file=sys.stderr)
        return 3
    opts.container = container
    pipeline.emit("recreate", "done",
                  f"{target.container} を削除し {container} "
                  f"({opts.partition_name}, {opts.size_gib}GB) "
                  "として再作成。再組立へ進みます。")

    run = pipeline_runner or pipeline.run_pipeline
    return run(opts, work, execute=True,
               confirm_container=container,
               original_user=original_user)
