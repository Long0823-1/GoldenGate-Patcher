"""Uninstall Golden Gate: delete its container, grow Tahoe's
container into the freed space, and clean the ESP boot entry.

User decision 2026-12-31: remove the Golden Gate partition and
merge it back into Tahoe. GUI/CLI shared core, same safety shape
as recreate: the Golden Gate target is re-identified immediately
before deletion (name/placeholder, single store, not the running
container), ambiguity refuses, and there is no path that deletes
or shrinks Tahoe's container -- it is only grown
(resizeContainer ... 0 = fill the contiguous free space).

Order: ESP backup -> delete GG container -> grow Tahoe container
-> ESP cleanup (rEFInd shim undone, OC-Tahoe renamed back to
EFI/OC, OC-GoldenGate and rEFInd files removed). If the ESP
cleanup fails after the container is gone, Tahoe still boots via
the rEFInd menu (its Golden Gate entry is then dead) and the
cleanup can be re-run; that state is reported, not hidden.
Dry-run by default; execution requires --execute,
--confirm-container repeating the identified container, and root
(--elevate asks the admin password once at the start).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

from .container import STORE_RE
from .options import Options
from .privilege import is_root as _is_root
from .recreate import (_esp_backup, _running_container,
                       identify_recreate_target)


def _tahoe_store(apfs_list: dict, running_container: str) -> str:
    for container in apfs_list.get("Containers", []) or []:
        if container.get("ContainerReference") != running_container:
            continue
        stores = container.get("PhysicalStores", []) or []
        if len(stores) == 1:
            store = stores[0].get("DeviceIdentifier", "")
            if STORE_RE.fullmatch(store or ""):
                return store
    return ""


def uninstall_plan(target, running_container: str,
                   tahoe_store: str) -> str:
    return "\n".join([
        "Golden Gate削除・Tahoe統合計画",
        f"  削除対象: {target.container} (store {target.store}, "
        f"{target.size_bytes / 1e9:.1f}GB, volumes: "
        + ", ".join(target.volume_names) + ")",
        f"  起動中Tahoeコンテナ: {running_container} "
        f"(store {tahoe_store}, 削除しません)",
        "  手順: ESPバックアップ -> GGコンテナ削除 -> "
        f"diskutil apfs resizeContainer {tahoe_store} 0 "
        "(Tahoeを空き容量いっぱいへ拡張) -> ESP後始末 "
        "(rEFInd入口を戻し、OC-TahoeをEFI/OCへ、"
        "OC-GoldenGate/rEFIndを削除)",
        "  管理者パスワードは開始時に1回だけ求められます。",
        "  警告: Golden Gate側のデータは消えます。Tahoeは消えません。",
    ])


def _esp_cleanup(opts: Options) -> str:
    """Undo the rEFInd shim and remove Golden Gate ESP files."""
    from . import esp as esp_mod
    if not opts.esp_device:
        return "ESPデバイス未指定のためESP後始末をできません。"
    with esp_mod.borrow_esp_mount(opts.esp_device) as mount_point:
        if not mount_point:
            return f"ESP {opts.esp_device} を確認できません。"
        efi = Path(mount_point) / "EFI"
        if not efi.is_dir():
            return f"{efi} がありません。ESP指定を確認してください。"
        removed = esp_mod.remove_golden_gate_entry(efi)
    print("ESP後始末: " + ", ".join(removed), flush=True)
    return ""


def run_uninstall(opts: Options, work: Path, execute: bool,
                  confirm_container: str = "",
                  runner=None, plist_reader=None,
                  esp_backuper=None, esp_cleaner=None,
                  is_root: bool | None = None,
                  stamp: str = "") -> int:
    """Dry-run (plan) or execute the uninstall flow. Exit code."""
    from . import pipeline
    runner = runner or pipeline.default_runner
    plist_reader = plist_reader or pipeline._diskutil_plist
    esp_backuper = esp_backuper or _esp_backup
    esp_cleaner = esp_cleaner or _esp_cleanup
    root = _is_root() if is_root is None else is_root

    try:
        apfs_list = plist_reader(["apfs", "list", "-plist"])
    except (OSError, ValueError) as exc:
        print(f"REFUSED: diskutilで対象を確認できません ({exc})。"
              "何も削除しません。", file=sys.stderr)
        return 3
    running = _running_container(plist_reader)
    # Size only gates the unrenamed-assembly recognition; a lone
    # placeholder / renamed Data volume matches at any size.
    target = identify_recreate_target(apfs_list, running,
                                      opts.partition_name,
                                      opts.size_gib)
    if not target.ok:
        for refusal in target.refusals:
            print(f"REFUSED: {refusal}", file=sys.stderr)
        return 3
    tahoe_store = _tahoe_store(apfs_list, running)
    if not tahoe_store:
        print("REFUSED: 起動中Tahoeコンテナのstoreを特定できません。"
              "何も削除しません。", file=sys.stderr)
        return 3
    if tahoe_store == target.store:
        print("REFUSED: 対象storeがTahoeと同一です。即停止します。",
              file=sys.stderr)
        return 3
    print(uninstall_plan(target, running, tahoe_store), flush=True)

    if not execute:
        print("Dry run. Nothing was deleted. 実行は --execute "
              f"--confirm-container {target.container} "
              "(管理者パスワードは開始時に1回)。")
        return 0
    if confirm_container != target.container:
        print("REFUSED: --confirm-container must repeat the "
              f"identified Golden Gate container "
              f"({target.container}). Nothing was deleted.",
              file=sys.stderr)
        return 2
    if target.container == running:
        print("REFUSED: 対象が起動中Tahoeコンテナです。即停止します。",
              file=sys.stderr)
        return 3
    if not root:
        print("REFUSED: 削除・統合には管理者権限が必要です。"
              "--elevate で開始時に1回だけ管理者認可してください。",
              file=sys.stderr)
        return 3

    pipeline.emit("uninstall", "running",
                  "GGコンテナ削除・Tahoe統合")
    stamp = stamp or time.strftime("%Y%m%d%H%M%S")
    error = esp_backuper(opts, work, stamp)
    if error:
        pipeline.emit("uninstall", "failed", error)
        print(f"REFUSED: {error} 何も削除しません。", file=sys.stderr)
        return 3

    rc = runner(["diskutil", "apfs", "deleteContainer",
                 target.container])
    if rc != 0:
        pipeline.emit("uninstall", "failed",
                      f"deleteContainer failed (rc={rc})")
        return rc if rc > 0 else 1
    print(f"Golden Gateコンテナ {target.container} を削除しました。",
          flush=True)

    rc = runner(["diskutil", "apfs", "resizeContainer",
                 tahoe_store, "0"])
    if rc != 0:
        pipeline.emit(
            "uninstall", "failed",
            f"resizeContainer failed (rc={rc}); GGは削除済みです。"
            "Tahoe拡張だけ再実行してください: diskutil apfs "
            f"resizeContainer {tahoe_store} 0")
        return rc if rc > 0 else 1
    print(f"Tahoeコンテナ ({tahoe_store}) を拡張しました。",
          flush=True)

    error = esp_cleaner(opts)
    if error:
        pipeline.emit(
            "uninstall", "failed",
            f"ESP後始末に失敗: {error} GG削除とTahoe拡張は完了。"
            "TahoeはrEFIndメニューから起動できます。")
        print(f"REFUSED: ESP後始末に失敗: {error}", file=sys.stderr)
        return 3
    pipeline.emit("uninstall", "done",
                  "Golden Gateを削除しTahoeへ統合、ESP後始末完了")
    print("OK: Golden Gateを削除し、Tahoeへ統合しました。",
          flush=True)
    return 0
