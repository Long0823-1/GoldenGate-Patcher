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
  gg-config      Golden Gate OpenCore from Tahoe's configuration
                 (separate mode; ESP space ensured automatically:
                 cleanup, then priority trimming; picker narrowed
                 to Golden Gate, first boot verbose) [privileged]
  refind         install the rEFInd boot entry (separate mode;
                 fetched from official SourceForge, SHA256-verified;
                 Tahoe's EFI/OC renamed to EFI/OC-Tahoe and EFI/OC
                 becomes the rEFInd shim the firmware entry starts,
                 original BOOTx64.efi kept as BOOTx64-OpenCore.efi)
                 [privileged]
  build-assemble build hao-assemble from the pinned hao-patcher clone
                 and record its provenance (commit + sha256); a stale
                 binary left in the work dir is never used
  assemble       hao-assemble into the target container [privileged]
  picker         picker narrowing + volume naming after assembly
                 (separate mode; .contentVisibility in both
                 systems' Preboot/Recovery so each picker shows
                 only its own system, Data volume renamed to
                 "Golden Gate - Data") [privileged]
  assistant-app  bundle GoldenGatePatcher.app into the Golden Gate
                 Data volume's /Applications so patch work can be
                 done from inside Golden Gate [privileged]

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
the ESP is backed up before assembly, and EFI/OC-GoldenGate must
already exist on the ESP as its own real directory (with
config.plist), distinct from Tahoe's EFI/OC-Tahoe (EFI/OC before
the shim layout) and from the EFI/OC shim -- assembly posts write
only there, never Tahoe's OpenCore (hao-patcher 31b86234 guard,
mirrored here so the refusal happens before the privileged stage).
"""
from __future__ import annotations

import inspect
import json
import os
import plistlib
import pwd
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .container import RESUME_ROLES, validate_container
from .options import Options
from .paths import STATE_NAME, Layout
from .plan import GIB
from .privilege import (drop_privilege_prefix, elevation_command,
                        sudo_env_for)
from .privilege import is_root as _is_root
from .privilege import original_user as _original_user

# Assembly writes a full System/Data pair; refuse a target whose free
# space could not hold it even if the container ceiling looks right.
MIN_ASSEMBLE_FREE_GIB = 40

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
    # Completion no longer holds after the GG container is
    # recreated; recreate's reset list and marker cleanup are
    # derived from this registry flag, never hand-listed again.
    reset_on_recreate: bool = False


def _clone_or_fetch(url: str, dest: str) -> list:
    """Idempotent clone: reuse an existing checkout (reinstall
    on a machine that already built the kit) and fetch instead
    of failing on the non-empty destination (2026-12-30)."""
    script = (
        f'if [ -d {dest}/.git ]; then '
        f'git -C {dest} fetch --filter=blob:none origin; '
        f'else git clone --filter=blob:none {url} {dest}; fi')
    return ["/bin/sh", "-c", script]


def resolve_kit_path(opts: Options, work: Path) -> Path:
    """Delegates to Layout.resolve_kit (paths.py is the one place
    kit location is decided)."""
    return Layout(work).resolve_kit(opts.kit)


def assemble_command(opts: Options, work: Path,
                     container: str) -> list[str]:
    """The one hao-assemble invocation (stage plan and the
    re-identified-container rebuild share it)."""
    layout = Layout(work)
    return [str(layout.hao_assemble),
            "-volgroup", str(layout.volgroup()),
            "-container", container,
            "-confirm-container", container,
            "-esp", opts.esp_device or "<esp>",
            str(layout.resolve_kit(opts.kit)),
            str(layout.assemble_local)]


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
    kit = str(resolve_kit_path(opts, work))
    # Real layout (verified manual run): volgroup under
    # store/artifacts/volgroup-*/volgroup, local work folder
    # work/assemble-local. The earlier work/volgroup + work/local
    # guesses never existed on the machine (2026-12-30 reinstall).
    volgroup = str(Layout(work).volgroup())
    container = opts.container or "<container>"
    esp = opts.esp_device or "<esp>"
    return [
        Stage("preflight", "前提チェック", marker="",
              commands=[[sys.executable, "-m", "ggpatcher", "preflight",
                         "--config-mode", opts.config_mode]
                        + (["--esp-device", opts.esp_device]
                           if opts.esp_device else [])]),
        Stage("fetch-inputs", "入力取得 (SHA256検証)",
              marker="inputs",
              commands=[
                  _clone_or_fetch(UPSTREAMS["hao-patcher"], hao),
                  # Pinned checkouts: never build against moving HEAD.
                  ["git", "-C", hao, "checkout", "--detach", hao_pin],
                  _clone_or_fetch(UPSTREAMS["hao-runtime"],
                                  f"{w}/hao-runtime"),
                  ["git", "-C", f"{w}/hao-runtime", "checkout",
                   "--detach", runtime_pin],
                  _clone_or_fetch(
                      UPSTREAMS[
                          "Linux-Subsystem-for-macOS-ARM-Support"],
                      arm),
                  [sys.executable, f"{arm}/scripts/fetch-inputs.py",
                   "--dest", f"{w}/inputs"],
              ]),
        # Kit generation from scratch (kitbuild.py): the verified
        # manual procedure as stages. No hand-written scripts in
        # the work folder; a fresh purge deletes store/work and
        # these stages rebuild everything (2026-12-31: the old
        # made-on-mac/payload.sh/sudo-kc.sh commands never matched
        # the real tools and fresh rebuilds died here).
        Stage("place-inputs", "入力配置 (行パスへ)",
              marker="work/place-inputs.done",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "kitbuild", "place-inputs",
                         "--work", w]]),
        Stage("prereq-ours", "前提生成 (ripatch/oclp/python-site)",
              marker="work/prereq-ours.done",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "kitbuild", "prereq-ours",
                         "--work", w]]),
        Stage("made-on-mac", "made-on-mac生成 (donor/kernel等)",
              marker="work/made-on-mac.done",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "kitbuild", "made-on-mac",
                         "--work", w]]),
        Stage("payload", "payload生成 (hao-runtime)",
              marker="work/payload.done",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "kitbuild", "payload",
                         "--work", w]]),
        Stage("ours", "ours生成 (shim/fl/volgroup/codeid等)",
              marker="work/ours.done",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "kitbuild", "ours",
                         "--work", w]]),
        Stage("kc-link", "Boot KCリンク", privileged=True,
              marker="work/kc-link.done",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "kitbuild", "kc-link",
                         "--work", w]]),
        Stage("kernel-repairs", "intel-commpage/kernel-repairs生成",
              marker="work/kernel-repairs.done",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "kitbuild", "kernel-repairs",
                         "--work", w]]),
        Stage("stage-kit", "kit staging",
              # Sidecar declarations beside the kit; kit.json itself is
              # immutable after staging (kit-files.jsonl verification).
              marker="work/kit-out.ggpatcher.json",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "stage-kit",
                         "--work", w, "--kit", kit]]),
        # Privileged: the backup dir may be root-owned from the
        # recreate pre-delete backup (2026-12-30 PermissionError
        # when dropped to the original user).
        Stage("esp-backup", "ESPバックアップ", privileged=True,
              marker="backup/esp-backup.tar",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "esp-backup",
                         "--work", w, "--esp-device", esp]]),
        # rEFInd is the separate-mode entry: OpenCore cannot
        # chainload OpenCore (Nested ReRun / Already started,
        # 2026-12-30), and the firmware entry points straight at
        # \EFI\OC\OpenCore.efi, so Tahoe's tree is renamed to
        # EFI/OC-Tahoe and EFI/OC becomes the rEFInd shim
        # (2026-12-30). Installed after the ESP backup and before
        # assembly; its default is Tahoe, so a later failure still
        # boots Tahoe. Merge mode has one OpenCore picker and skips
        # it (marker name differs so a mode switch re-runs it).
        # Golden Gate OpenCore first: Tahoe's configuration plus
        # only the GG diffs, ESP space ensured automatically
        # (cleanup, then priority trimming), picker narrowed to
        # Golden Gate, first boot verbose. An existing GG tree is
        # kept; only the standard settings are re-applied.
        Stage("gg-config", "GG側OpenCore生成 (Tahoe構成基礎)",
              privileged=True, reset_on_recreate=True,
              marker=("gg-config/gg-config.json"
                      if opts.config_mode == "separate"
                      else "gg-config/gg-config-skipped-merge.json"),
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "gg-config",
                         "--work", w, "--esp-device", esp,
                         "--config-mode", opts.config_mode,
                         "--gpu-family", opts.gpu_family,
                         "--verbose-boot" if opts.verbose_boot
                         else "--no-verbose-boot"]]),
        Stage("refind", "rEFInd入口配置 (SHA256検証)", privileged=True,
              marker=("refind/refind-installed.json"
                      if opts.config_mode == "separate"
                      else "refind/refind-skipped-merge.json"),
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "refind",
                         "--work", w, "--esp-device", esp,
                         "--config-mode", opts.config_mode]]),
        # No marker: provenance must be re-proved every run; a
        # stale binary beside a marker must never skip the build
        # (measured 2026-12-30: efea43d3 binary, pin 3c6199fe).
        Stage("build-assemble", "hao-assembleをpinからビルド",
              marker="",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "build-assemble",
                         "--work", w]]),
        Stage("assemble", "対象コンテナへ組立", privileged=True,
              reset_on_recreate=True,
              marker="work/assemble-complete",
              commands=[assemble_command(opts, work, container)]),
        # After assembly, before first Golden Gate boot: hide each
        # system from the other OpenCore's picker
        # (.contentVisibility, spacebar included), re-apply the
        # config standard hao posts may have overwritten, and
        # standardise the Golden Gate Data volume name.
        Stage("picker", "ピッカー絞り込み・ボリューム名",
              privileged=True,
              reset_on_recreate=True,
              marker=("picker/picker-applied.json"
                      if opts.config_mode == "separate"
                      else "picker/picker-skipped-merge.json"),
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "picker",
                         "--work", w, "--esp-device", esp,
                         "--config-mode", opts.config_mode,
                         "--partition-name", opts.partition_name,
                         "--verbose-boot" if opts.verbose_boot
                         else "--no-verbose-boot"]]),
        # First-boot profile (2026-12-30 全修正): Tahoe identity/
        # quirks/boot-args base, Tahoe-donor GPU driver by CPU/GPU
        # generation (acceleration only when complete, else
        # -igfxvesa software GUI), amfi_force_policy out,
        # network+BT on, OCLP off unless Tahoe has it, services
        # enabled, printf flood silenced, GG Data side fixed.
        Stage("boot-profile", "起動プロファイル",
              privileged=True,
              reset_on_recreate=True,
              marker="boot-profile/boot-profile.json",
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "boot-profile",
                         "--work", w, "--esp-device", esp,
                         "--partition-name",
                         opts.partition_name]]),
        Stage("assistant-app", "アシスタントApp同梱 (/Applications)",
              privileged=True, reset_on_recreate=True,
              marker=("assistant-app/assistant.json"
                      if opts.bundle_assistant_app
                      else "assistant-app/assistant-skipped-off.json"),
              commands=[[sys.executable, "-m", "ggpatcher",
                         "pipeline", "assistant-app",
                         "--work", w,
                         "--partition-name", opts.partition_name,
                         "--assistant-app", opts.assistant_app]
                        + ([] if opts.bundle_assistant_app
                           else ["--no-bundle"])]),
    ]


def reset_stages(opts: Options, work: Path) -> list[Stage]:
    """Stages recreate must re-run, from the registry."""
    return [s for s in stage_plan(opts, work)
            if s.reset_on_recreate]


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


def _volgroup_path(work: Path) -> str:
    return str(Layout(work).volgroup())


def stage_done(stage: Stage, work: Path, state: State) -> bool:
    status = state.get(stage.name).get("status")
    if not stage.marker:
        return False  # preflight/build-assemble re-prove each run
    if status == "done":
        if stage.marker and not (work / stage.marker).exists():
            return False  # artifact vanished; redo the stage
        return True
    # Artifact proof: a kit built before this state file existed
    # (manual/GUI runs) must not be rebuilt on reinstall
    # (2026-12-30). Explicit pending/failed/running from a
    # recreate reset always re-runs.
    if status in ("pending", "failed", "running"):
        return False
    return bool(stage.marker
                and (work / stage.marker).exists())


def emit(stage: str, status: str, detail: str = "") -> None:
    """Machine-readable progress line the GUI parses, plus human text."""
    print(f"STAGE {stage} {status} {detail}".rstrip(), flush=True)




def default_runner(cmd: list[str], as_user: str = "",
                   log_path: Path | None = None,
                   env: dict[str, str] | None = None) -> int:
    if as_user:
        # sudo strips the environment: carry PYTHONPATH (the
        # GUI-bundled core location) explicitly or the dropped
        # stage cannot import ggpatcher (measured 2026-12-30
        # recreate preflight failure).
        cmd = drop_privilege_prefix(as_user) + cmd
    print("   $ " + shlex.join(cmd), flush=True)
    run_env = {**os.environ, **env} if env else None
    if log_path is None:
        return subprocess.run(cmd, env=run_env).returncode
    # Tee to the stage log so a GUI run leaves the same record the
    # manual sudo-assemble.sh run did.
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a") as log:
        log.write("$ " + shlex.join(cmd) + "\n")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                env=run_env)
        assert proc.stdout is not None
        for line in proc.stdout:
            print(line, end="", flush=True)
            log.write(line)
        return proc.wait()


def _size_ok(ceiling: int, size_gib: int) -> bool:
    """Planned size vs container ceiling, GB/GiB tolerant.

    The IdeaPad container is 86.0GB (decimal, as diskutil displays
    it) = 80.1GiB; a size_gib of 86 must not exclude it. Accept a
    ceiling that reaches 95% of the planned size in either unit.
    """
    if not ceiling:
        return True
    return ceiling >= int(size_gib * 1000 ** 3 * 0.95)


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
        if not _size_ok(size, size_gib):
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
    Tahoe's container, at least the planned size. Shape alone is
    not enough: assemble_preflight additionally requires the failed
    run's build.json record to match this container (group UUID /
    recorded volume indexes), so an unrelated OS container is
    refused here, and hao-assemble verifies its record again before
    writing. Multiple candidates are an explicit refusal.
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
        if not _size_ok(size, size_gib):
            continue
        candidates.append(ref)
    if not candidates:
        return "", ""
    if len(candidates) > 1:
        names = ", ".join(candidates)
        return "", (f"組立途中の形をしたコンテナ候補が複数あります "
                    f"({names})。曖昧なため推測せず組立を停止します。")
    return candidates[0], "resume"


RESUME_LAYERS = ["layout", "golden-system", "group-volumes",
                 "golden-finalize", "boot-and-esp", "hardware",
                 "recipes", "cache-build", "cache-install",
                 "snapshot", "posts", "efi-bundle"]
_ROLE_KEYS = {"System": "system", "Data": "data",
              "Preboot": "preboot", "Recovery": "recovery",
              "VM": "vm"}


def _partition_index(device: str) -> str:
    """disk5s2 -> s2 (disk numbers swap across reboots, indexes do not)."""
    import re
    m = re.search(r"(s[0-9]+)$", str(device or "").removeprefix("/dev/"))
    return m.group(1) if m else ""


def _record_matches(record: dict, volumes: list[dict],
                    esp_device: str) -> list[str]:
    """Why this build.json is not the failed run that made VOLUMES."""
    problems = []
    if record.get("status") != "failed":
        problems.append(
            f"status={record.get('status')!r} (failedではない)")
    config = record.get("configuration") or {}
    if not config.get("container"):
        problems.append("configuration.container が無い "
                        "(コンテナ対象の記録ではない)")
    esp_index = _partition_index(config.get("esp_partition", ""))
    if esp_index and esp_index != _partition_index(esp_device):
        problems.append(
            f"ESP partition index {esp_index} が指定 "
            f"{_partition_index(esp_device)} と違う")
    target = record.get("target") or {}
    if target.get("kind") not in (None, "container"):
        problems.append(f"target.kind={target.get('kind')!r}")
    done = {row.get("name") for row in record.get("steps") or []
            if isinstance(row, dict) and row.get("complete")}
    # group-volumes itself may be the failed layer (ESP mount); any
    # later failure (recipes etc.) has it complete. Earlier than
    # that, the five volumes cannot be this run's.
    if not {"layout", "golden-system"} <= done:
        problems.append(
            "layout/golden-system が完了していない記録 "
            f"(完了: {sorted(n for n in done if n in RESUME_LAYERS)})")
    by_role = {}
    for volume in volumes:
        roles = volume.get("Roles") or []
        if len(roles) == 1 and roles[0] in _ROLE_KEYS:
            by_role[_ROLE_KEYS[roles[0]]] = volume
    recorded = record.get("volumes") or {}
    strong = False
    group = str(record.get("group_uuid") or "")
    data = by_role.get("data") or {}
    data_uuid = str(data.get("APFSVolumeUUID")
                    or data.get("VolumeUUID") or "")
    if group and data_uuid:
        if group.lower() == data_uuid.lower():
            strong = True
        else:
            problems.append(
                "group_uuid が対象DataボリュームのUUIDと一致しない")
    if recorded:
        mismatched = []
        for key, volume in by_role.items():
            was = _partition_index(recorded.get(key, ""))
            now = _partition_index(volume.get("DeviceIdentifier", ""))
            if not was or was != now:
                mismatched.append(key)
        esp_was = _partition_index(recorded.get("esp", ""))
        if esp_was and esp_was != _partition_index(esp_device):
            mismatched.append("esp")
        if mismatched:
            problems.append(
                "記録されたボリューム位置が一致しない: "
                + ", ".join(mismatched))
        elif by_role:
            strong = True
    if not strong and not problems:
        problems.append(
            "group_uuid も記録ボリュームも照合できない")
    return problems


def resume_record_problems(work: Path, apfs_list: dict,
                           container_ref: str,
                           esp_device: str) -> list[str]:
    """The half-assembled container must be our failed run's.

    Reads the assembly build.json (work/work/assemble-local/work/build.json,
    plus work.previous-* folders hao moved aside on a restart) and
    requires one record to match the candidate container. No match
    means an unrelated OS container: refused, never adopted.
    """
    container = next(
        (c for c in apfs_list.get("Containers", []) or []
         if c.get("ContainerReference") == container_ref), None)
    if container is None:
        return [f"コンテナ {container_ref} が一覧にありません。"]
    volumes = container.get("Volumes", []) or []
    local = work / "work" / "assemble-local"
    candidates = [local / "work" / "build.json"]
    if local.is_dir():
        candidates += sorted(
            local.glob("work.previous-*/build.json"))
    reasons = []
    for path in candidates:
        try:
            record = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        problems = _record_matches(record, volumes, esp_device)
        if not problems:
            return []
        reasons.append(f"{path}: " + "; ".join(problems))
    if not reasons:
        return ["組立記録 build.json が "
                f"{local / 'work' / 'build.json'} にありません。"
                "5ボリュームのコンテナが前回失敗した組立のものか"
                "照合できないため、無関係なOS入りコンテナとして"
                "拒否し組立を停止します。"]
    return ["組立記録 build.json が対象コンテナと照合できません "
            "(無関係なOS入りコンテナの可能性): "
            + " / ".join(reasons) + "。組立を停止します。"]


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


def assemble_preflight(opts: Options, work: Path | None = None,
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
        # half-assembled container (group-volumes done, recipes or
        # later failed). Accept that shape only when the failed
        # run's build.json record matches this container; an
        # unrelated OS container, an ambiguous set of candidates,
        # or Tahoe's own container is refused.
        container, kind = identify_resume_target(
            apfs_list, running, opts.size_gib)
        if not container:
            # kind carries an explicit refusal when candidates are
            # ambiguous; otherwise report the fresh-target error.
            return "", kind or error
        if work is None:
            return "", ("組立途中のコンテナ "
                        f"{container} の build.json 記録を照合する"
                        "作業フォルダが不明なため、無関係なOS入り"
                        "コンテナと区別できず組立を停止します。")
        problems = resume_record_problems(
            work, apfs_list, container, opts.esp_device)
        if problems:
            return "", "; ".join(problems)
        resume = kind == "resume"
        print(f"組立途中のコンテナ {container} を再開対象として"
              "再特定しました (build.json記録と照合済み)。",
              flush=True)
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
                 assemble_checker=assemble_preflight,
                 gate_checker=None) -> int:
    """Run (or dry-run) the pipeline. Returns a process exit code."""
    root = _is_root() if is_root is None else is_root
    user = original_user or _original_user()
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
    if pending_privileged and not root:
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
            gate = (gate_checker or assemble_gate)(opts, work)
            if gate:
                emit(stage.name, "failed", gate)
                state.set(stage.name, "failed", gate)
                return 3
            # Re-identify the target by store/size/placeholder right
            # before writing; container numbers swap across reboots.
            if len(inspect.signature(
                    assemble_checker).parameters) >= 2:
                container, error = assemble_checker(opts, work)
            else:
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
                    commands=[assemble_command(
                        opts, work, container)])
        emit(stage.name, "running", stage.title)
        state.set(stage.name, "running")
        rc = 0
        for cmd in stage.commands:
            # Inside the once-elevated run, ordinary stages drop back
            # to the original user; only privileged stages stay root.
            as_user = user if (root
                               and not stage.privileged) else ""
            # Privileged stages run as root over user-owned trees;
            # name the authorizing user the way sudo would, or
            # hao-assemble's ownership check refuses the kit.
            env = sudo_env_for(user) \
                if root and stage.privileged else {}
            kwargs: dict = {"as_user": as_user}
            params = inspect.signature(runner).parameters
            if env and "env" in params:
                kwargs["env"] = env
            if stage.name == "assemble" and "log_path" in params:
                kwargs["log_path"] = work / "logs" / "assemble.log"
            rc = runner(cmd, **kwargs)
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
            if opts.config_mode == "separate":
                print("再起動して、rEFIndメニューで「Golden Gate」を"
                      "選択してください (既定は「macOS Tahoe」、"
                      "5秒で自動起動)。各ピッカーには対応OSだけが"
                      "表示されます。初回はverbose (-v) で起動します"
                      "(起動確認後にGUIで外せます)。"
                      "Tahoeはそのまま残っています。",
                      flush=True)
            else:
                print("再起動して、OpenCoreピッカーで「Golden Gate」を"
                      "選択してください。Tahoeはそのまま残っています。",
                      flush=True)
    emit("pipeline", "done",
         "全工程完了。再起動して"
         + ("rEFIndメニュー" if opts.config_mode == "separate"
            else "OpenCoreピッカー")
         + "でGolden Gateを選択してください。")
    return 0


# Finder browsing a staged kit drops .DS_Store files into it; the
# kit then fails hao-assemble's kit-files.jsonl check with
# "contents differ from the list made when the kit was staged"
# (real machine 2026-12-30 22:33, only .DS_Store files were new).
# Junk names are removed before assembly; any other difference
# still fails closed in hao-assemble.
KIT_JUNK_NAMES = {".DS_Store", ".localized"}


def clean_kit_junk(kit: Path) -> list[str]:
    removed = []
    if not kit.is_dir():
        return removed
    for path in sorted(kit.rglob("*")):
        if path.is_file() and (path.name in KIT_JUNK_NAMES
                               or path.name.startswith("._")):
            path.unlink()
            removed.append(str(path.relative_to(kit)))
    return removed


# Fresh rebuild (user decision 2026-12-30: delete everything and
# build from scratch). Kit and work artifacts go; Tahoe, the ESP,
# the toolchain, ESP backups and builder scripts stay, so the
# pipeline can fetch/build everything again automatically.
# State/markers first: if deletion is interrupted, no stage may
# look "done" against artifacts that are already gone.
FRESH_PURGE_NAMES = (
    "pipeline-state.json", "recreate-options.json",
    "assistant-app", "boot-profile", "gg-config", "picker",
    "refind", "inputs", "store", "work", "hao-patcher",
    "hao-runtime", "Linux-Subsystem-for-macOS-ARM-Support",
    "logs", "downloads", "wifi-alt-cache", "gpu-donor",
    "testrun", "gui-verify", "hao-assemble", "hao-assemble.json",
)
FRESH_PURGE_GLOBS = ("staging-*", "*.test", "hao-assemble.bak-*",
                     "hao-assemble.json.bak-*")


def fresh_purge_plan(work: Path) -> list[Path]:
    work = Layout.of(work).root
    targets = [work / name for name in FRESH_PURGE_NAMES]
    for pattern in FRESH_PURGE_GLOBS:
        targets += sorted(work.glob(pattern))
    seen, plan = set(), []
    for target in targets:
        if target not in seen and (target.exists()
                                   or target.is_symlink()):
            seen.add(target)
            plan.append(target)
    return plan


def _delete_tree(path: Path, attempts: int = 4) -> None:
    """rmtree that survives entries reappearing mid-delete.

    Finder/Spotlight can drop .DS_Store back into a folder being
    deleted; a single rmtree then dies with ENOTEMPTY on the top
    directory (real machine 2026-12-30: ~/gg-build/work). Rescan
    and retry; whatever still remains is named in the error."""
    for attempt in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt == attempts - 1:
                left = sorted(str(p.relative_to(path))
                              for p in path.rglob("*"))[:20] \
                    if path.is_dir() else []
                raise OSError(
                    f"{path} を削除できません。残存: "
                    + (", ".join(left) if left else "(不明)"))
            time.sleep(0.2)


def fresh_purge(work: Path) -> list[Path]:
    """Delete kit/work artifacts under the work root only.

    Refuses anything that is not recognisably our work folder.
    Tahoe volumes are never in scope.

    Rename-then-delete: every target is first renamed aside
    (atomic, same filesystem) so a failure mid-delete cannot
    leave a half-purged tree that later stages mistake for a
    valid kit/state; the renamed trees are then deleted."""
    layout = Layout.of(work)
    root = layout.root
    home = Path.home().resolve()
    if root in (Path("/"), home) or len(root.parts) < 3:
        raise ValueError(f"refusing to purge {root}")
    known = layout.state.exists() or \
        (layout.kit / "kit.json").exists() or \
        "gg-build" in root.name or "goldengate" in root.name.lower()
    if not root.is_dir() or not known:
        raise ValueError(
            f"{root} is not a recognised GoldenGate work folder; "
            "nothing deleted")
    stamp = time.strftime("%Y%m%d%H%M%S")
    moved: list[tuple[Path, Path]] = []
    for target in fresh_purge_plan(root):
        aside = target.with_name(
            f"{target.name}.purge-{stamp}")
        n = 1
        while aside.exists() or aside.is_symlink():
            n += 1
            aside = target.with_name(
                f"{target.name}.purge-{stamp}-{n}")
        target.rename(aside)
        moved.append((target, aside))
    removed = []
    for target, aside in moved:
        if aside.is_dir() and not aside.is_symlink():
            _delete_tree(aside)
        else:
            aside.unlink(missing_ok=True)
        removed.append(target)
    return removed


def assemble_gate(opts: Options, work: Path, esp_borrower=None) -> str:
    """Fail-closed checks immediately before the privileged assembly."""
    from . import esp as esp_mod
    from . import upstream
    kit = resolve_kit_path(opts, work)
    junk = clean_kit_junk(kit)
    if junk:
        print(f"kit内の不要ファイル{len(junk)}件を削除しました "
              f"({junk[0]} 等)。再記録は不要です。", flush=True)
    if not upstream.kit_supports_partition_target(kit):
        return ("kitが capabilities.partition_target を宣言して"
                f"いません (確認したkit: {kit}、宣言ファイル: "
                f"{kit / 'kit.json'} / "
                f"{upstream.declarations_path(kit)})。"
                "全体消去型の組立ではTahoeが消えるため"
                "停止します。")
    problems = upstream.kit_manifest_problems(kit)
    pins = upstream.load_pins()
    problems += upstream.kit_commit_problems(kit, pins)
    problems += upstream.kit_carrier_problems(kit, pins)
    problems += upstream.assemble_binary_problems(work, pins)
    if problems:
        return "; ".join(problems)
    if not (work / "backup" / "esp-backup.tar").exists():
        return "ESPバックアップが無いため組立へ進みません。"
    # The write target must be Golden Gate's own OpenCore, never
    # Tahoe's: EFI/OC-GoldenGate must already exist as a real
    # directory with config.plist, distinct from Tahoe's
    # EFI/OC-Tahoe (EFI/OC pre-shim) and the EFI/OC shim. Checked
    # read-only through a borrowed ESP mount (an already-mounted
    # ESP is left mounted); hao-assemble guards the same again
    # before writing (hao-patcher 31b86234). This applies whatever
    # config_mode says: container assembly posts write only
    # OC-GoldenGate, so merge mode alone is not enough to assemble.
    if not opts.esp_device:
        return ("ESPデバイスが未指定のためEFI/OC-GoldenGateを"
                "確認できません。組立を停止します。")
    borrow = esp_borrower or esp_mod.borrow_esp_mount
    with borrow(opts.esp_device) as mount:
        if not mount:
            return (f"ESP {opts.esp_device} をマウントできず"
                    "EFI/OC-GoldenGateを確認できません。"
                    "組立を停止します。")
        problems = esp_mod.golden_gate_oc_problems(Path(mount) / "EFI")
    if problems:
        return "; ".join(problems)
    return ""




def maybe_elevate(opts: Options, work: Path,
                  argv: list[str]) -> int | None:
    """Re-exec elevated once if privileged stages are pending.

    Returns an exit code if elevation handled the run, else None to
    continue in-process (already root, or nothing privileged left).
    """
    if _is_root():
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
