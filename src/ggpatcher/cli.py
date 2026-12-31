"""ggpatcher CLI. Dry-run by default; writing is gated and fail-closed.

The assembly entry inherited from ARM-Support/hao-patcher erases a whole
disk and refuses the running disk. Until the kit declares container-target
support (kit.json: capabilities.partition_target == true), --execute stops
with rc=3 before any write. That gate is the product's core safety rule:
Tahoe must never be the thing that gets erased.
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

from . import (autodetect, gpu, pipeline, plan as plan_mod,
               preflight, recreate, uninstall, upstream)
from .options import Options
from .paths import Layout, expand
from .privilege import is_root, original_user
from .oc_config import write_plist_if_differs


def cmd_preflight(args) -> int:
    report = preflight.run_preflight(
        esp_device=getattr(args, "esp_device", ""),
        config_mode=getattr(args, "config_mode", "separate") or "separate")
    print(report.render())
    return 0 if report.ok else 1


def cmd_gpu(args) -> int:
    g = gpu.classify(gpu.parse_pci_id(args.vendor), gpu.parse_pci_id(args.device))
    print(f"{g.name}  family={g.family}  pack={g.pack}  "
          f"{'proven' if g.proven else 'UNVERIFIED on real hardware'}")
    return 0


def cmd_plan(args) -> int:
    disk = plan_mod.DiskState(
        whole_disk=args.disk,
        tahoe_container=args.container,
        tahoe_container_bytes=args.container_gib * plan_mod.GIB,
        tahoe_free_bytes=args.free_gib * plan_mod.GIB,
        unallocated_bytes=args.unallocated_gib * plan_mod.GIB,
    )
    p = plan_mod.make_plan(disk, args.size_gib)
    for refusal in p.refusals:
        print(f"REFUSED: {refusal}")
    for i, step in enumerate(p.steps, 1):
        print(f"{i}. {step}")
    for cmd in p.commands:
        print("   $ " + shlex.join(cmd))
    print("Plan only -- nothing was written.")
    return 0 if p.ok else 1


# Re-exported; the one implementation lives in upstream.py
# (pipeline importing it from cli was the only import cycle).
kit_supports_partition_target = upstream.kit_supports_partition_target


def _options_from(args) -> Options:
    opts = Options.load(args.options) if getattr(args, "options", "") else Options()
    from dataclasses import fields as _fields
    for field in (f.name for f in _fields(Options)):
        value = getattr(args, field, None)
        if value not in (None, ""):
            setattr(opts, field, value)
    return opts

def _elevated_argv(command: list[str], opts: Options,
                   work: Path) -> list[str]:
    """Re-exec argv carrying ALL options as one JSON file.

    Hand-built flag subsets silently dropped fields (fresh_build
    etc.) across elevation; the options file is the one schema
    GUI and CLI already share."""
    options_path = opts.save(work / "elevated-options.json")
    return [sys.executable, "-m", "ggpatcher", *command,
            "--options", str(options_path)]


# BooleanOptionalAction fields: False must cross elevation as
# --no-<flag>, unlike store_true flags where False is absence.
_BOOL_OPTIONAL = {"verbose_boot", "bundle_assistant_app",
                  "fresh_build", "minimal", "oclp_wifi_bt",
                  "services", "eric_bt", "gpu_accelerate"}


def _reexec_elevated(args, command: list[str], reason: str,
                     extra: list[str] | None = None) -> int:
    """Re-run this command elevated, transferring every parsed
    argument mechanically. Hand-listed flag subsets silently
    dropped fields across elevation (fresh_build, gpu-accelerate
    ...); the namespace is the one list."""
    argv = [sys.executable, "-m", "ggpatcher", *command]
    for key, value in vars(args).items():
        if key in ("fn", "elevate") or key.endswith("_command"):
            continue
        flag = "--" + key.replace("_", "-")
        if isinstance(value, bool):
            if value:
                argv.append(flag)
            elif key in _BOOL_OPTIONAL:
                argv.append("--no-" + key.replace("_", "-"))
        elif isinstance(value, list):
            for item in value:
                argv += [flag, str(item)]
        elif value not in (None, ""):
            argv += [flag, str(value)]
    argv += extra or []
    print(f"管理者パスワードを1回だけ求めます ({reason})。",
          flush=True)
    import subprocess
    return subprocess.run(
        pipeline.elevation_command(argv, original_user())
    ).returncode


def assemble_command(opts: Options) -> list[str]:
    """The golden-assemble.sh invocation for container-target mode.

    Defined here so the GUI, the CLI and the tests all show the exact
    same command. --container/--confirm-container/--esp are the
    hao-patcher ContainerTarget interface; until that side is connected
    and verified, this command is displayed, never run.
    """
    kit = opts.kit or "<kit>"
    work = opts.work or "<work>"
    return ["sh", f"{kit}/assembly-source/golden-assemble.sh", kit, work,
            "--container", opts.container,
            "--confirm-container", opts.container,
            "--esp", opts.esp_device,
            "--no-cryptex-cache"]


def _render_partition_plan(opts: Options) -> bool:
    """Print the partition plan when Tahoe's sizes are known."""
    if not (opts.tahoe_container_gib and opts.tahoe_free_gib):
        print("Partition plan: Tahoe container size / free space not "
              "given (tahoe_container_gib / tahoe_free_gib), so the "
              "shrink/addPartition steps cannot be computed yet. "
              "Measure with: diskutil apfs list")
        return True
    disk = plan_mod.DiskState(
        whole_disk=opts.whole_disk,
        tahoe_container=opts.tahoe_container or f"{opts.whole_disk}s2",
        tahoe_container_bytes=opts.tahoe_container_gib * plan_mod.GIB,
        tahoe_free_bytes=opts.tahoe_free_gib * plan_mod.GIB,
    )
    p = plan_mod.make_plan(disk, opts.size_gib, opts.partition_name)
    print("Partition plan:")
    for refusal in p.refusals:
        print(f"  REFUSED: {refusal}")
    for i, step in enumerate(p.steps, 1):
        print(f"  {i}. {step}")
    for cmd in p.commands:
        print("     $ " + shlex.join(cmd))
    return p.ok


def _autofill(opts: Options) -> None:
    """Fill empty partition fields by read-only auto-detection.

    Same detection the GUI uses on launch (user decision
    2026-12-30: no hand-typed disk numbers). Explicit values win;
    ambiguous/missing items stay unselected and are shown.
    """
    if opts.container and opts.esp_device and opts.kit:
        return
    detection = autodetect.collect(
        work=opts.work, partition_name=opts.partition_name,
        size_gib=opts.size_gib)
    filled = autodetect.fill_options(opts, detection)
    if filled or detection.problems:
        print(detection.render())
        if filled:
            print("自動選択しました: " + ", ".join(filled)
                  + " (明示指定が優先されます。実行直前に再特定"
                    "されます)")


def cmd_autodetect(args) -> int:
    """Read-only auto-selection of container/ESP/kit/work."""
    detection = autodetect.collect(
        work=args.work, partition_name=args.partition_name,
        size_gib=args.size_gib,
        selected_container=getattr(args, "container", ""))
    if args.json:
        print(json.dumps(detection.to_dict(), indent=1,
                         ensure_ascii=False))
    else:
        print(detection.render())
    return 0 if detection.ok else 1


def cmd_install(args) -> int:
    opts = _options_from(args)
    opts.mode = "partition"
    _autofill(opts)
    problems = opts.validate()
    if problems:
        for problem in problems:
            print(f"REFUSED: {problem}", file=sys.stderr)
        return 2

    # Dry runs always show the full plan; the fail-closed gate below
    # only stops --execute, before any write.
    plan_ok = _render_partition_plan(opts)
    print(f"Target container: {opts.container or '(not created yet)'} "
          f"(partition '{opts.partition_name}', {opts.size_gib}GiB, "
          f"GPU pack: {opts.gpu_family})")
    if opts.config_mode == "separate":
        from . import esp as esp_mod
        print(f"Existing ESP: {opts.esp_device or '(unspecified)'} "
              "(backed up; Golden Gate gets EFI/OC-GoldenGate/ with "
              "its own config.plist, Tahoe config gets no chainload "
              "entry -- OpenCore cannot chainload OpenCore -- and "
              "Tahoe's tree is renamed EFI/OC -> EFI/OC-Tahoe so "
              "the firmware entry \\EFI\\OC\\OpenCore.efi "
              "becomes the rEFInd shim)")
        print(esp_mod.refind_plan().render())
        print("標準動作: 各ピッカーには対応OSだけ表示 "
              "(HideAuxiliary+InstanceIdentifier+APFSのみScanPolicy+"
              ".contentVisibility、スペースキーでも他方は出ない)、"
              "GG側OCはTahoe構成基礎+GG差分のみ、ESP空きは自動確保 "
              "(ログ/旧バックアップ掃除→優先順位 必須>GPU/入力>"
              "音声>Wi-Fi/Bluetooth>その他 で絞り込み、除外は表示)、"
              f"初回verbose (-v) {'ON' if opts.verbose_boot else 'OFF'}、"
              "ボリューム名は Golden Gate / Golden Gate - Data、"
              "アシスタントApp同梱 "
              f"{'ON (GG側Dataの/Applications)' if opts.bundle_assistant_app else 'OFF'}")
    else:
        print(f"Existing ESP: {opts.esp_device or '(unspecified)'} "
              "(backed up, then merged; Tahoe keeps booting from it)")
    print("Assembly command:")
    print("   $ " + shlex.join(assemble_command(opts)))

    # Same kit resolution as the pipeline/recreate gate: an empty
    # kit field means the staged <work>/work/kit-out, and a kit
    # field naming its parent/work root descends to kit-out
    # (real GUI options 2026-12-30 22:19).
    work = Layout.of(opts.work or None).root
    kit = pipeline.resolve_kit_path(opts, work)
    gate = []
    if not kit_supports_partition_target(kit):
        gate.append(
            "this kit does not declare container-target assembly "
            "(capabilities.partition_target). The inherited assembly "
            "erases a whole disk, which would destroy Tahoe.")
    gate += upstream.kit_manifest_problems(kit)
    gate += upstream.kit_commit_problems(kit, upstream.load_pins())
    gate += upstream.kit_carrier_problems(kit)

    if not args.execute:
        for reason in gate:
            print(f"GATE: --execute would stop: {reason}")
        print("Dry run. Nothing was written.")
        return 0 if plan_ok else 1

    if not opts.container:
        print("REFUSED: --container <diskN> is required; the target "
              "container is never guessed.", file=sys.stderr)
        return 2
    if args.confirm_container != opts.container:
        print(f"REFUSED: --confirm-container must repeat the target "
              f"({opts.container}).", file=sys.stderr)
        return 2
    if gate:
        for reason in gate:
            print(f"REFUSED: {reason} Stopping before any write.",
                  file=sys.stderr)
        return 3
    print("REFUSED: container-target assembly is validated and planned, "
          "but launching golden-assemble.sh waits until the hao-patcher "
          "ContainerTarget side is connected and verified. "
          "Stopping before any write.", file=sys.stderr)
    return 3


def cmd_pipeline(args) -> int:
    """Full pipeline: fetch -> build -> KC link -> kit -> assemble.

    With --execute --elevate, the admin password is asked once at the
    start (macOS system dialog); privileged stages (kc-link,
    assemble) reuse that authorization and ordinary stages drop back
    to the original user. Completed stages are skipped on re-run.
    """
    import os
    opts = _options_from(args)
    opts.mode = "partition"
    _autofill(opts)
    work = Layout.of(opts.work or None).root
    if args.pipeline_command == "status":
        return pipeline.run_pipeline(opts, work, execute=False)
    if args.execute and args.elevate:
        argv = _elevated_argv(
            ["pipeline", "run", "--execute",
             "--confirm-container", args.confirm_container],
            opts, work)
        handled = pipeline.maybe_elevate(opts, work, argv)
        if handled is not None:
            return handled
    return pipeline.run_pipeline(
        opts, work, execute=args.execute,
        confirm_container=args.confirm_container,
        original_user=original_user())


def cmd_recreate(args) -> int:
    """Recreate Golden Gate: delete its container, recreate with a
    clear name/size, reassemble from the existing kit.

    GUI equivalent of ~/gg-build/sudo-recreate.sh. Dry-run (plan)
    by default; execution requires --execute and
    --confirm-container repeating the re-identified Golden Gate
    container. With --elevate the admin password is asked once at
    the start. Tahoe's container has no deletion path.
    """
    import os
    opts = _options_from(args)
    opts.mode = "partition"
    if args.size_gib is None and not args.options:
        opts.size_gib = 86
    _autofill(opts)
    work = Layout.of(opts.work or None).root
    if args.recreate_command == "plan" or not args.execute:
        return recreate.run_recreate(opts, work, execute=False)
    if args.elevate and not is_root():
        argv = _elevated_argv(
            ["recreate", "run", "--execute",
             "--confirm-container", args.confirm_container],
            opts, work)
        print("管理者パスワードを1回だけ求めます "
              "(GGコンテナ削除・再作成・再組立)。", flush=True)
        import subprocess
        return subprocess.run(pipeline.elevation_command(
            argv, original_user())).returncode
    return recreate.run_recreate(
        opts, work, execute=True,
        confirm_container=args.confirm_container,
        original_user=original_user())


def cmd_uninstall(args) -> int:
    """Delete Golden Gate, grow Tahoe into the space, clean ESP.

    Dry-run (plan) by default; execution requires --execute and
    --confirm-container repeating the re-identified Golden Gate
    container. With --elevate the admin password is asked once at
    the start. Tahoe's container is only grown, never deleted.
    """
    opts = _options_from(args)
    opts.mode = "partition"
    _autofill(opts)
    work = Layout.of(opts.work or None).root
    if args.uninstall_command == "plan" or not args.execute:
        return uninstall.run_uninstall(opts, work, execute=False)
    if args.elevate and not is_root():
        argv = _elevated_argv(
            ["uninstall", "run", "--execute",
             "--confirm-container", args.confirm_container],
            opts, work)
        print("管理者パスワードを1回だけ求めます "
              "(GGコンテナ削除・Tahoe統合・ESP後始末)。",
              flush=True)
        import subprocess
        return subprocess.run(pipeline.elevation_command(
            argv, original_user())).returncode
    return uninstall.run_uninstall(
        opts, work, execute=True,
        confirm_container=args.confirm_container)


def cmd_pipeline_fresh(args) -> int:
    """List (dry-run) or delete kit/work artifacts for a fresh
    rebuild. Tahoe is never touched; toolchain, ESP backups and
    builder scripts are kept so the pipeline can rebuild."""
    work = Layout.of(args.work).root
    plan = pipeline.fresh_purge_plan(work)
    for target in plan:
        print(f"削除対象: {target}")
    if not args.execute:
        print("Dry run. Nothing was deleted. 実行は --execute "
              f"--confirm-work {work}")
        return 0
    if Layout.of(args.confirm_work).root != work:
        print("REFUSED: --confirm-work must repeat the work "
              "folder. Nothing was deleted.", file=sys.stderr)
        return 2
    try:
        removed = pipeline.fresh_purge(work)
    except (OSError, ValueError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    print(f"fresh: {len(removed)}件削除しました。"
          "次回パイプライン実行で一からビルドします。")
    return 0


def cmd_pipeline_kitbuild(args) -> int:
    """One kit-generation step (kitbuild.py); writes its marker."""
    from . import kitbuild
    work = Path(args.work)
    rc = kitbuild.run_step(args.step, work)
    if rc == 0:
        marker = work / "work" / f"{args.step}.done"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("ok\n")
    return rc


def cmd_pipeline_stage_kit(args) -> int:
    """Record declarations the safety gate checks, beside the kit.

    The staged kit is immutable (hao-assemble verifies kit-files.jsonl),
    so declarations go to the sidecar file, never into kit.json.
    """
    kit = Path(args.kit)
    manifest = kit / "kit.json"
    if not manifest.exists():
        # Kit auto-build (user decision 2026-12-30): the kit is
        # staged by kitbuild (Go plan/kit.Make) from the rows the
        # earlier kitbuild stages generated. Nobody supplies a
        # kit path by hand.
        from . import kitbuild
        print("kit未生成のため自動ビルドします (plan/kit.Make)。",
              flush=True)
        rc = kitbuild.run_step("stage-kit", Path(args.work), kit)
        if rc != 0 or not manifest.exists():
            print(f"REFUSED: kit自動ビルドに失敗しました "
                  f"(rc={rc}, {manifest} がありません)。"
                  "place-inputs〜kernel-repairs段階の完了後に"
                  "再実行してください。",
                  file=sys.stderr)
            return 3
    # Carrier hash format is checked at staging time, not discovered
    # at the recipes layer after the System copy (2026-12-30).
    problems = upstream.kit_manifest_problems(kit)
    problems += upstream.kit_carrier_problems(kit)
    if problems:
        for reason in problems:
            print(f"REFUSED: {reason}", file=sys.stderr)
        return 3
    pins = upstream.load_pins()
    data = {"capabilities": {"partition_target": True}}
    for name in ("hao-patcher", "hao-runtime"):
        key = name.replace("-", "_") + "_commit"
        data[key] = pins.get(name, {}).get("commit", "")
    sidecar = upstream.declarations_path(kit)
    sidecar.write_text(json.dumps(data, indent=1, ensure_ascii=False)
                       + "\n")
    print(f"kit declarations written: {sidecar} (kit.json untouched)")
    return 0


def cmd_pipeline_esp_backup(args) -> int:
    """Back up the whole ESP tree before assembly touches it."""
    import tarfile
    work = Path(args.work)
    out = work / "backup" / "esp-backup.tar"
    if out.exists():
        print(f"ESP backup already exists: {out}")
        return 0
    from . import esp as esp_mod
    # Borrow an existing mount; mount (and unmount) ourselves only
    # when the ESP is not mounted. Never leave a mount we made, and
    # never unmount one that was already there.
    with esp_mod.borrow_esp_mount(args.esp_device) as mount_point:
        if not mount_point:
            print(f"REFUSED: ESP {args.esp_device} を確認できません。",
                  file=sys.stderr)
            return 3
        efi = Path(mount_point) / "EFI"
        if not efi.is_dir():
            print(f"REFUSED: {efi} がありません。ESP指定を確認して"
                  "ください。", file=sys.stderr)
            return 3
        out.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(out, "w") as tar:
            tar.add(efi, arcname="EFI")
    print(f"ESP backup written: {out}")
    return 0


def cmd_pipeline_build_assemble(args) -> int:
    """Build hao-assemble from the pinned hao-patcher clone.

    The binary in the work dir is never trusted as found: it is rebuilt
    from the clone at the pinned commit and a provenance record
    (commit + sha256) is written beside it. The assemble gate refuses
    a missing, stale or tampered binary (2026-12-30: a stale binary
    without the already-unmounted fix failed the real assembly).
    """
    import hashlib
    import os
    import platform
    import subprocess
    work = Path(args.work)
    clone = work / "hao-patcher"
    pin = upstream.load_pins()["hao-patcher"]["commit"]
    # The pin may have moved since fetch-inputs ran (2026-12-30:
    # AirportItlwm reason recorded mid-reinstall); fetch and check
    # the pin out here so a resumed pipeline builds current hao.
    subprocess.run(["git", "-C", str(clone), "fetch",
                    "--filter=blob:none", "origin"],
                   capture_output=True)
    subprocess.run(["git", "-C", str(clone), "checkout",
                    "--detach", pin], capture_output=True)
    head = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if head.returncode != 0 or head.stdout.strip() != pin:
        print(f"REFUSED: hao-patcher clone {clone} is not at the "
              f"pinned commit {pin[:12]} (HEAD "
              f"{head.stdout.strip()[:12] or 'unreadable'}). "
              "fetch-inputs checks the pin out; refusing to build "
              "hao-assemble from anything else.", file=sys.stderr)
        return 3
    # Toolchain Go first, never PATH alone: the GUI elevation
    # strips PATH (ours stage, 2026-12-31). One resolver in
    # kitbuild, shared by GUI and CLI.
    from . import kitbuild
    try:
        go = kitbuild.go_binary(work)
    except kitbuild.KitBuildError as exc:
        print(f"REFUSED: {exc} Install Go or place it in the "
              "work toolchain; refusing to reuse an existing "
              "hao-assemble binary of unknown origin.",
              file=sys.stderr)
        return 3
    arch = {"x86_64": "amd64", "arm64": "arm64"}.get(
        platform.machine(), "amd64")
    binary = work / "hao-assemble"
    tmp = work / "hao-assemble.building"
    env = dict(os.environ, GOOS="darwin", GOARCH=arch,
               CGO_ENABLED="0")
    env["PATH"] = str(Path(go).parent) + os.pathsep + \
        env.get("PATH", "")
    proc = subprocess.run(
        [go, "build", "-o", str(tmp), "./cmd/hao-assemble/"],
        cwd=clone, env=env)
    if proc.returncode != 0:
        print(f"hao-assemble build failed (rc={proc.returncode})",
              file=sys.stderr)
        return proc.returncode
    tmp.chmod(0o755)
    tmp.replace(binary)
    record = {"hao_patcher_commit": pin,
              "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}
    (work / "hao-assemble.json").write_text(
        json.dumps(record, indent=1) + "\n")
    print(f"hao-assemble built from hao-patcher {pin[:12]}: "
          f"{binary} sha256 {record['sha256'][:12]}…")
    return 0



def cmd_pipeline_refind(args) -> int:
    """Install the rEFInd boot entry (separate mode), after ESP backup.

    Fetches rEFInd from the official SourceForge release and
    verifies both SHA256 pins before any ESP write. The firmware
    boot entry points at \\EFI\\OC\\OpenCore.efi, so Tahoe's
    EFI/OC tree is renamed to EFI/OC-Tahoe and EFI/OC becomes the
    rEFInd shim; EFI/BOOT/BOOTx64.efi is rEFInd too (original kept
    as BOOTx64-OpenCore.efi) and EFI/refind/ carries the same
    menu. Merge mode has a single OpenCore picker, so it records
    a skip instead.
    """
    from . import esp as esp_mod
    work = Path(args.work)
    marker_dir = work / "refind"
    if args.config_mode != "separate":
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / "refind-skipped-merge.json").write_text(
            json.dumps({"config_mode": args.config_mode,
                        "skipped": "merge mode uses one OpenCore "
                                   "picker; no rEFInd entry"}) + "\n")
        print("rEFInd入口: マージ方式のため不要 (OpenCoreピッカーで"
              "選択)。スキップを記録しました。")
        return 0
    if not (work / "backup" / "esp-backup.tar").exists():
        print("REFUSED: ESPバックアップが無いためrEFInd入口を"
              "配置しません。", file=sys.stderr)
        return 3
    print(esp_mod.refind_plan().render())
    try:
        refind_efi = esp_mod.fetch_refind(marker_dir)
    except (OSError, ValueError) as exc:
        print(f"REFUSED: rEFInd取得/検証に失敗 ({exc})。"
              "ESPへは書いていません。", file=sys.stderr)
        return 3
    with esp_mod.borrow_esp_mount(args.esp_device) as mount_point:
        if not mount_point:
            print(f"REFUSED: ESP {args.esp_device} を確認できません。",
                  file=sys.stderr)
            return 3
        efi = Path(mount_point) / "EFI"
        try:
            report = esp_mod.install_refind(efi, refind_efi)
        except (OSError, ValueError) as exc:
            print(f"REFUSED: rEFInd配置に失敗 ({exc})。",
                  file=sys.stderr)
            return 3
    record = {
        "version": esp_mod.REFIND_VERSION,
        "url": esp_mod.REFIND_URL,
        "zip_sha256": esp_mod.REFIND_ZIP_SHA256,
        "efi_sha256": esp_mod.REFIND_EFI_SHA256,
        "boot_path": "EFI/BOOT/BOOTx64.efi",
        "boot_conf_path": "EFI/BOOT/refind.conf",
        "retreat_path": f"EFI/BOOT/{esp_mod.BOOT_RETREAT_NAME}",
        "tahoe_path": f"EFI/{esp_mod.TAHOE_OC_DIR}",
        "shim_path": f"EFI/{esp_mod.SHIM_OC_DIR}/OpenCore.efi",
        "shim_conf_path": f"EFI/{esp_mod.SHIM_OC_DIR}/refind.conf",
        "refind_path": "EFI/refind/refind_x64.efi",
        "conf_path": "EFI/refind/refind.conf",
        "renamed_tahoe": report.renamed_tahoe,
        "retreated": report.retreated,
        "already_installed": report.already_installed,
        "tahoe_config_changed": report.tahoe_config_changed,
    }
    marker_dir.mkdir(parents=True, exist_ok=True)
    (marker_dir / "refind-installed.json").write_text(
        json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    print("rEFInd入口を配置しました: Tahoeは EFI/OC-Tahoe へ"
          "リネーム、EFI/OC/OpenCore.efi と EFI/BOOT/BOOTx64.efi "
          "が rEFInd シム "
          f"(元のBOOTx64.efiは EFI/BOOT/{esp_mod.BOOT_RETREAT_NAME} "
          "へ退避、refind restore で戻せます)。"
          "既定は「macOS Tahoe」(timeout 5)。")
    return 0


def cmd_refind(args) -> int:
    """rEFInd entry plan / install / restore on an EFI tree."""
    from . import esp as esp_mod
    if args.refind_command == "plan":
        print(esp_mod.refind_plan().render())
        print(esp_mod.refind_conf())
        print("Plan only -- nothing was written.")
        return 0
    efi = expand(args.efi_dir)
    if not args.execute or not args.confirm:
        print("Dry run. Nothing was written. "
              "Apply with --execute --confirm.")
        print(esp_mod.refind_plan().render())
        return 0
    try:
        if args.refind_command == "restore":
            restored = esp_mod.restore_refind_entry(efi)
            print("rEFIndシムを除去し、EFI/OC-Tahoe を EFI/OC へ"
                  f"戻し、元のBOOTx64.efiへ戻しました: {restored} "
                  "(退避ファイルと EFI/refind/ は残置、"
                  "LauncherOption は Disabled のまま)")
            return 0
        cache = expand(args.cache) if args.cache \
            else Layout.of().refind_cache
        refind_efi = esp_mod.fetch_refind(cache)
        report = esp_mod.install_refind(efi, refind_efi)
    except (OSError, ValueError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    print(f"rEFInd {esp_mod.REFIND_VERSION} を配置しました: "
          f"シム {report.shim_path} + {report.shim_conf_path}、"
          f"Tahoe {report.tahoe_path}、BOOT {report.boot_path} "
          f"(退避: {report.retreat_path}, "
          f"conf: {report.conf_path})")
    return 0


def cmd_import_tahoe(args) -> int:
    """Import Tahoe's working kext/ACPI config into OC-GoldenGate.

    list: inventory + Wi-Fi candidates inferred from Tahoe (JSON with
    --json, for the GUI checklist). plan: sizes/conflicts/ESP fit for
    a selection. apply: dry-run unless --execute --confirm; backs up
    the ESP tree (tar, outside the ESP) before copying. Tahoe's
    tree (OC-Tahoe/ after the rEFInd shim layout, OC/ before it)
    is never written.
    """
    from . import esp as esp_mod
    from . import import_tahoe
    efi = expand(args.efi_dir)
    if not (esp_mod.tahoe_oc_dir(efi) / "config.plist").is_file():
        print(f"REFUSED: Tahoe OpenCore config not found under {efi}",
              file=sys.stderr)
        return 2
    inv = import_tahoe.inventory(efi)
    if args.import_command == "list":
        if args.json:
            print(json.dumps(inv.to_dict(), indent=1,
                             ensure_ascii=False))
            return 0
        mib = 1024 * 1024
        print("Kexts (Tahoe config):")
        for k in inv.kexts:
            mark = "x" if k.enabled else " "
            note = k.excluded_reason or (
                "GG側に既存" if k.in_gg_tree else "")
            print(f"  [{mark}] {k.bundle} "
                  f"{k.size_bytes / mib:.1f}MiB "
                  f"Min={k.min_kernel or '-'} Max={k.max_kernel or '-'}"
                  f" {note}")
        print("ACPI (Tahoe config):")
        for a in inv.acpi:
            mark = "x" if a.enabled else " "
            print(f"  [{mark}] {a.path} {a.size_bytes / mib:.2f}MiB"
                  f"{' GG側に既存' if a.in_gg_tree else ''}")
        print(f"Wi-Fi推測: {inv.wifi_inferred} ({inv.wifi_reason})")
        for c in inv.wifi_candidates:
            print(f"  - {c['label']}: {c['note']} / {c['companion']}"
                  f"{' [Tahoeに実体あり]' if c['present_in_tahoe'] else ''}")
        return 0

    def split(value):
        return [v for v in (value or "").split(",") if v]

    if args.select_kext or args.select_acpi:
        kexts, acpi = split(args.select_kext), split(args.select_acpi)
    else:
        kexts, acpi = import_tahoe.default_selection(inv)
    wifi = args.wifi or inv.wifi_inferred
    esp_free = int(args.esp_free_mib * 1024 * 1024)
    if not esp_free:
        import shutil
        esp_free = shutil.disk_usage(efi).free
    # Standard automatic ESP ensuring: cleanup candidates are
    # enumerated in the plan before any deletion, then priority
    # trimming (essential > GPU/input > audio > Wi-Fi/Bluetooth).
    cleanup = esp_mod.esp_cleanup_plan(efi)
    plan = import_tahoe.plan_import(
        inv, kexts, acpi, wifi, esp_free_bytes=esp_free,
        auto_trim=not args.no_auto_trim,
        cleanup_bytes=cleanup.total_bytes,
        cleanup_items=[i.render() for i in cleanup.items])
    print(f"Wi-Fi選択: {wifi} ({inv.wifi_reason})")
    print(plan.render())
    if args.import_command == "plan":
        print("Plan only -- nothing was written.")
        return 0 if plan.fits and not plan.conflicts else 1
    if not args.execute:
        print("Dry run. Nothing was written. "
              "Apply with --execute --confirm.")
        return 0 if plan.fits and not plan.conflicts else 1
    if not args.confirm:
        print("REFUSED: --confirm is required to apply.",
              file=sys.stderr)
        return 2
    if not args.backup:
        print("REFUSED: --backup <path.tar> is required (ESP backup "
              "outside the ESP).", file=sys.stderr)
        return 2
    try:
        result = import_tahoe.apply_import(
            efi, plan, inv, expand(args.backup))
    except (ValueError, FileExistsError, FileNotFoundError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    print(f"ESP backup: {result['backup']}")
    if result.get("cleanup_deleted"):
        print("ESP自動掃除で削除: "
              + ", ".join(result["cleanup_deleted"])
              + f" ({result['cleanup_freed_bytes'] / 1048576:.1f}MiB確保)")
    if result.get("dropped"):
        print("優先順位で除外: " + ", ".join(result["dropped"]))
    print(f"copied: {', '.join(result['copied']) or '(none)'}")
    print("OK: Tahoe configuration imported into OC-GoldenGate. "
          "Tahoe tree untouched.")
    return 0


def _backup_esp_tar(efi: Path, backup: Path) -> None:
    import tarfile
    if backup.exists():
        raise FileExistsError(f"backup already exists: {backup}")
    backup.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(backup, "w") as tar:
        tar.add(efi, arcname="EFI")


def _picker_config_plan(efi: Path, verbose_boot: bool):
    """(tahoe path/config/report, gg path/config/report) standard."""
    import plistlib
    from . import esp as esp_mod
    tahoe_dir = esp_mod.tahoe_oc_dir(efi)
    tahoe_path = tahoe_dir / "config.plist"
    tahoe = plistlib.loads(tahoe_path.read_bytes())
    tahoe_new, _changed = esp_mod.prepare_tahoe_config_for_refind(tahoe)
    tahoe_id = tahoe_new["Misc"]["Boot"].get(
        "InstanceIdentifier", esp_mod.TAHOE_INSTANCE_ID)
    gg_path = efi / esp_mod.GG_OC_DIR / "config.plist"
    gg_new = gg_report = None
    if gg_path.is_file():
        gg = plistlib.loads(gg_path.read_bytes())
        gg_new, gg_report = esp_mod.apply_picker_config(
            gg, esp_mod.GG_INSTANCE_ID, clear_entries=True,
            verbose_boot=verbose_boot,
            nvram_boot_args=esp_mod.read_nvram_boot_args())
        esp_mod.disable_missing_gg_entries(
            gg_new, efi / esp_mod.GG_OC_DIR)
    return (tahoe_path, tahoe, tahoe_new, tahoe_id,
            gg_path, gg_new, gg_report)


def cmd_picker(args) -> int:
    """Picker narrowing / verbose standard, plan or apply.

    Config side: Tahoe picker shows Tahoe only, Golden Gate
    picker shows Golden Gate only (HideAuxiliary, distinct
    InstanceIdentifier, APFS-only ScanPolicy, GG entries cleared),
    plus the verbose (-v) toggle for Golden Gate. Volume side
    (when Preboot/Recovery dirs are given): .contentVisibility
    targeted at the other instance, so the other system and its
    Recovery stay hidden even with the spacebar.
    """
    import plistlib
    from . import esp as esp_mod
    efi = expand(args.efi_dir)
    if not (esp_mod.tahoe_oc_dir(efi) / "config.plist").is_file():
        print(f"REFUSED: Tahoe OpenCore config not found under {efi}",
              file=sys.stderr)
        return 2
    (tahoe_path, tahoe, tahoe_new, tahoe_id,
     gg_path, gg_new, gg_report) = _picker_config_plan(
        efi, args.verbose_boot)
    print(f"Tahoeピッカー: Tahoeのみ表示 "
          f"(InstanceIdentifier={tahoe_id}, HideAuxiliary, "
          f"ScanPolicy={tahoe_new['Misc']['Security']['ScanPolicy']} "
          "APFSのみ)")
    if gg_new is not None:
        print(f"Golden Gateピッカー: Golden Gateのみ表示 "
              f"(InstanceIdentifier={esp_mod.GG_INSTANCE_ID}, "
              "HideAuxiliary, ScanPolicy="
              f"{gg_new['Misc']['Security']['ScanPolicy']}, "
              f"verbose (-v) {'ON' if args.verbose_boot else 'OFF'})")
        for change in gg_report.changes:
            print(f"  GG config: {change}")
    else:
        print("Golden Gate configがまだありません "
              "(separate-config / pipeline gg-config で生成)")
    volumes = []
    for label, value, hide_id, kind in (
            ("Tahoe Preboot", args.tahoe_preboot,
             esp_mod.GG_INSTANCE_ID, "preboot"),
            ("Tahoe Recovery", args.tahoe_recovery,
             esp_mod.GG_INSTANCE_ID, "recovery"),
            ("Golden Gate Preboot", args.gg_preboot, tahoe_id,
             "preboot"),
            ("Golden Gate Recovery", args.gg_recovery, tahoe_id,
             "recovery")):
        if value:
            volumes.append((label, expand(value),
                            hide_id, kind))
            print(f"{label}: {hide_id}:Disabled を"
                  ".contentVisibilityへ (他方ピッカーで非表示、"
                  "スペースキーでも出ない)")
    if args.picker_command == "plan" or not args.execute:
        print("Plan only -- nothing was written. "
              "Apply with --execute --confirm --backup <tar>.")
        return 0
    if not args.confirm or not args.backup:
        print("REFUSED: --confirm and --backup <path.tar> are "
              "required to apply.", file=sys.stderr)
        return 2
    try:
        _backup_esp_tar(efi, expand(args.backup))
    except (OSError, FileExistsError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    if tahoe_new != tahoe:
        write_plist_if_differs(tahoe_path, tahoe_new)
        print(f"Tahoe config更新: {tahoe_path}")
    if gg_new is not None:
        write_plist_if_differs(gg_path, gg_new)
        print(f"Golden Gate config更新: {gg_path} "
              f"(verbose {'ON' if args.verbose_boot else 'OFF'})")
    problems = []
    for label, volume_dir, hide_id, kind in volumes:
        report = esp_mod.apply_content_visibility(
            volume_dir, hide_id, kind)
        for written in report.written:
            print(f"  {label}: {written} = {hide_id}:Disabled")
        problems += [f"{label}: {p}" for p in report.problems]
    if problems:
        for problem in problems:
            print(f"REFUSED: {problem}", file=sys.stderr)
        return 3
    print("OK: ピッカー絞り込みを適用しました。")
    return 0


def _wifi_alt_resolve(args, tahoe):
    """(wifi_alt, eric_bt) from CLI choices + Tahoe inference."""
    from . import wifi_alt as wifi_alt_mod
    choice = getattr(args, "wifi_alt", "auto") or "auto"
    wifi_alt = wifi_alt_mod.resolve_wifi_alt(choice, tahoe)
    eric_bt = getattr(args, "eric_bt", None)
    if eric_bt is None:
        eric_bt = wifi_alt != "none"
    label = {"minhnhan": "minhnhan AirportItlwm Golden Gate"
             "ビルド 2.7.115 (Darwin 27限定)",
             "none": "なし"}[wifi_alt]
    how = "Tahoe構成から推測" if choice == "auto" else "明示指定"
    print(f"代替Wi-Fi kext: {label} ({how})")
    print("Eric BlueToolFixup 2.8.1 (macOS 14-27): "
          + ("あり" if eric_bt else "なし"))
    return wifi_alt, eric_bt


def _wifi_alt_plan_lines(efi, wifi_alt, eric_bt):
    from . import wifi_alt as wifi_alt_mod
    lines = []
    for pin, installed in wifi_alt_mod.install_plan(
            efi, wifi_alt, eric_bt):
        lines.append(
            f"  代替kext: {pin.bundle} {pin.version} "
            f"({pin.repo} {pin.tag}、SHA256 pin検証) "
            + ("配置済み" if installed else "取得して配置"))
    return lines


def _wifi_alt_fetch(wifi_alt, eric_bt, cache_dir):
    """Fetch+verify selected pins before any ESP write."""
    from . import wifi_alt as wifi_alt_mod
    fetched = []
    if wifi_alt == "minhnhan":
        fetched.append((wifi_alt_mod.WIFI_PIN,
                        wifi_alt_mod.fetch_pin(
                            wifi_alt_mod.WIFI_PIN, cache_dir)))
    if eric_bt:
        fetched.append((wifi_alt_mod.ERIC_BT_PIN,
                        wifi_alt_mod.fetch_pin(
                            wifi_alt_mod.ERIC_BT_PIN, cache_dir)))
    return fetched


def _wifi_alt_install(efi, fetched):
    """Install fetched kexts, ensuring ESP space first.

    Room on a small ESP comes from removing the gated-off
    Tahoe-build ForbiddenItlwm copy from the GG tree only
    (ESP backup already taken by the caller; Tahoe's tree is
    never touched), then the usual automatic cleanup."""
    import shutil as _shutil
    from . import esp as esp_mod, wifi_alt as wifi_alt_mod
    lines = []
    todo = [(pin, src) for pin, src in fetched
            if wifi_alt_mod.installed_version(efi, pin.bundle)
            != pin.version]
    if not todo:
        return lines
    needed = sum(wifi_alt_mod.bundle_size(src)
                 for _pin, src in todo)
    # Replacing an existing bundle frees its current size.
    for pin, _src in todo:
        current = (Path(efi) / esp_mod.GG_OC_DIR / "Kexts"
                   / pin.bundle)
        if current.is_dir():
            needed -= wifi_alt_mod.bundle_size(current)
    if _shutil.disk_usage(efi).free < needed:
        gated = (Path(efi) / esp_mod.GG_OC_DIR / "Kexts"
                 / "ForbiddenItlwm.kext")
        if gated.is_dir():
            size = wifi_alt_mod.bundle_size(gated)
            _shutil.rmtree(gated)
            lines.append(
                f"ESP空き確保: GG側の無効化済み"
                f"ForbiddenItlwm.kextを削除 "
                f"({size / 1048576:.1f}MiB、Tahoe側は無変更、"
                "ESPバックアップ取得済み)")
    if _shutil.disk_usage(efi).free < needed:
        cleanup = esp_mod.ensure_esp_space(efi, needed)
        lines += [f"ESP: {line}" for line in cleanup.lines()]
    if _shutil.disk_usage(efi).free < needed:
        raise OSError(
            "ESP空き不足: 代替Wi-Fi kextを配置できません "
            f"(必要 {needed / 1048576:.1f}MiB)")
    for pin, src in todo:
        lines.append(wifi_alt_mod.install_kext(efi, pin, src))
    return lines


def _gpu_donor_resolve(args):
    """Tahoe-donor GPU driver plan by CPU + GPU generation.

    Returns (plan, complete). complete is True only when the
    donor set staged/present includes the Metal driver binary;
    until then boot-profile keeps -igfxvesa (software GUI).
    """
    from . import gpu_donor
    choice = getattr(args, "gpu_donor", "auto") or "auto"
    if choice == "none":
        print("TahoeドナーGPU driver: なし (明示指定、"
              "ソフトウェア描画)")
        return None, False
    brand = getattr(args, "cpu_brand", "") \
        or gpu_donor.detect_cpu_brand()
    vendor = device = 0
    pci = getattr(args, "gpu_pci", "") or ""
    if pci and ":" in pci:
        v, d = pci.split(":", 1)
        vendor, device = int(v, 16), int(d, 16)
    else:
        vendor, device = gpu_donor.detect_gpu_pci()
    tahoe_root = Path(getattr(args, "tahoe_root", "") or "/")
    plan = gpu_donor.select_donor_set(
        brand, vendor, device, tahoe_root)
    for line in plan.lines():
        print(f"TahoeドナーGPU driver: {line}")
    staged = getattr(args, "donor_dir", "") or \
        str(Layout.of().gpu_donor_staged)
    complete = plan.complete
    if staged and Path(staged).is_dir():
        problems = gpu_donor.verify_staged(Path(staged))
        if problems:
            complete = False
            for problem in problems:
                print(f"TahoeドナーGPU driver: staging検証失敗 "
                      f"{problem}")
        else:
            complete = True
            print("TahoeドナーGPU driver: staging検証OK "
                  f"({staged})")
    return plan, complete


def cmd_gpu_donor(args) -> int:
    """gpu-donor plan|stage: CPU/GPU generation -> Tahoe donor."""
    from . import gpu_donor
    if args.gpu_donor_command in ("snapshots", "rollback"):
        import subprocess
        device = getattr(args, "gg_device", "") or ""
        if not device:
            print("REFUSED: --gg-device <GG System diskXsY> が必要",
                  file=sys.stderr)
            return 2
        out = subprocess.run(
            ["diskutil", "apfs", "listSnapshots", device],
            capture_output=True, text=True)
        if out.returncode != 0:
            print(f"REFUSED: listSnapshots失敗: {out.stderr.strip()}",
                  file=sys.stderr)
            return 3
        snaps = gpu_donor.parse_snapshots(out.stdout)
        for s in snaps:
            print(f"{s['uuid']} xid={s['xid']}"
                  f"{' (起動snapshot)' if s['boot'] else ''}")
        if args.gpu_donor_command == "snapshots":
            return 0
        try:
            target = gpu_donor.rollback_target(
                snaps, getattr(args, "snapshot", "") or "")
        except ValueError as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 3
        print(f"ロールバック先: {target['uuid']} "
              f"xid={target['xid']}")
        if not getattr(args, "execute", False):
            print("Plan only -- nothing was written. "
                  "--execute でblessする。")
            return 0
        if getattr(args, "elevate", False) and not is_root():
            return _reexec_elevated(
                args, ["gpu-donor", "rollback"],
                "snapshotロールバック",
                extra=["--gg-device", device,
                       "--snapshot", target["uuid"]])
        mount = args.gg_root or ""
        if not mount:
            print("REFUSED: --gg-root <GG System mount> が必要",
                  file=sys.stderr)
            return 2
        res = subprocess.run(
            ["bless", "--mount", mount,
             "--snapshot", target["uuid"], "--setBoot"],
            capture_output=True, text=True)
        if res.returncode != 0:
            print(f"REFUSED: bless失敗: {res.stderr.strip()}",
                  file=sys.stderr)
            return 3
        print(f"OK: 起動snapshotを {target['uuid']} へ戻した")
        return 0
    plan, complete = _gpu_donor_resolve(args)
    if plan is None:
        return 0
    if args.gpu_donor_command == "plan":
        print("Plan only -- nothing was written.")
        return 0 if not plan.problems else 3
    dest = Path(args.donor_dir or
                Layout.of().gpu_donor_staged)
    if args.gpu_donor_command == "overlay":
        overlay_root = Path(
            getattr(args, "overlay_root", "") or
            Layout.of().store_patches)
        try:
            if not (dest / "gpu-donor.json").is_file():
                gpu_donor.stage_complete_donor_set(
                    plan, Path(args.tahoe_root or "/"), dest,
                    getattr(args, "ipsw_tool", "") or "")
            lines = gpu_donor.write_donor_overlay(
                dest, overlay_root)
        except (OSError, ValueError) as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 3
        for line in lines:
            print(line)
        print("OK: 次回組立 (recreate/pipeline) でsnapshot前に"
              "組み込まれる。手作業blessはしない")
        return 0
    if args.gpu_donor_command == "install":
        if getattr(args, "elevate", False) and not is_root():
            return _reexec_elevated(
                args, ["gpu-donor", "install"],
                "GG Systemへの組み込み")
        gg_root = expand(args.gg_root) \
            if args.gg_root else None
        if gg_root is None:
            print("REFUSED: --gg-root <GG System mount> が必要",
                  file=sys.stderr)
            return 2
        try:
            if not (dest / "gpu-donor.json").is_file():
                gpu_donor.stage_complete_donor_set(
                    plan, Path(args.tahoe_root or "/"), dest,
                    getattr(args, "ipsw_tool", "") or "")
            lines = gpu_donor.install_donor_set(dest, gg_root)
        except (OSError, ValueError) as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 3
        for line in lines:
            print(line)
        print("OK: GPU driverをGG Systemへ組み込んだ。"
              "boot-profile適用で-igfxvesaが外れる")
        return 0
    try:
        manifest = gpu_donor.stage_complete_donor_set(
            plan, Path(args.tahoe_root or "/"), dest,
            getattr(args, "ipsw_tool", "") or "")
    except (OSError, ValueError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    print(f"OK: Tahoeドナー {manifest['family']} を "
          f"{dest} へ staging "
          f"({len(manifest['files'])} files, SHA256記録)")
    return 0


def cmd_boot_profile(args) -> int:
    """First-boot profile, plan or apply (2026-12-30 全修正).

    Tahoe identity/quirks/boot-args as the base (hao generic
    overwrite undone), -igfxvesa and amfi_force_policy removed,
    network + Bluetooth kexts on, OCLP Wi-Fi/Bluetooth selectable
    (default inferred from Tahoe, off when absent),
    bluetoothd/searchpartyd/mds enabled, NX/AHCI/IntelCommpage printf
    flood silenced, Tahoe-only BT/Wi-Fi kexts gated to
    Darwin 25, BT NVRAM pair guaranteed, and the GG Data side
    (skip-hello restored + .skipHello while no user,
    bluetooth-retry daemon, Spotlight reset, Tahoe volumes noauto, timezone/host
    names inherited). See boot_profile.py.
    """
    import plistlib
    from . import boot_profile, esp as esp_mod
    efi = expand(args.efi_dir)
    gg_path = efi / esp_mod.GG_OC_DIR / "config.plist"
    if not gg_path.is_file():
        print(f"REFUSED: Golden Gate config not found: {gg_path}",
              file=sys.stderr)
        return 2
    tahoe_path = esp_mod.tahoe_oc_dir(efi) / "config.plist"
    tahoe = plistlib.loads(tahoe_path.read_bytes()) \
        if tahoe_path.is_file() else {}
    oclp = args.oclp_wifi_bt
    if oclp is None:
        oclp = boot_profile.infer_oclp_wifi_bt(tahoe)
        print(f"OCLP Wi-Fi/Bluetoothパッチ: Tahoe構成から推測して"
              f"{'あり' if oclp else 'なし (既定)'}")
    else:
        print(f"OCLP Wi-Fi/Bluetoothパッチ: "
              f"{'あり' if oclp else 'なし'} (明示指定)")
    wifi_alt, eric_bt = _wifi_alt_resolve(args, tahoe)
    _donor_plan, donor_complete = _gpu_donor_resolve(args)
    gg = plistlib.loads(gg_path.read_bytes())
    gg_new, report = boot_profile.apply_boot_profile(
        gg, tahoe or None, minimal=args.minimal, oclp_wifi_bt=oclp,
        services=args.services, wifi_alt=wifi_alt,
        eric_bt=eric_bt, gpu_donor_complete=donor_complete,
        gpu_accelerate=getattr(args, "gpu_accelerate", False))
    for line in _wifi_alt_plan_lines(efi, wifi_alt, eric_bt):
        print(line)
    for change in report.changes:
        print(f"  GG config: {change}")
    if not report.changes:
        print("  GG config: 差分なし (適用済み)")
    tahoe_dir = esp_mod.tahoe_oc_dir(efi)
    bt_plan = boot_profile.kext_files_plan(
        efi, gg_new, tahoe_dir)
    for bundle, _src, _dst, size in bt_plan:
        print(f"  GG Kexts: {bundle} をTahoe構成からコピー "
              f"({size / 1048576:.1f}MiB、ESP空きは自動確保)")
    data_root = expand(args.gg_data_dir) \
        if args.gg_data_dir else None
    if data_root is not None:
        changes = boot_profile.data_side_plan(
            data_root, minimal=args.minimal,
            services=args.services,
            exclude_volume_uuids=args.exclude_volume_uuid)
        for change in changes:
            print(f"  GG Data: {change}")
        if not changes:
            print("  GG Data: launchd差分なし (適用済み)")
    if args.boot_profile_command == "plan" or not args.execute:
        print("Plan only -- nothing was written. "
              "Apply with --execute --confirm --backup <tar>.")
        return 0
    if getattr(args, "elevate", False) and not is_root():
        # Resolved values override the raw flags (last wins).
        return _reexec_elevated(
            args, ["boot-profile", "apply"], "GG Data側の適用",
            extra=["--oclp-wifi-bt" if oclp
                   else "--no-oclp-wifi-bt",
                   "--wifi-alt", wifi_alt,
                   "--eric-bt" if eric_bt else "--no-eric-bt"])
    if not args.confirm or not args.backup:
        print("REFUSED: --confirm and --backup <path.tar> are "
              "required to apply.", file=sys.stderr)
        return 2
    cache_dir = expand(getattr(args, "wifi_cache", "")
                       or "~/.cache/ggpatcher/wifi-alt")
    try:
        fetched = _wifi_alt_fetch(wifi_alt, eric_bt, cache_dir)
    except (OSError, ValueError) as exc:
        print(f"REFUSED: 代替kext取得失敗: {exc}",
              file=sys.stderr)
        return 3
    try:
        _backup_esp_tar(efi, expand(args.backup))
    except (OSError, FileExistsError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    # Write the config first so ESP cleanup never treats a kext
    # this profile enables as unreferenced, then ensure space
    # (logs/junk/old backups) and copy what fits, network/BT
    # first; what does not fit is disabled and reported.
    if gg_new != gg:
        write_plist_if_differs(gg_path, gg_new)
        print(f"Golden Gate config更新: {gg_path}")
    if bt_plan:
        import shutil as _shutil
        needed = sum(size for *_x, size in bt_plan)
        cleanup = esp_mod.ensure_esp_space(efi, needed)
        for line in cleanup.lines():
            print(f"  ESP: {line}")
        free = _shutil.disk_usage(efi).free
        fit, excluded = boot_profile.fit_kext_plan(bt_plan, free)
        for bundle in boot_profile.copy_kext_files(fit):
            print(f"kextコピー: {bundle}")
        if excluded:
            for entry in gg_new.get("Kernel", {}).get("Add", []):
                if entry.get("BundlePath") in {
                        b for b, *_x in excluded}:
                    entry["Enabled"] = False
            write_plist_if_differs(gg_path, gg_new)
            for bundle, _s, _d, size in excluded:
                print(f"ESP空き不足のため除外・無効化: {bundle} "
                      f"({size / 1048576:.1f}MiB)")
    try:
        for line in _wifi_alt_install(efi, fetched):
            print(line)
    except OSError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    for change in boot_profile.quiet_intelcommpage(efi):
        print(change)
    if data_root is not None:
        changes = boot_profile.apply_data_side(
            data_root, minimal=args.minimal, oclp_wifi_bt=oclp,
            services=args.services,
            exclude_volume_uuids=args.exclude_volume_uuid)
        for change in changes:
            print(f"  GG Data: {change}")
    print("OK: 起動プロファイルを適用しました。")
    return 0


def cmd_pipeline_boot_profile(args) -> int:
    """Pipeline stage: minimal first-boot profile post-assembly."""
    import plistlib
    from . import boot_profile, esp as esp_mod
    work = Path(args.work)
    marker_dir = work / "boot-profile"
    marker_dir.mkdir(parents=True, exist_ok=True)
    try:
        tahoe_group, gg_group, problems = _apfs_groups(
            args.partition_name)
    except (OSError, ValueError) as exc:
        print(f"REFUSED: ボリュームを確認できません ({exc})。",
              file=sys.stderr)
        return 3
    if problems or gg_group is None:
        print("REFUSED: " + "; ".join(problems), file=sys.stderr)
        return 3
    record = {"minimal": True, "changes": []}
    with esp_mod.borrow_esp_mount(args.esp_device) as mount:
        if not mount:
            print(f"REFUSED: ESP {args.esp_device} を確認できません。",
                  file=sys.stderr)
            return 3
        efi = Path(mount) / "EFI"
        backup = work / "backup" / "esp-before-boot-profile.tar"
        if not backup.exists():
            _backup_esp_tar(efi, backup)
        tahoe_path = esp_mod.tahoe_oc_dir(efi) / "config.plist"
        tahoe = plistlib.loads(tahoe_path.read_bytes()) \
            if tahoe_path.is_file() else {}
        oclp = boot_profile.infer_oclp_wifi_bt(tahoe)
        record["oclp_wifi_bt"] = oclp
        wifi_alt, eric_bt = _wifi_alt_resolve(args, tahoe)
        record["wifi_alt"] = wifi_alt
        record["eric_bt"] = eric_bt
        fetched = _wifi_alt_fetch(
            wifi_alt, eric_bt, work / "wifi-alt-cache")
        gg_path = efi / esp_mod.GG_OC_DIR / "config.plist"
        gg = plistlib.loads(gg_path.read_bytes())
        _donor_plan, donor_complete = _gpu_donor_resolve(args)
        record["gpu_donor_complete"] = donor_complete
        if _donor_plan is not None:
            record["gpu_donor_family"] = _donor_plan.family
        gg_new, report = boot_profile.apply_boot_profile(
            gg, tahoe or None, minimal=True, oclp_wifi_bt=oclp,
            services=args.services, wifi_alt=wifi_alt,
            eric_bt=eric_bt, gpu_donor_complete=donor_complete,
            gpu_accelerate=getattr(args, "gpu_accelerate", False))
        record["services"] = args.services
        bt_plan = boot_profile.kext_files_plan(
            efi, gg_new, esp_mod.tahoe_oc_dir(efi))
        if gg_new != gg:
            write_plist_if_differs(gg_path, gg_new)
        if bt_plan:
            import shutil as _shutil
            needed = sum(size for *_x, size in bt_plan)
            cleanup = esp_mod.ensure_esp_space(efi, needed)
            record["changes"] += cleanup.lines()
            free = _shutil.disk_usage(efi).free
            fit, excluded = boot_profile.fit_kext_plan(
                bt_plan, free)
            for bundle in boot_profile.copy_kext_files(fit):
                record["changes"].append(f"kextコピー: {bundle}")
            if excluded:
                for entry in gg_new.get("Kernel", {}).get(
                        "Add", []):
                    if entry.get("BundlePath") in {
                            b for b, *_x in excluded}:
                        entry["Enabled"] = False
                write_plist_if_differs(gg_path, gg_new)
                for bundle, _s, _d, size in excluded:
                    record["changes"].append(
                        f"ESP空き不足のため除外・無効化: {bundle} "
                        f"({size / 1048576:.1f}MiB)")
        record["changes"] += report.changes
        record["changes"] += _wifi_alt_install(efi, fetched)
        record["changes"] += boot_profile.quiet_intelcommpage(efi)
    device = gg_group.device("Data")
    with esp_mod.borrow_volume_mount(device) as mount:
        if not mount:
            print(f"REFUSED: Golden Gate Data ({device}) を"
                  "マウントできません。", file=sys.stderr)
            return 3
        exclude = [tahoe_group.uuid(role)
                   for role in ("Data", "System")
                   if tahoe_group is not None] \
            if tahoe_group is not None else []
        changes = boot_profile.apply_data_side(
            Path(mount), minimal=True,
            oclp_wifi_bt=record["oclp_wifi_bt"],
            services=args.services,
            exclude_volume_uuids=exclude)
        record["changes"] += changes
    (marker_dir / "boot-profile.json").write_text(
        json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    for change in record["changes"]:
        print(f"  {change}")
    print("起動プロファイル適用完了 "
          f"(OCLP Wi-Fi/Bluetooth: "
          f"{'あり' if record['oclp_wifi_bt'] else 'なし'})。")
    return 0


def cmd_esp_cleanup(args) -> int:
    """ESP automatic space ensuring: enumerate, then delete.

    Candidates are always listed before any deletion; Tahoe boot
    material is never a candidate. With --needed-mib, deletion
    stops as soon as that much free space is ensured.
    """
    import shutil
    from . import esp as esp_mod
    efi = expand(args.efi_dir)
    if not efi.is_dir():
        print(f"REFUSED: EFI folder not found: {efi}", file=sys.stderr)
        return 2
    free = shutil.disk_usage(efi).free
    plan = esp_mod.esp_cleanup_plan(efi)
    print(f"ESP空き: {free / 1048576:.1f}MiB")
    print(plan.render())
    if args.esp_cleanup_command == "plan" or not args.execute:
        print("Plan only -- nothing was deleted. "
              "Apply with --execute --confirm.")
        return 0
    if not args.confirm:
        print("REFUSED: --confirm is required to delete.",
              file=sys.stderr)
        return 2
    needed = int(args.needed_mib * 1048576) if args.needed_mib else None
    if needed is not None and free >= needed:
        print("既に十分な空きがあるため何も削除しません。")
        return 0
    report = esp_mod.esp_cleanup_apply(efi, plan, needed, free)
    print(report.render())
    if needed is not None and not report.sufficient:
        print(f"不足が残ります: 必要 {needed / 1048576:.1f}MiB / "
              f"確保後 {(free + report.freed_bytes) / 1048576:.1f}MiB。"
              "優先順位による絞り込みで対応します。")
    return 0


def cmd_separate_config(args) -> int:
    """Generate/update OC-GoldenGate from Tahoe's configuration."""
    import shutil
    from . import esp as esp_mod
    efi = expand(args.efi_dir)
    tahoe_dir = esp_mod.tahoe_oc_dir(efi)
    if not (tahoe_dir / "config.plist").is_file():
        print(f"REFUSED: Tahoe OpenCore config not found under {efi}",
              file=sys.stderr)
        return 2
    import plistlib
    tahoe_config = plistlib.loads(
        (tahoe_dir / "config.plist").read_bytes())
    free = int(args.esp_free_mib * 1048576) if args.esp_free_mib \
        else shutil.disk_usage(efi).free
    plan = esp_mod.slim_oc_plan(tahoe_dir, tahoe_config,
                                free_bytes=free,
                                reserve_bytes=512 * 1024)
    print("GG側OCはTahoe構成 (Kext/ACPI/Drivers/設定/SMBIOS) を基礎に、"
          "GG必須差分 (HaoExec、DummyPowerManagement、AICPM無効、"
          "ピッカー絞り込み、verbose) だけ上書きします。")
    print(plan.render())
    print(esp_mod.esp_cleanup_plan(efi).render())
    print(f"verbose (-v): {'ON (初回既定)' if args.verbose_boot else 'OFF'}")
    if args.separate_command == "plan" or not args.execute:
        print("Plan only -- nothing was written. "
              "Apply with --execute --confirm --backup <tar>.")
        return 0
    if not args.confirm or not args.backup:
        print("REFUSED: --confirm and --backup <path.tar> are "
              "required to apply.", file=sys.stderr)
        return 2
    try:
        _backup_esp_tar(efi, expand(args.backup))
        report = esp_mod.install_separate_config(
            efi, args.gpu_family, backup=False,
            verbose_boot=args.verbose_boot, esp_free_bytes=free)
    except (OSError, ValueError, FileExistsError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    if report.cleanup.deleted:
        print(report.cleanup.render())
    if report.excluded:
        print("優先順位で除外: " + ", ".join(report.excluded))
    print(f"OK: {report.gg_config} を生成/更新しました "
          f"(verbose {'ON' if report.verbose_boot else 'OFF'})。")
    return 0


def cmd_assistant_app(args) -> int:
    """Bundle GoldenGatePatcher.app into GG Data /Applications."""
    from . import assistant_app
    source = assistant_app.find_assistant_app(args.app)
    print(f"アシスタントApp: {source or '(見つかりません)'}")
    print(f"配置先: {args.data_volume_dir}/Applications/"
          f"{assistant_app.APP_NAME} "
          "(Golden Gate起動後はLaunchpad / Finderの"
          "「アプリケーション」から起動)")
    if args.assistant_command == "plan" or not args.execute:
        print("Plan only -- nothing was written. "
              "Apply with --execute --confirm.")
        return 0
    if not args.confirm:
        print("REFUSED: --confirm is required.", file=sys.stderr)
        return 2
    try:
        report = assistant_app.install_assistant_app(
            expand(args.data_volume_dir), source)
    except (OSError, ValueError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    print(report.render())
    return 0


def _apfs_groups(partition_name: str):
    """(tahoe group, gg group, problems) via diskutil, read-only."""
    from . import container as container_mod
    from .pipeline import _diskutil_plist
    apfs_list = _diskutil_plist(["apfs", "list", "-plist"])
    root_info = _diskutil_plist(["info", "-plist", "/"])
    running = (root_info.get("APFSContainerReference")
               or root_info.get("ContainerReference") or "")
    return container_mod.find_volume_groups(
        apfs_list, running, partition_name)


def cmd_pipeline_gg_config(args) -> int:
    """Pipeline stage: GG OpenCore from Tahoe's configuration."""
    import plistlib
    import shutil
    from . import esp as esp_mod
    work = Path(args.work)
    marker_dir = work / "gg-config"
    if args.config_mode != "separate":
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / "gg-config-skipped-merge.json").write_text(
            json.dumps({"config_mode": args.config_mode,
                        "skipped": "merge mode shares one config"}) + "\n")
        print("GG側OC生成: マージ方式のため不要。スキップを記録しました。")
        return 0
    if not (work / "backup" / "esp-backup.tar").exists():
        print("REFUSED: ESPバックアップが無いためGG側OCを生成しません。",
              file=sys.stderr)
        return 3
    gpu_family = args.gpu_family if args.gpu_family != "auto" \
        else "generic-software"
    with esp_mod.borrow_esp_mount(args.esp_device) as mount:
        if not mount:
            print(f"REFUSED: ESP {args.esp_device} を確認できません。",
                  file=sys.stderr)
            return 3
        efi = Path(mount) / "EFI"
        try:
            gg_dir = efi / esp_mod.GG_OC_DIR
            if gg_dir.exists() and not (
                    (gg_dir / "config.plist").is_file()
                    and (gg_dir / "OpenCore.efi").is_file()):
                print(f"REFUSED: {gg_dir} はあるがconfig.plist/"
                      "OpenCore.efiがありません。想定外のため停止します。",
                      file=sys.stderr)
                return 3
            if gg_dir.exists():
                # Existing tree (e.g. real-machine run / import):
                # keep its files and entries, re-apply only the
                # standard picker/verbose settings.
                (_tp, tahoe, tahoe_new, _tid,
                 gg_path, gg_new, _rep) = _picker_config_plan(
                     efi, args.verbose_boot)
                if tahoe_new != tahoe:
                    write_plist_if_differs(_tp, tahoe_new)
                if gg_new is not None:
                    write_plist_if_differs(gg_path, gg_new)
                record = {"existing_tree_kept": True,
                          "verbose_boot": args.verbose_boot}
                print("GG側OCは既存ツリーを保持し、ピッカー絞り込み/"
                      f"verbose ({'ON' if args.verbose_boot else 'OFF'})"
                      "だけ再適用しました。")
            else:
                free = shutil.disk_usage(efi).free
                report = esp_mod.install_separate_config(
                    efi, gpu_family, backup=False,
                    verbose_boot=args.verbose_boot,
                    esp_free_bytes=free)
                if report.cleanup.deleted:
                    print(report.cleanup.render())
                if report.excluded:
                    print("優先順位で除外: "
                          + ", ".join(report.excluded))
                record = {"gg_config": report.gg_config,
                          "verbose_boot": report.verbose_boot,
                          "excluded": report.excluded,
                          "cleanup_deleted": [
                              i.path for i in report.cleanup.deleted]}
                print(f"GG側OCを生成しました: {report.gg_config} "
                      "(Tahoe構成基礎、ピッカーはGolden Gateのみ、"
                      f"verbose {'ON' if args.verbose_boot else 'OFF'})")
        except (OSError, ValueError) as exc:
            print(f"REFUSED: GG側OC生成に失敗 ({exc})。",
                  file=sys.stderr)
            return 3
    marker_dir.mkdir(parents=True, exist_ok=True)
    (marker_dir / "gg-config.json").write_text(
        json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    return 0


def cmd_pipeline_picker(args) -> int:
    """Pipeline stage: picker narrowing + volume naming post-assembly."""
    import plistlib
    import subprocess
    from . import container as container_mod
    from . import esp as esp_mod
    work = Path(args.work)
    marker_dir = work / "picker"
    if args.config_mode != "separate":
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / "picker-skipped-merge.json").write_text(
            json.dumps({"config_mode": args.config_mode,
                        "skipped": "merge mode has one picker"}) + "\n")
        print("ピッカー絞り込み: マージ方式のため不要。"
              "スキップを記録しました。")
        return 0
    try:
        tahoe, gg, problems = _apfs_groups(args.partition_name)
    except (OSError, ValueError) as exc:
        print(f"REFUSED: ボリュームを確認できません ({exc})。",
              file=sys.stderr)
        return 3
    if problems or tahoe is None or gg is None:
        print("REFUSED: " + "; ".join(problems), file=sys.stderr)
        return 3
    notes, rename_device = container_mod.volume_name_report(
        gg, args.partition_name)
    for note in notes:
        print(note)
    record = {"tahoe_container": tahoe.container,
              "gg_container": gg.container,
              "gg_system_name": gg.name("System"),
              "gg_data_name": gg.name("Data"),
              "verbose_boot": args.verbose_boot,
              "visibility_written": []}
    # Data volume name standard (sealed System is never renamed).
    if rename_device:
        want = container_mod.gg_volume_names(
            args.partition_name)["Data"]
        # diskutil rename needs the volume mounted; assembly
        # leaves it unmounted (2026-12-30 GUI reinstall).
        mounted_here = subprocess.run(
            ["diskutil", "mount", rename_device],
            capture_output=True, text=True).returncode == 0
        proc = subprocess.run(
            ["diskutil", "rename", rename_device, want],
            capture_output=True, text=True)
        if mounted_here:
            subprocess.run(["diskutil", "unmount", rename_device],
                           capture_output=True, text=True)
        if proc.returncode != 0:
            print(f"REFUSED: Dataボリューム {rename_device} を "
                  f"{want!r} へリネームできません "
                  f"({proc.stderr.strip() or proc.stdout.strip()})。",
                  file=sys.stderr)
            return 3
        record["gg_data_name"] = want
        print(f"Dataボリュームを {want!r} へリネームしました。")
    # Config standard on the ESP (hao posts may have overwritten).
    with esp_mod.borrow_esp_mount(args.esp_device) as mount:
        if not mount:
            print(f"REFUSED: ESP {args.esp_device} を確認できません。",
                  file=sys.stderr)
            return 3
        efi = Path(mount) / "EFI"
        backup = work / "backup" / "esp-before-picker.tar"
        if not backup.exists():
            _backup_esp_tar(efi, backup)
        (tahoe_path, tahoe_cfg, tahoe_new, tahoe_id,
         gg_path, gg_new, _rep) = _picker_config_plan(
             efi, args.verbose_boot)
        if tahoe_new != tahoe_cfg:
            write_plist_if_differs(tahoe_path, tahoe_new)
        if gg_new is not None:
            write_plist_if_differs(gg_path, gg_new)
        record["tahoe_instance_id"] = tahoe_id
    # .contentVisibility in both systems' Preboot/Recovery.
    for group, hide_id, label in (
            (tahoe, esp_mod.GG_INSTANCE_ID, "Tahoe"),
            (gg, tahoe_id, "Golden Gate")):
        for role in ("Preboot", "Recovery"):
            device = group.device(role)
            if not device:
                print(f"REFUSED: {label} {role}ボリュームがありません。",
                      file=sys.stderr)
                return 3
            with esp_mod.borrow_volume_mount(device) as mount:
                if not mount:
                    print(f"REFUSED: {label} {role} ({device}) を"
                          "マウントできません。", file=sys.stderr)
                    return 3
                report = esp_mod.apply_content_visibility(
                    Path(mount), hide_id, role.lower())
            if report.problems:
                print("REFUSED: " + "; ".join(report.problems),
                      file=sys.stderr)
                return 3
            record["visibility_written"] += report.written
            print(f"{label} {role}: {hide_id}:Disabled を適用 "
                  f"({len(report.written)}ファイル更新)")
    try:
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / "picker-applied.json").write_text(
            json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    except OSError as exc:
        # Marker dir may be root-owned from a GUI pipeline run;
        # the picker itself is already applied, so warn only.
        print(f"警告: picker記録を書けません ({exc})")
    print("ピッカー絞り込み完了: TahoeピッカーにはTahoeのみ、"
          "Golden GateピッカーにはGolden Gateのみ表示されます "
          "(スペースキーでも他方は出ません)。")
    return 0


def cmd_pipeline_assistant_app(args) -> int:
    """Pipeline stage: bundle the assistant app into GG Data."""
    import os
    from . import assistant_app
    from . import esp as esp_mod
    work = Path(args.work)
    marker_dir = work / "assistant-app"
    marker_dir.mkdir(parents=True, exist_ok=True)
    if args.no_bundle:
        (marker_dir / "assistant-skipped-off.json").write_text(
            json.dumps({"skipped": "bundle_assistant_app off"}) + "\n")
        print("アシスタントApp同梱: オプションでOFFのためスキップ。")
        return 0
    source = assistant_app.find_assistant_app(args.assistant_app)
    if source is None:
        record = {"skipped": "GoldenGatePatcher.app not found"}
        (marker_dir / "assistant.json").write_text(
            json.dumps(record, indent=1, ensure_ascii=False) + "\n")
        print("アシスタントApp同梱: GoldenGatePatcher.appが見つから"
              "ないためスキップを記録しました (組立自体は完了。"
              "GUIから実行すると同梱されます)。")
        return 0
    try:
        _tahoe, gg, problems = _apfs_groups(args.partition_name)
    except (OSError, ValueError) as exc:
        print(f"REFUSED: ボリュームを確認できません ({exc})。",
              file=sys.stderr)
        return 3
    if problems or gg is None:
        print("REFUSED: " + "; ".join(problems), file=sys.stderr)
        return 3
    device = gg.device("Data")
    with esp_mod.borrow_volume_mount(device) as mount:
        if not mount:
            print(f"REFUSED: Golden Gate Data ({device}) を"
                  "マウントできません。", file=sys.stderr)
            return 3
        try:
            report = assistant_app.install_assistant_app(
                Path(mount), source,
                owner=original_user())
        except (OSError, ValueError) as exc:
            print(f"REFUSED: アシスタントApp配置に失敗 ({exc})。",
                  file=sys.stderr)
            return 3
    record = {"source": report.source,
              "destination": f"/Applications/{assistant_app.APP_NAME}",
              "version": report.version,
              "installed": report.installed,
              "already_current": report.already_current,
              "launch": "Golden Gate起動後、Launchpad / Finderの"
                        "「アプリケーション」からGoldenGatePatcher"}
    (marker_dir / "assistant.json").write_text(
        json.dumps(record, indent=1, ensure_ascii=False) + "\n")
    print(report.render())
    return 0


def cmd_check_upstream(args) -> int:
    statuses = upstream.check_upstream(upstream.load_pins())
    if args.json:
        print(json.dumps(
            [{"name": s.name, "repo": s.repo, "pin": s.pin,
              "head": s.head, "state": s.state, "error": s.error,
              "commits": s.commits} for s in statuses],
            indent=1, ensure_ascii=False))
    else:
        for status in statuses:
            print(status.render())
    return upstream.check_exit_code(statuses)


def cmd_usb(args) -> int:
    opts = _options_from(args)
    opts.mode = "usb"
    problems = opts.validate()
    if problems:
        for problem in problems:
            print(f"REFUSED: {problem}", file=sys.stderr)
        return 2
    print(f"USB target device: {opts.usb_device} "
          "(explicitly selected; its contents would be erased)")
    print("Installer image command:")
    print("   $ " + shlex.join(
        ["scripts/make-usb.sh", "--kit", opts.kit or "<kit>",
         "--esp", opts.esp_dir or "<EFI>",
         "--basesystem", opts.basesystem or "<BaseSystem.dmg>"]))
    if not args.execute:
        print("Dry run. Nothing was written.")
        return 0
    if args.confirm_device != opts.usb_device:
        print(f"REFUSED: --confirm-device must repeat the target "
              f"({opts.usb_device}).", file=sys.stderr)
        return 2
    print("REFUSED: USB image creation is validated and planned, but "
          "writing to the device waits until the container-target "
          "assembly it boots into is connected and verified. "
          "Stopping before any write.", file=sys.stderr)
    return 3


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ggpatcher")
    sub = ap.add_subparsers(dest="command", required=True)

    pf = sub.add_parser("preflight")
    pf.add_argument("--esp-device", default="",
                    help="also assess ESP free space for separate mode")
    pf.add_argument("--config-mode", default="separate",
                    choices=["separate", "merge"])
    pf.set_defaults(fn=cmd_preflight)

    g = sub.add_parser("gpu")
    g.add_argument("--vendor", required=True)
    g.add_argument("--device", required=True)
    g.set_defaults(fn=cmd_gpu)

    p = sub.add_parser("plan")
    p.add_argument("--size-gib", type=int, default=80)
    p.add_argument("--disk", default="disk0")
    p.add_argument("--container", default="disk0s2")
    p.add_argument("--container-gib", type=int, required=True)
    p.add_argument("--free-gib", type=int, required=True)
    p.add_argument("--unallocated-gib", type=int, default=0)
    p.set_defaults(fn=cmd_plan)

    def add_options(parser):
        parser.add_argument("--options", default="",
                            help="JSON options file (the GUI writes this)")
        parser.add_argument("--size-gib", type=int, default=None)
        parser.add_argument("--gpu-family", default="")
        parser.add_argument("--kit", default="")
        parser.add_argument("--esp-device", default="")
        parser.add_argument("--container", default="")
        parser.add_argument("--partition-name", default="")
        parser.add_argument("--usb-device", default="")
        parser.add_argument("--esp-dir", default="")
        parser.add_argument("--basesystem", default="")
        parser.add_argument("--work", default="")
        parser.add_argument("--config-mode", default="",
                            choices=["", "separate", "merge"])
        parser.add_argument("--whole-disk", default="")
        parser.add_argument("--tahoe-container", default="")
        parser.add_argument("--tahoe-container-gib", type=int, default=None)
        parser.add_argument("--tahoe-free-gib", type=int, default=None)
        parser.add_argument("--verbose-boot", action=argparse.BooleanOptionalAction,
                            default=None,
                            help="first Golden Gate boot verbose (-v); "
                                 "default on, --no-verbose-boot after "
                                 "a confirmed boot")
        parser.add_argument("--bundle-assistant-app",
                            action=argparse.BooleanOptionalAction,
                            default=None,
                            help="bundle GoldenGatePatcher.app into "
                                 "Golden Gate Data /Applications "
                                 "(default on)")
        parser.add_argument("--assistant-app", default="",
                            help="path to GoldenGatePatcher.app to "
                                 "bundle (default: auto-detect)")
        parser.add_argument("--fresh-build",
                            action=argparse.BooleanOptionalAction,
                            default=None,
                            help="delete kit/work artifacts and "
                                 "rebuild from scratch (Tahoe kept)")

    i = sub.add_parser("install")
    add_options(i)
    i.add_argument("--execute", action="store_true")
    i.add_argument("--confirm-container", default="")
    i.set_defaults(fn=cmd_install)

    u = sub.add_parser("usb")
    add_options(u)
    u.add_argument("--execute", action="store_true")
    u.add_argument("--confirm-device", default="")
    u.set_defaults(fn=cmd_usb)

    pl = sub.add_parser(
        "pipeline",
        help="full install pipeline (fetch/build/KC link/kit/assemble);"
             " --execute --elevate asks the admin password once")
    pl_sub = pl.add_subparsers(dest="pipeline_command", required=True)
    for name in ("run", "status"):
        pp = pl_sub.add_parser(name)
        add_options(pp)
        pp.add_argument("--execute", action="store_true")
        pp.add_argument("--elevate", action="store_true",
                        help="ask the admin password once at the start")
        pp.add_argument("--confirm-container", default="")
        pp.set_defaults(fn=cmd_pipeline)
    kb = pl_sub.add_parser(
        "kitbuild",
        help="one kit-generation step (place-inputs/prereq-ours/"
             "made-on-mac/payload/ours/kc-link/kernel-repairs)")
    kb.add_argument("step")
    kb.add_argument("--work", required=True)
    kb.set_defaults(fn=cmd_pipeline_kitbuild)
    sk = pl_sub.add_parser("stage-kit")
    sk.add_argument("--work", required=True)
    sk.add_argument("--kit", required=True)
    sk.set_defaults(fn=cmd_pipeline_stage_kit)
    eb = pl_sub.add_parser("esp-backup")
    eb.add_argument("--work", required=True)
    eb.add_argument("--esp-device", required=True)
    eb.set_defaults(fn=cmd_pipeline_esp_backup)
    fr = pl_sub.add_parser(
        "fresh", help="delete kit/work artifacts, rebuild from "
        "scratch (dry-run unless --execute)")
    fr.add_argument("--work", required=True)
    fr.add_argument("--execute", action="store_true")
    fr.add_argument("--confirm-work", default="")
    fr.set_defaults(fn=cmd_pipeline_fresh)
    ba = pl_sub.add_parser("build-assemble")
    ba.add_argument("--work", required=True)
    ba.set_defaults(fn=cmd_pipeline_build_assemble)
    rf = pl_sub.add_parser(
        "refind",
        help="install the rEFInd boot entry (separate mode; "
             "official SourceForge download, SHA256-verified)")
    rf.add_argument("--work", required=True)
    rf.add_argument("--esp-device", required=True)
    rf.add_argument("--config-mode", default="separate",
                    choices=["separate", "merge"])
    rf.set_defaults(fn=cmd_pipeline_refind)
    gc = pl_sub.add_parser(
        "gg-config",
        help="Golden Gate OpenCore from Tahoe's configuration "
             "(ESP auto-ensuring, picker narrowing, verbose)")
    gc.add_argument("--work", required=True)
    gc.add_argument("--esp-device", required=True)
    gc.add_argument("--config-mode", default="separate",
                    choices=["separate", "merge"])
    gc.add_argument("--gpu-family", default="auto")
    gc.add_argument("--verbose-boot",
                    action=argparse.BooleanOptionalAction, default=True)
    gc.set_defaults(fn=cmd_pipeline_gg_config)
    pk = pl_sub.add_parser(
        "picker",
        help="picker narrowing (.contentVisibility) + volume naming")
    pk.add_argument("--work", required=True)
    pk.add_argument("--esp-device", required=True)
    pk.add_argument("--config-mode", default="separate",
                    choices=["separate", "merge"])
    pk.add_argument("--partition-name", default="Golden Gate")
    pk.add_argument("--verbose-boot",
                    action=argparse.BooleanOptionalAction, default=True)
    pk.set_defaults(fn=cmd_pipeline_picker)
    aa = pl_sub.add_parser(
        "assistant-app",
        help="bundle GoldenGatePatcher.app into GG Data /Applications")
    aa.add_argument("--work", required=True)
    aa.add_argument("--partition-name", default="Golden Gate")
    aa.add_argument("--assistant-app", default="")
    aa.add_argument("--no-bundle", action="store_true")
    aa.set_defaults(fn=cmd_pipeline_assistant_app)
    bp = pl_sub.add_parser(
        "boot-profile",
        help="first-boot profile (Tahoe identity/quirks, "
             "network/BT on, OCLP off unless Tahoe has it)")
    bp.add_argument("--work", required=True)
    bp.add_argument("--esp-device", required=True)
    bp.add_argument("--partition-name", default="Golden Gate")
    bp.add_argument("--services",
                    action=argparse.BooleanOptionalAction,
                    default=True,
                    help="bluetoothd/searchpartyd/mds enabled "
                         "(default on)")
    bp.add_argument("--wifi-alt",
                    choices=("auto", "minhnhan", "none"),
                    default="auto",
                    help="alternative Intel Wi-Fi kext "
                         "(default auto from Tahoe)")
    bp.add_argument("--eric-bt",
                    action=argparse.BooleanOptionalAction,
                    default=None,
                    help="Eric BlueToolFixup (default: on with "
                         "a Wi-Fi alternative)")
    bp.add_argument("--gpu-donor", choices=("auto", "none"),
                    default="auto",
                    help="Tahoe-donor GPU driver by CPU+GPU "
                         "generation (default auto)")
    bp.add_argument("--cpu-brand", default="")
    bp.add_argument("--gpu-pci", default="")
    bp.add_argument("--tahoe-root", default="/")
    bp.add_argument("--donor-dir", default="")
    bp.set_defaults(fn=cmd_pipeline_boot_profile)

    rc_top = sub.add_parser(
        "recreate",
        help="recreate Golden Gate: delete its container, recreate "
             "with a clear name/size, reassemble from the existing "
             "kit (picker narrowing, first-boot verbose, ESP "
             "auto-ensuring, assistant app); dry-run by default, "
             "--execute --elevate asks the admin password once; "
             "Tahoe's container is never deleted")
    rc_sub = rc_top.add_subparsers(dest="recreate_command",
                                   required=True)
    for name in ("plan", "run"):
        rp = rc_sub.add_parser(name)
        add_options(rp)
        rp.add_argument("--execute", action="store_true")
        rp.add_argument("--elevate", action="store_true",
                        help="ask the admin password once at the start")
        rp.add_argument("--confirm-container", default="",
                        help="repeat the re-identified Golden Gate "
                             "container to delete (see plan)")
        rp.set_defaults(fn=cmd_recreate)

    un_top = sub.add_parser(
        "uninstall",
        help="delete the Golden Gate container, grow Tahoe's "
             "container into the freed space and clean the ESP "
             "boot entry (rEFInd shim undone, OC-GoldenGate "
             "removed); dry-run by default, --execute --elevate "
             "asks the admin password once; Tahoe is never deleted")
    un_sub = un_top.add_subparsers(dest="uninstall_command",
                                   required=True)
    for name in ("plan", "run"):
        up = un_sub.add_parser(name)
        add_options(up)
        up.add_argument("--execute", action="store_true")
        up.add_argument("--elevate", action="store_true",
                        help="ask the admin password once at the start")
        up.add_argument("--confirm-container", default="",
                        help="repeat the re-identified Golden Gate "
                             "container to delete (see plan)")
        up.set_defaults(fn=cmd_uninstall)

    it = sub.add_parser(
        "import-tahoe",
        help="import Tahoe's working kext/ACPI config into "
             "OC-GoldenGate (Wi-Fi kext selectable, inferred from "
             "the Tahoe setup)")
    it_sub = it.add_subparsers(dest="import_command", required=True)
    for name in ("list", "plan", "apply"):
        ip = it_sub.add_parser(name)
        ip.add_argument("--efi-dir", required=True,
                        help="EFI folder containing Tahoe's tree "
                             "(OC-Tahoe/ after the rEFInd shim, "
                             "OC/ before it) and OC-GoldenGate/")
        ip.add_argument("--json", action="store_true")
        ip.add_argument("--esp-free-mib", type=float, default=0,
                        help="measured ESP free space")
        ip.add_argument("--wifi", default="",
                        help="Wi-Fi bundle choice or 'none' "
                             "(default: inferred from Tahoe)")
        ip.add_argument("--select-kext", default="",
                        help="comma-separated BundlePaths "
                             "(default: enabled Tahoe entries)")
        ip.add_argument("--select-acpi", default="",
                        help="comma-separated ACPI paths")
        ip.add_argument("--backup", default="",
                        help="ESP backup tar path (outside the ESP)")
        ip.add_argument("--no-auto-trim", action="store_true",
                        help="refuse on ESP shortfall instead of the "
                             "standard cleanup + priority trimming")
        ip.add_argument("--execute", action="store_true")
        ip.add_argument("--confirm", action="store_true")
        ip.set_defaults(fn=cmd_import_tahoe)

    rf_top = sub.add_parser(
        "refind",
        help="rEFInd boot entry: plan / install / restore "
             "(separate mode; EFI/OC becomes the rEFInd shim, "
             "Tahoe moves to EFI/OC-Tahoe)")
    rf_sub = rf_top.add_subparsers(dest="refind_command",
                                   required=True)
    for name in ("plan", "install", "restore"):
        rp = rf_sub.add_parser(name)
        rp.add_argument("--efi-dir", default="/Volumes/EFI/EFI",
                        help="EFI folder containing OC/ (Tahoe, "
                             "or the rEFInd shim with Tahoe in "
                             "OC-Tahoe/) and OC-GoldenGate/")
        rp.add_argument("--cache", default="",
                        help="rEFInd download cache "
                             "(default ~/gg-build/refind)")
        rp.add_argument("--execute", action="store_true")
        rp.add_argument("--confirm", action="store_true")
        rp.set_defaults(fn=cmd_refind)

    pk_top = sub.add_parser(
        "picker",
        help="picker narrowing standard: each OpenCore shows only "
             "its own system; verbose (-v) toggle for Golden Gate")
    pk_sub = pk_top.add_subparsers(dest="picker_command", required=True)
    for name in ("plan", "apply"):
        pp = pk_sub.add_parser(name)
        pp.add_argument("--efi-dir", default="/Volumes/EFI/EFI")
        pp.add_argument("--verbose-boot",
                        action=argparse.BooleanOptionalAction,
                        default=True,
                        help="Golden Gate verbose boot (default on "
                             "for first install)")
        pp.add_argument("--tahoe-preboot", default="")
        pp.add_argument("--tahoe-recovery", default="")
        pp.add_argument("--gg-preboot", default="")
        pp.add_argument("--gg-recovery", default="")
        pp.add_argument("--backup", default="")
        pp.add_argument("--execute", action="store_true")
        pp.add_argument("--confirm", action="store_true")
        pp.set_defaults(fn=cmd_picker)

    ec = sub.add_parser(
        "esp-cleanup",
        help="ESP automatic space ensuring: enumerate cleanup "
             "candidates (logs/old backups/unreferenced GG files), "
             "delete only as far as needed; Tahoe boot material "
             "is never a candidate")
    ec_sub = ec.add_subparsers(dest="esp_cleanup_command", required=True)
    for name in ("plan", "apply"):
        ep = ec_sub.add_parser(name)
        ep.add_argument("--efi-dir", default="/Volumes/EFI/EFI")
        ep.add_argument("--needed-mib", type=float, default=0,
                        help="free space to ensure; deletion stops "
                             "once reached")
        ep.add_argument("--execute", action="store_true")
        ep.add_argument("--confirm", action="store_true")
        ep.set_defaults(fn=cmd_esp_cleanup)

    sc = sub.add_parser(
        "separate-config",
        help="generate/update OC-GoldenGate from Tahoe's "
             "configuration (priority trimming + ESP auto-ensuring)")
    sc_sub = sc.add_subparsers(dest="separate_command", required=True)
    for name in ("plan", "apply"):
        sp = sc_sub.add_parser(name)
        sp.add_argument("--efi-dir", default="/Volumes/EFI/EFI")
        sp.add_argument("--gpu-family", default="generic-software")
        sp.add_argument("--verbose-boot",
                        action=argparse.BooleanOptionalAction,
                        default=True)
        sp.add_argument("--esp-free-mib", type=float, default=0)
        sp.add_argument("--backup", default="")
        sp.add_argument("--execute", action="store_true")
        sp.add_argument("--confirm", action="store_true")
        sp.set_defaults(fn=cmd_separate_config)

    aa_top = sub.add_parser(
        "assistant-app",
        help="bundle GoldenGatePatcher.app into the Golden Gate "
             "Data volume's /Applications")
    aa_sub = aa_top.add_subparsers(dest="assistant_command",
                                   required=True)
    for name in ("plan", "apply"):
        ap_ = aa_sub.add_parser(name)
        ap_.add_argument("--data-volume-dir", required=True,
                         help="mounted Golden Gate Data volume root")
        ap_.add_argument("--app", default="",
                         help="GoldenGatePatcher.app path "
                              "(default: auto-detect)")
        ap_.add_argument("--execute", action="store_true")
        ap_.add_argument("--confirm", action="store_true")
        ap_.set_defaults(fn=cmd_assistant_app)

    bp_top = sub.add_parser(
        "boot-profile",
        help="first-boot profile: Tahoe identity/quirks/"
             "boot-args base, -igfxvesa/amfi_force_policy removed, "
             "network+Bluetooth kexts on, OCLP selectable "
             "(default inferred from Tahoe), services enabled, "
             "printf flood silenced, GG Data side fixed")
    bp_sub = bp_top.add_subparsers(dest="boot_profile_command",
                                   required=True)
    for name in ("plan", "apply"):
        bpp = bp_sub.add_parser(name)
        bpp.add_argument("--efi-dir", default="/Volumes/EFI/EFI")
        bpp.add_argument("--gg-data-dir", default="",
                         help="mounted Golden Gate Data root")
        bpp.add_argument("--minimal",
                         action=argparse.BooleanOptionalAction,
                         default=True)
        bpp.add_argument("--oclp-wifi-bt",
                         action=argparse.BooleanOptionalAction,
                         default=None,
                         help="OCLP Wi-Fi/Bluetooth patches "
                              "(default: inferred from Tahoe)")
        bpp.add_argument("--services",
                         action=argparse.BooleanOptionalAction,
                         default=True,
                         help="bluetoothd/searchpartyd/mds enabled "
                              "with Tahoe-inherited Bluetooth kexts "
                              "(default on; --no-services disables)")
        bpp.add_argument("--wifi-alt",
                         choices=("auto", "minhnhan", "none"),
                         default="auto",
                         help="alternative Intel Wi-Fi kext for "
                              "Golden Gate (default auto: "
                              "inferred from Tahoe; minhnhan "
                              "AirportItlwm Golden Gate build, "
                              "SHA256-pinned)")
        bpp.add_argument("--eric-bt",
                         action=argparse.BooleanOptionalAction,
                         default=None,
                         help="Eric BlueToolFixup 2.8.1 "
                              "(macOS 14-27; default: on when "
                              "a Wi-Fi alternative is selected)")

        bpp.add_argument("--gpu-donor",
                         choices=("auto", "none"), default="auto",
                         help="Tahoe-donor GPU driver selected "
                              "by CPU+GPU generation (default "
                              "auto; acceleration only when the "
                              "donor set incl. Metal driver "
                              "binary is complete)")
        bpp.add_argument("--gpu-accelerate",
                         action=argparse.BooleanOptionalAction,
                         default=False,
                         help="enable GPU acceleration "
                              "(-igfxvesa removed) when the "
                              "donor set is complete; default "
                              "off: first boot is software "
                              "rendering (measured kernel panic "
                              "2026-12-30), enable after a "
                              "confirmed desktop")
        bpp.add_argument("--cpu-brand", default="",
                         help="CPU brand string override "
                              "(default: sysctl)")
        bpp.add_argument("--gpu-pci", default="",
                         help="GPU PCI id vendor:device hex "
                              "(default: ioreg)")
        bpp.add_argument("--tahoe-root", default="/",
                         help="Tahoe System root (donor source)")
        bpp.add_argument("--donor-dir", default="",
                         help="staged donor set dir to verify")
        bpp.add_argument("--wifi-cache", default="",
                         help="download cache for pinned "
                              "alternative kexts")
        bpp.add_argument("--exclude-volume-uuid", action="append",
                         default=[],
                         help="Tahoe volume UUID to noauto in GG "
                              "fstab (repeatable; GG Spotlight "
                              "exclusion, Tahoe side untouched)")
        bpp.add_argument("--backup", default="")
        bpp.add_argument("--elevate", action="store_true",
                         help="ask the admin password once "
                              "(GG Data side needs root)")
        bpp.add_argument("--execute", action="store_true")
        bpp.add_argument("--confirm", action="store_true")
        bpp.set_defaults(fn=cmd_boot_profile)

    gd_top = sub.add_parser(
        "gpu-donor",
        help="Tahoe-donor GPU driver selected by CPU+GPU "
             "generation (plan|stage, SHA256 manifest)")
    gd_sub = gd_top.add_subparsers(dest="gpu_donor_command",
                                   required=True)
    for name in ("plan", "stage", "install", "overlay",
                 "snapshots", "rollback"):
        gdp = gd_sub.add_parser(name)
        gdp.add_argument("--gpu-donor",
                         choices=("auto", "none"), default="auto")
        gdp.add_argument("--cpu-brand", default="")
        gdp.add_argument("--gpu-pci", default="",
                         help="vendor:device hex, e.g. 8086:5916")
        gdp.add_argument("--tahoe-root", default="/")
        gdp.add_argument("--donor-dir", default="",
                         help="staging destination / verify dir")
        gdp.add_argument("--gg-root", default="",
                         help="GG System mount (install); "
                              "sealed Systemへの直接書き込みは拒否")
        gdp.add_argument("--overlay-root", default="",
                         help="assembly overlay root (overlay)")
        gdp.add_argument("--ipsw-tool", default="",
                         help="ipsw tool path for dyld extract")
        gdp.add_argument("--elevate", action="store_true",
                         help="ask the admin password once "
                              "(GG System write)")
        gdp.add_argument("--gg-device", default="",
                         help="GG System device diskXsY "
                              "(snapshots|rollback)")
        gdp.add_argument("--snapshot", default="",
                         help="rollback target snapshot UUID")
        gdp.add_argument("--execute", action="store_true",
                         help="rollback: actually bless")
        gdp.set_defaults(fn=cmd_gpu_donor)

    ad = sub.add_parser(
        "autodetect",
        help="read-only auto-selection of the Golden Gate "
             "container, ESP, kit and work folder (same detection "
             "the GUI runs on launch; ambiguous items stay "
             "unselected, never guessed)")
    ad.add_argument("--work", default="")
    ad.add_argument("--partition-name", default="Golden Gate")
    ad.add_argument("--size-gib", type=int, default=86)
    ad.add_argument("--container", default="",
                    help="install-disk choice when several "
                         "Golden Gate candidates exist")
    ad.add_argument("--json", action="store_true")
    ad.set_defaults(fn=cmd_autodetect)

    c = sub.add_parser("check-upstream",
                       help="compare hao-patcher / hao-runtime HEADs "
                            "with upstream-pins.json (rc 0 current, "
                            "1 update available, 2 cannot check)")
    c.add_argument("--json", action="store_true")
    c.set_defaults(fn=cmd_check_upstream)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
