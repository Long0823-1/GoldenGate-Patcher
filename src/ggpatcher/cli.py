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

from . import gpu, pipeline, plan as plan_mod, preflight, upstream
from .options import Options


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


def kit_supports_partition_target(kit: Path) -> bool:
    data = upstream.load_declarations(kit)
    return bool(data.get("capabilities", {}).get("partition_target"))


def _options_from(args) -> Options:
    opts = Options.load(args.options) if getattr(args, "options", "") else Options()
    for field in ("mode", "size_gib", "gpu_family", "kit", "esp_device",
                  "container", "partition_name", "usb_device", "esp_dir",
                  "basesystem", "work", "config_mode", "whole_disk",
                  "tahoe_container", "tahoe_container_gib",
                  "tahoe_free_gib"):
        value = getattr(args, field, None)
        if value not in (None, ""):
            setattr(opts, field, value)
    return opts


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


def cmd_install(args) -> int:
    opts = _options_from(args)
    opts.mode = "partition"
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
    else:
        print(f"Existing ESP: {opts.esp_device or '(unspecified)'} "
              "(backed up, then merged; Tahoe keeps booting from it)")
    print("Assembly command:")
    print("   $ " + shlex.join(assemble_command(opts)))

    kit = Path(opts.kit) if opts.kit else None
    gate = []
    if kit is None or not kit_supports_partition_target(kit):
        gate.append(
            "this kit does not declare container-target assembly "
            "(capabilities.partition_target). The inherited assembly "
            "erases a whole disk, which would destroy Tahoe.")
    if kit is not None:
        gate += upstream.kit_manifest_problems(kit)
        gate += upstream.kit_commit_problems(kit, upstream.load_pins())
        gate += upstream.kit_carrier_problems(kit)
    else:
        gate.append("no kit specified; its upstream commits cannot be "
                    "verified against upstream-pins.json")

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
    work = Path(opts.work or "~/gg-build").expanduser()
    if args.pipeline_command == "status":
        return pipeline.run_pipeline(opts, work, execute=False)
    if args.execute and args.elevate:
        argv = [sys.executable, "-m", "ggpatcher", "pipeline", "run",
                "--options", args.options, "--execute",
                "--confirm-container", args.confirm_container]
        handled = pipeline.maybe_elevate(opts, work, argv)
        if handled is not None:
            return handled
    return pipeline.run_pipeline(
        opts, work, execute=args.execute,
        confirm_container=args.confirm_container,
        original_user=os.environ.get("GG_ORIGINAL_USER", ""))


def cmd_pipeline_stage_kit(args) -> int:
    """Record declarations the safety gate checks, beside the kit.

    The staged kit is immutable (hao-assemble verifies kit-files.jsonl),
    so declarations go to the sidecar file, never into kit.json.
    """
    kit = Path(args.kit)
    manifest = kit / "kit.json"
    if not manifest.exists():
        print(f"REFUSED: staged kit not found: {manifest}. "
              "stage-kit本体 (hao-patcher plan/kit) の出力が"
              "必要です。", file=sys.stderr)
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
    import shutil
    import subprocess
    work = Path(args.work)
    clone = work / "hao-patcher"
    pin = upstream.load_pins()["hao-patcher"]["commit"]
    head = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"],
                          capture_output=True, text=True)
    if head.returncode != 0 or head.stdout.strip() != pin:
        print(f"REFUSED: hao-patcher clone {clone} is not at the "
              f"pinned commit {pin[:12]} (HEAD "
              f"{head.stdout.strip()[:12] or 'unreadable'}). "
              "fetch-inputs checks the pin out; refusing to build "
              "hao-assemble from anything else.", file=sys.stderr)
        return 3
    go = shutil.which("go")
    if not go:
        for candidate in (work / "toolchain" / "go" / "bin" / "go",
                          Path("/opt/homebrew/bin/go"),
                          Path("/usr/local/go/bin/go")):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                go = str(candidate)
                break
    if not go:
        print("REFUSED: Go toolchain not found (PATH, "
              f"{work}/toolchain/go/bin/go, /opt/homebrew/bin/go, "
              "/usr/local/go/bin/go). Install Go or place it in the "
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
    efi = Path(args.efi_dir).expanduser()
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
        cache = Path(args.cache).expanduser() if args.cache \
            else Path("~/gg-build/refind").expanduser()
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
    efi = Path(args.efi_dir).expanduser()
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
    plan = import_tahoe.plan_import(
        inv, kexts, acpi, wifi, esp_free_bytes=esp_free)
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
            efi, plan, inv, Path(args.backup).expanduser())
    except (ValueError, FileExistsError, FileNotFoundError) as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    print(f"ESP backup: {result['backup']}")
    print(f"copied: {', '.join(result['copied']) or '(none)'}")
    print("OK: Tahoe configuration imported into OC-GoldenGate. "
          "Tahoe tree untouched.")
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
    sk = pl_sub.add_parser("stage-kit")
    sk.add_argument("--work", required=True)
    sk.add_argument("--kit", required=True)
    sk.set_defaults(fn=cmd_pipeline_stage_kit)
    eb = pl_sub.add_parser("esp-backup")
    eb.add_argument("--work", required=True)
    eb.add_argument("--esp-device", required=True)
    eb.set_defaults(fn=cmd_pipeline_esp_backup)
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
