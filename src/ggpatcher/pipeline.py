"""Full install pipeline: every stage the manual real-machine run did,
orchestrated by the core so the GUI can drive it end to end.

Stages (in order):
  preflight      Tahoe/Intel/SIP/AMFI checks (read-only)
  fetch-inputs   clone pinned upstreams + fetch-inputs.py (SHA256)
  made-on-mac    hao-patcher make-on-mac rows (donors, kernel, ...)
  payload        hao-embed payload generation (PAYLOAD-OK)
  kc-link        Boot KC link with donor kmutil        [privileged]
  stage-kit      stage the installer kit + declarations
  esp-backup     back up the existing ESP before any write to it
  build-assemble build hao-assemble from the pinned hao-patcher clone
                 and record its provenance (commit + sha256); a stale
                 binary left in the work dir is never used
  assemble       hao-assemble into the target container [privileged]

Privilege model ("ask once at the start"): the GUI/CLI starts the
pipeline with --elevate. If privileged stages are still pending and we
are not root, the core re-executes itself once through
`osascript ... with administrator privileges`, which shows the system
password dialog exactly once. The password is handled by macOS only;
it is never seen, stored or logged by this code. Inside the elevated
run, non-privileged stages drop back to the original user
(`sudo -u <user>`) so downloads and build trees stay user-owned, and
only kc-link / assemble run as root. No second prompt.

Resume: each stage records completion in <work>/pipeline-state.json
and is skipped on re-run when its marker/artifact still verifies.
A failed stage stops the pipeline with its name and reason; fixing
the cause and re-running resumes from that stage.

Safety gates are unchanged: the target container must be explicitly
confirmed, Tahoe is never erased (no partitionDisk anywhere), the
kit must declare capabilities.partition_target and its recorded
upstream commits must match upstream-pins.json before assemble runs,
and the ESP is backed up before assembly.
"""
from __future__ import annotations

import inspect
import json
import os
import plistlib
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .container import RESUME_ROLES, validate_container
from .options import Options
from .plan import GIB

# Assembly writes a full System/Data pair; refuse a target whose free
# space could not hold it even if the container ceiling looks right.
MIN_ASSEMBLE_FREE_GIB = 40

STATE_NAME = "pipeline-state.json"

UPSTREAMS = {
    "hao-patcher": "https://github.com/Long0823-1/hao-patcher.git",
    "hao-runtime": "https://github.com/lythka/hao-runtime.git",
    "Linux-Subsystem-for-macOS-ARM-Support":
        "https://github.com/Long0823-1/"
        "Linux-Subsystem-for-macOS-ARM-Support.git",
}


@dataclass
class Stage:
    name: str
    title: str
    privileged: bool = False
    # Marker path (relative to work dir) proving completion; a stage
    # whose marker exists is skipped on resume.
    marker: str = ""
    commands: list[list[str]] = field(default_factory=list)


def stage_plan(opts: Options, work: Path) -> list[Stage]:
    """The stage list with concrete commands for this work layout.

    Layout mirrors the verified manual run (~/gg-build on the
    IdeaPad): clones, inputs/, store/, work/ under one root.
    """
    w = str(work)
    hao = f"{w}/hao-patcher"
    arm = f"{w}/Linux-Subsystem-for-macOS-ARM-Support"
    from . import upstream
    try:
        pins = upstream.load_pins()
    except (OSError, ValueError):
        pins = {}
    hao_pin = pins.get("hao-patcher", {}).get("commit", "")
    runtime_pin = pins.get("hao-runtime", {}).get("commit", "")
    kit = opts.kit or f"{w}/work/kit"
    container = opts.container or "<container>"
    esp = opts.esp_device or "<esp>"
    return [
        Stage("preflight", "前提チェック", marker="",
              commands=[[sys.executable, "-m", "ggpatcher", "preflight",
                         "--config-mode", opts.config_mode]
                        + (["--esp-device", opts.esp_device]
                           if opts.esp_device else [])]),
        Stage("fetch-inputs", "入力取得 (SHA256検証)",
              marker="inputs/.fetch-complete",
              commands=[
                  ["git", "clone", "--filter=blob:none",
                   UPSTREAMS["hao-patcher"], hao],
                  # Pinned checkouts: never build against moving HEAD.
                  ["git", "-C", hao, "checkout", "--detach", hao_pin],
                  ["git", "clone", "--filter=blob:none",
                   UPSTREAMS["hao-runtime"], f"{w}/hao-runtime"],
                  ["git", "-C", f"{w}/hao-runtime", "checkout",
                   "--detach", runtime_pin],
                  ["git", "clone", "--filter=blob:none",
                   UPSTREAMS["Linux-Subsystem-for-macOS-ARM-Support"],
                   arm],
                  [sys.executable, f"{arm}/scripts/fetch-inputs.py",
                   "--dest", f"{w}/inputs"],
              ]),
        Stage("made-on-mac", "made-on-mac生成 (donor/kernel等)",
              marker="work/mom3/make-on-mac.log",
              commands=[[sys.executable, f"{hao}/release/make-on-mac",
                         "--work", f"{w}/work/mom3",
                         "--inputs", f"{w}/inputs",
                         "--store", f"{w}/store"]]),
        Stage("payload", "payload生成 (hao-embed)",
              marker="work/hao-payload/build.json",
              commands=[["/bin/zsh", f"{w}/work/payload.sh"]]),
        Stage("kc-link", "Boot KCリンク", privileged=True,
              marker="store/artifacts/boot-kc/BootKernelExtensions.kc",
              commands=[["/bin/bash", f"{w}/sudo-kc.sh"]]),
        Stage("stage-kit", "kit staging",
              # Sidecar declarations beside the kit; kit.json itself is
              # immutable after staging (kit-files.jsonl verification).
              marker="work/kit.ggpatcher.json",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "stage-kit",
                         "--work", w, "--kit", kit]]),
        Stage("esp-backup", "ESPバックアップ",
              marker="backup/esp-backup.tar",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "esp-backup",
                         "--work", w, "--esp-device", esp]]),
        Stage("build-assemble", "hao-assembleをpinからビルド",
              marker="hao-assemble.json",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "build-assemble",
                         "--work", w]]),
        Stage("assemble", "対象コンテナへ組立", privileged=True,
              marker="work/assemble-complete",
              commands=[[f"{w}/hao-assemble",
                         "-volgroup", f"{w}/work/volgroup",
                         "-container", container,
                         "-confirm-container", container,
                         "-esp", esp, kit, f"{w}/work/local"]]),
    ]


class State:
    def __init__(self, work: Path):
        self.path = work / STATE_NAME
        self.data: dict = {"stages": {}}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except ValueError:
                self.data = {"stages": {}}

    def get(self, name: str) -> dict:
        return self.data["stages"].get(name, {})

    def set(self, name: str, status: str, detail: str = "") -> None:
        self.data["stages"][name] = {
            "status": status, "detail": detail,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=1,
                                        ensure_ascii=False))


def stage_done(stage: Stage, work: Path, state: State) -> bool:
    if state.get(stage.name).get("status") != "done":
        return False
    if stage.marker and not (work / stage.marker).exists():
        return False  # artifact vanished; redo the stage
    return True


def emit(stage: str, status: str, detail: str = "") -> None:
    """Machine-readable progress line the GUI parses, plus human text."""
    print(f"STAGE {stage} {status} {detail}".rstrip(), flush=True)


def default_runner(cmd: list[str], as_user: str = "",
                   log_path: Path | None = None) -> int:
    if as_user:
        cmd = ["sudo", "-u", as_user, "-H"] + cmd
    print("   $ " + shlex.join(cmd), flush=True)
    if log_path is None:
        return subprocess.run(cmd).returncode
    # Tee to the stage log so a GUI run leaves the same record the
    # manual sudo-assemble.sh run did.
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as log:
        log.write("$ " + shlex.join(cmd) + "\n")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        assert proc.stdout is not None
        for line in proc.stdout:
            print(line, end="", flush=True)
            log.write(line)
        return proc.wait()


def identify_assemble_target(apfs_list: dict, running_container: str,
                             partition_name: str,
                             size_gib: int) -> tuple[str, str]:
    """Re-identify the target container by store/size/placeholder.

    Container numbers swap across reboots (observed on the IdeaPad:
    Tahoe and Golden Gate traded disk1/disk2), so the number the user
    confirmed earlier is not trusted at assembly time. The target is
    the one container that is not Tahoe's, holds only the placeholder
    volume, and is at least the planned size. Anything ambiguous or
    missing is a refusal, never a guess.
    """
    candidates = []
    for container in apfs_list.get("Containers", []) or []:
        ref = container.get("ContainerReference", "")
        if not ref or ref == running_container:
            continue
        volumes = container.get("Volumes", []) or []
        placeholder = [v for v in volumes
                       if v.get("Name") == partition_name
                       and not (v.get("Roles") or [])]
        if len(volumes) != 1 or len(placeholder) != 1:
            continue
        size = int(container.get("CapacityCeiling") or 0)
        if size and size < int(size_gib * GIB * 0.95):
            continue
        candidates.append((ref, container))
    if not candidates:
        return "", ("対象コンテナを再特定できません "
                    f"(placeholder {partition_name!r}、{size_gib}GiB以上、"
                    "起動中コンテナ以外)。組立を停止します。")
    if len(candidates) > 1:
        names = ", ".join(ref for ref, _ in candidates)
        return "", (f"対象コンテナ候補が複数あります ({names})。"
                    "推測しないため組立を停止します。")
    ref, container = candidates[0]
    free = container.get("CapacityFree")
    if free is not None and int(free) < MIN_ASSEMBLE_FREE_GIB * GIB:
        return "", (f"対象コンテナ {ref} の空きが"
                    f"{int(free) // GIB}GiBしかありません "
                    f"({MIN_ASSEMBLE_FREE_GIB}GiB以上必要)。"
                    "組立を停止します。")
    return ref, ""


def identify_resume_target(apfs_list: dict, running_container: str,
                           size_gib: int) -> tuple[str, str]:
    """Re-identify a half-assembled container after a failed run.

    The 2026-12-30 real run created System/Data/Preboot/Recovery/VM
    and then failed mounting the ESP; the fresh placeholder shape no
    longer exists, so re-identification must recognise the resume
    shape instead of refusing it. Exactly the five OS roles, not
    Tahoe's container, at least the planned size. hao-assemble
    verifies its build record against the container before writing,
    so an unrelated OS container is still refused there.
    """
    candidates = []
    for container in apfs_list.get("Containers", []) or []:
        ref = container.get("ContainerReference", "")
        if not ref or ref == running_container:
            continue
        volumes = container.get("Volumes", []) or []
        roles = [tuple(v.get("Roles", []) or []) for v in volumes]
        flat = [r for role in roles for r in role]
        if sorted(flat) != sorted(RESUME_ROLES) or \
                any(len(role) != 1 for role in roles):
            continue
        size = int(container.get("CapacityCeiling") or 0)
        if size and size < int(size_gib * GIB * 0.95):
            continue
        candidates.append(ref)
    if len(candidates) != 1:
        return "", ""
    return candidates[0], "resume"


def validate_esp_info(info: dict, esp_device: str) -> str:
    """The ESP argument must really be an EFI/FAT partition."""
    content = str(info.get("Content", ""))
    fs_type = str(info.get("FilesystemType", ""))
    volume = str(info.get("VolumeName", ""))
    if content == "EFI" or (fs_type == "msdos" and volume == "EFI"):
        return ""
    return (f"ESP {esp_device} がEFIパーティションに見えません "
            f"(Content={content!r}, FilesystemType={fs_type!r}, "
            f"VolumeName={volume!r})。組立を停止します。")


def _diskutil_plist(args: list[str]) -> dict:
    proc = subprocess.run(["diskutil"] + args, capture_output=True)
    if proc.returncode != 0:
        raise OSError(f"diskutil {' '.join(args)} failed "
                      f"(rc={proc.returncode})")
    return plistlib.loads(proc.stdout)


def assemble_preflight(opts: Options,
                       plist_reader=_diskutil_plist) -> tuple[str, str]:
    """Re-check the assembly target immediately before writing.

    Equivalent to the manual sudo-assemble.sh guards: re-identify by
    store/size, refuse Tahoe's own container, verify the ESP, and
    check free space. Returns (container, "") or ("", refusal).
    """
    try:
        apfs_list = plist_reader(["apfs", "list", "-plist"])
        root_info = plist_reader(["info", "-plist", "/"])
        esp_info = plist_reader(["info", "-plist", opts.esp_device])
    except (OSError, ValueError) as exc:
        return "", f"diskutilで対象を確認できません ({exc})。組立を停止します。"
    running = (root_info.get("APFSContainerReference")
               or root_info.get("ContainerReference") or "")
    if not running:
        return "", ("起動中コンテナを特定できません。"
                    "Tahoeを誤って対象にしないため組立を停止します。")
    container, error = identify_assemble_target(
        apfs_list, running, opts.partition_name, opts.size_gib)
    resume = False
    if error:
        # No fresh placeholder: maybe a failed run left a
        # half-assembled container to resume (hao-assemble verifies
        # its build record before writing either way).
        container, kind = identify_resume_target(
            apfs_list, running, opts.size_gib)
        if not container:
            return "", error
        resume = kind == "resume"
        print(f"組立途中のコンテナ {container} を再開対象として"
              "再特定しました。", flush=True)
    if container == running:
        return "", "対象が起動中Tahoeコンテナです。即停止します。"
    target = validate_container(apfs_list, container, running,
                                placeholder_names=(opts.partition_name,),
                                resume=resume)
    if not target.ok:
        return "", "; ".join(target.refusals)
    esp_error = validate_esp_info(esp_info, opts.esp_device)
    if esp_error:
        return "", esp_error
    # ESP must live on the same whole disk as the target store.
    esp_disk = opts.esp_device.rsplit("s", 1)[0]
    if target.whole_disk and esp_disk != target.whole_disk:
        return "", (f"ESP {opts.esp_device} と対象store {target.store} "
                    "が別ディスクです。組立を停止します。")
    return container, ""


def run_pipeline(opts: Options, work: Path, execute: bool,
                 confirm_container: str = "",
                 runner=default_runner,
                 is_root: bool | None = None,
                 original_user: str = "",
                 assemble_checker=assemble_preflight) -> int:
    """Run (or dry-run) the pipeline. Returns a process exit code."""
    if is_root is None:
        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    stages = stage_plan(opts, work)
    state = State(work)

    if not execute:
        for stage in stages:
            done = stage_done(stage, work, state)
            emit(stage.name, "done" if done else "pending",
                 stage.title + (" [管理者権限]" if stage.privileged
                                else ""))
            for cmd in stage.commands:
                print("   $ " + shlex.join(cmd))
        print("Dry run. Nothing was written. 管理者パスワードは"
              "実行開始時に1回だけ求められます。")
        return 0

    # Safety gates before any stage writes anything.
    problems = opts.validate()
    if problems:
        for problem in problems:
            print(f"REFUSED: {problem}", file=sys.stderr)
        return 2
    if not opts.container:
        print("REFUSED: 対象コンテナの明示指定が必須です"
              " (推測しません)。", file=sys.stderr)
        return 2
    if confirm_container != opts.container:
        print(f"REFUSED: --confirm-container must repeat the target "
              f"({opts.container}).", file=sys.stderr)
        return 2

    pending_privileged = [s for s in stages if s.privileged
                          and not stage_done(s, work, state)]
    if pending_privileged and not is_root:
        print("REFUSED: 特権段階 ("
              + ", ".join(s.name for s in pending_privileged)
              + ") が残っています。--elevate で開始時に1回だけ"
                "管理者認可してください。", file=sys.stderr)
        return 3

    for stage in stages:
        if stage_done(stage, work, state):
            emit(stage.name, "skipped", stage.title)
            continue
        # Kit gates are re-checked immediately before assembly.
        if stage.name == "assemble":
            gate = assemble_gate(opts, work)
            if gate:
                emit(stage.name, "failed", gate)
                state.set(stage.name, "failed", gate)
                return 3
            # Re-identify the target by store/size/placeholder right
            # before writing; container numbers swap across reboots.
            container, error = assemble_checker(opts)
            if error:
                emit(stage.name, "failed", error)
                state.set(stage.name, "failed", error)
                return 3
            if container != opts.container:
                print(f"対象コンテナを再特定しました: "
                      f"{opts.container} -> {container} "
                      "(store/サイズ/placeholderで一致)", flush=True)
                opts.container = container
                stage = Stage(
                    stage.name, stage.title, privileged=True,
                    marker=stage.marker,
                    commands=[[f"{work}/hao-assemble",
                               "-volgroup", f"{work}/work/volgroup",
                               "-container", container,
                               "-confirm-container", container,
                               "-esp", opts.esp_device,
                               opts.kit or f"{work}/work/kit",
                               f"{work}/work/local"]])
        emit(stage.name, "running", stage.title)
        state.set(stage.name, "running")
        rc = 0
        for cmd in stage.commands:
            # Inside the once-elevated run, ordinary stages drop back
            # to the original user; only privileged stages stay root.
            as_user = original_user if (is_root
                                        and not stage.privileged) else ""
            if stage.name == "assemble" and \
                    "log_path" in inspect.signature(runner).parameters:
                rc = runner(cmd, as_user=as_user,
                            log_path=work / "logs" / "assemble.log")
            else:
                rc = runner(cmd, as_user=as_user)
            if rc != 0:
                break
        if rc != 0:
            detail = f"{stage.title} が失敗しました (rc={rc})。" \
                     "原因を直して再実行するとこの段階から再開します。"
            emit(stage.name, "failed", detail)
            state.set(stage.name, "failed", detail)
            return rc if rc > 0 else 1
        state.set(stage.name, "done")
        emit(stage.name, "done", stage.title)
        if stage.name == "assemble":
            marker = work / stage.marker
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(f"{opts.container}\n")
            print(f"OK: Golden Gate assembled into {opts.container}",
                  flush=True)
            print("再起動して、OpenCoreピッカーで「Golden Gate」を"
                  "選択してください。Tahoeはそのまま残っています。",
                  flush=True)
    emit("pipeline", "done", "全工程完了。再起動してOpenCoreで"
                              "Golden Gateを選択してください。")
    return 0


def assemble_gate(opts: Options, work: Path) -> str:
    """Fail-closed checks immediately before the privileged assembly."""
    from . import upstream
    from .cli import kit_supports_partition_target
    kit = Path(opts.kit) if opts.kit else work / "work" / "kit"
    if not kit_supports_partition_target(kit):
        return ("kitが capabilities.partition_target を宣言して"
                "いません。全体消去型の組立ではTahoeが消えるため"
                "停止します。")
    problems = upstream.kit_manifest_problems(kit)
    pins = upstream.load_pins()
    problems += upstream.kit_commit_problems(kit, pins)
    problems += upstream.assemble_binary_problems(work, pins)
    if problems:
        return "; ".join(problems)
    if not (work / "backup" / "esp-backup.tar").exists():
        return "ESPバックアップが無いため組立へ進みません。"
    return ""


def elevation_command(argv: list[str], original_user: str) -> list[str]:
    """One-shot macOS admin authorization for the whole pipeline.

    The system dialog asks for the admin password once, at the start.
    The password is entered into macOS's own dialog; this process
    never sees or stores it.
    """
    inner = "GG_ORIGINAL_USER=" + shlex.quote(original_user) + " " \
        + shlex.join(argv)
    script = ("do shell script " + json.dumps(inner)
              + " with administrator privileges")
    return ["osascript", "-e", script]


def maybe_elevate(opts: Options, work: Path,
                  argv: list[str]) -> int | None:
    """Re-exec elevated once if privileged stages are pending.

    Returns an exit code if elevation handled the run, else None to
    continue in-process (already root, or nothing privileged left).
    """
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return None
    state = State(work)
    pending = [s for s in stage_plan(opts, work) if s.privileged
               and not stage_done(s, work, state)]
    if not pending:
        return None
    user = os.environ.get("USER", "")
    print("管理者パスワードを1回だけ求めます "
          "(特権段階: " + ", ".join(s.name for s in pending) + ")。",
          flush=True)
    return subprocess.run(elevation_command(argv, user)).returncode
