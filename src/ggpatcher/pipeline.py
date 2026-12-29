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

import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .options import Options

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
                  ["git", "clone", "--filter=blob:none",
                   UPSTREAMS["hao-runtime"], f"{w}/hao-runtime"],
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
              marker="work/kit/kit.json",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "stage-kit",
                         "--work", w, "--kit", kit]]),
        Stage("esp-backup", "ESPバックアップ",
              marker="backup/esp-backup.tar",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "esp-backup",
                         "--work", w, "--esp-device", esp]]),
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


def default_runner(cmd: list[str], as_user: str = "") -> int:
    if as_user:
        cmd = ["sudo", "-u", as_user, "-H"] + cmd
    print("   $ " + shlex.join(cmd), flush=True)
    return subprocess.run(cmd).returncode


def run_pipeline(opts: Options, work: Path, execute: bool,
                 confirm_container: str = "",
                 runner=default_runner,
                 is_root: bool | None = None,
                 original_user: str = "") -> int:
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
        emit(stage.name, "running", stage.title)
        state.set(stage.name, "running")
        rc = 0
        for cmd in stage.commands:
            # Inside the once-elevated run, ordinary stages drop back
            # to the original user; only privileged stages stay root.
            as_user = original_user if (is_root
                                        and not stage.privileged) else ""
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
    problems = upstream.kit_commit_problems(kit, upstream.load_pins())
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
