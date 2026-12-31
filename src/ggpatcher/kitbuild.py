"""Kit generation from scratch: the verified manual procedure
(2026-12-29/30, IdeaPad) as pipeline stages, so a fresh rebuild
needs no hand-written scripts in the work folder.

Layout: <work>/hao-patcher (pinned clone, store -> ../store),
<work>/hao-runtime, <work>/inputs (fetch-inputs downloads),
<work>/store (input-row artifacts), <work>/work (build scratch,
kit-out). Every generated row is re-pinned in the clone's input
row file (data line "- PATH" + lock.py seal), because locally
built bytes differ from the upstream pins; recipe digests are
recomputed before kit staging for the same reason.

Stages (pipeline names):
  place-inputs   store symlink, third_party, downloads placed at
                 their row paths, ipsw_tool + PyPI wheels fetched
                 (SHA256 from the row files)
  prereq-ours    ripatch / oclp-source / python-site + re-pin
  made-on-mac    RELEASE.json (generic-26B131, 12 rows) +
                 release/make-on-mac --only ... --work mom3 in
                 two phases; the IPSW (25 GB) is reclaimed
                 after the userspace/kernel rows check and the
                 installer (17 GB) after the donor rows check,
                 because keeping both downloads plus the
                 extracted images exhausts a 156 GB Tahoe
                 container mid-donor (ripatch ENOSPC,
                 2026-12-31). Later stages read neither row;
                 a rerun skips rows that already check.
  payload        hao-runtime payload from the userspace images
                 (hao-image-payload) + hao_runtime re-pin
  ours           shims/fl/volgroup/hao-app/codeid/efi-record
                 + re-pin
  kc-link        Boot KC link (privileged: kmutil needs a
                 root-owned kext tree) + darwin27_boot_kc re-pin
  kernel-repairs intel-commpage / kernel-repairs / binding
                 + re-pin
  stage-kit      Go plan/kit.Make via a generated helper in the
                 clone + sidecar declarations

Nothing here touches Tahoe or the ESP.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ASSEMBLY = "generic-26B131"
LOCK_FOLDERS = ("release/inputs/golden/26B131",
                "release/inputs/25G342",
                "release/inputs/common")
MADE_ON_MAC_ROWS = [
    "golden_gate_userspace", "darwin27_kernel", "qemu_reference_efi",
    "tahoe_kmutil", "tahoe_os_cache_x86_64h", "tahoe_basesystem",
    "tahoe_native_donors", "tahoe_extensions_donors",
    "tahoe_driverkit_donors", "tahoe_boot_donors",
    "tahoe_recovery_donors", "tahoe_kc_builder",
]
# inputs/ file -> row name (fetch-inputs downloads)
PLACED_INPUTS = {
    "UniversalMac_27.2.1_26B131_Restore.ipsw": "ipsw_27_0",
    "InstallAssistant-25G342.pkg": "installer",
    "Kernel_Debug_Kit_26.7.3_build_25G342.dmg": "kdk",
    "OpenCore-1.0.5-RELEASE.zip": "opencore_release",
    "VirtualSMC-1.3.8-RELEASE.zip": "virtualsmc_release",
    "HfsPlus.efi": "ocbinarydata_hfsplus",
    "cpython-3.12.14+20260924-x86_64-apple-darwin-install_only.tar.gz":
        "python_x86_64",
}
IPSW_TOOL_URL = ("https://github.com/blacktop/ipsw/releases/download/"
                 "v3.1.737/ipsw_3.1.737_macOS_universal.tar.gz")


class KitBuildError(RuntimeError):
    pass


def python314(work: Path) -> str:
    """hao scripts require Python 3.14; prefer the work toolchain."""
    cand = work / "toolchain" / "python" / "bin" / "python3.14"
    if cand.is_file() and os.access(cand, os.X_OK):
        return str(cand)
    found = shutil.which("python3.14")
    if found:
        return found
    if sys.version_info >= (3, 14):
        return sys.executable
    raise KitBuildError(
        "Python 3.14 がありません (toolchain/python か PATH)。"
        "haoの生成スクリプトは3.14必須です。")


def go_binary(work: Path) -> str:
    """Go binary, work toolchain first.

    The GUI's osascript elevation strips PATH down to the
    system default, so a bare ``go`` is not found there even
    when the toolchain copy exists (ours stage, hao-app
    build, 2026-12-31: ``env: go: No such file or
    directory``). Never rely on PATH alone; the pinned
    toolchain copy also keeps GUI and CLI builds identical.
    """
    for cand in (work / "toolchain" / "go" / "bin" / "go",
                 Path("/opt/homebrew/bin/go"),
                 Path("/usr/local/go/bin/go")):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    found = shutil.which("go")
    if found:
        return found
    raise KitBuildError(
        "Go toolchain がありません "
        f"({work}/toolchain/go/bin/go、/opt/homebrew/bin/go、"
        "/usr/local/go/bin/go、PATH)。")


def run(cmd, cwd=None, env=None) -> None:
    print("   $ " + " ".join(str(c) for c in cmd), flush=True)
    proc = subprocess.run([str(c) for c in cmd], cwd=cwd, env=env)
    if proc.returncode != 0:
        raise KitBuildError(
            f"コマンド失敗 rc={proc.returncode}: {cmd[0]} ...")


class KitBuild:
    def __init__(self, work: Path):
        self.work = Path(work)
        self.hao = self.work / "hao-patcher"
        self.runtime = self.work / "hao-runtime"
        self.store = self.work / "store"
        self.build = self.work / "work"
        self.inputs = self.work / "inputs"
        self.py = python314(self.work)

    # -- input rows ------------------------------------------------
    def row_file(self, row: str) -> Path:
        for folder in LOCK_FOLDERS:
            cand = self.hao / folder / row
            if cand.is_file():
                return cand
        raise KitBuildError(f"入力行 {row} がcloneにありません。")

    def row_path(self, row: str) -> Path:
        """Row's artifact path (clone-relative store/...), absolute."""
        for line in self.row_file(row).read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                rel = line.split(None, 1)[1].strip()
                return self.hao / rel
        raise KitBuildError(f"入力行 {row} にパスがありません。")

    def row_sha(self, row: str) -> str:
        for line in self.row_file(row).read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line.split(None, 1)[0].strip()
        return ""

    def lock_check_detail(self, row: str) -> tuple[bool, str]:
        folder = self.row_file(row).parent
        proc = subprocess.run(
            [self.py, "-I", "release/lock.py", "path",
             str(folder.relative_to(self.hao)), row],
            cwd=self.hao, capture_output=True, text=True)
        detail = (proc.stderr or proc.stdout).strip()
        return proc.returncode == 0, detail

    def lock_check(self, row: str) -> bool:
        return self.lock_check_detail(row)[0]

    def repin(self, row: str, new_path: Path) -> None:
        """Point ROW at NEW_PATH (under store/) and seal its sha."""
        rel = Path(new_path).resolve().relative_to(
            self.hao.resolve()) \
            if str(new_path).startswith(str(self.hao)) else None
        if rel is None:
            # store symlink: hao/store -> ../store
            rel = Path("store") / Path(new_path).resolve() \
                .relative_to(self.store.resolve())
        path = self.row_file(row)
        lines = path.read_text().splitlines()
        out, done = [], False
        for line in lines:
            if not done and line.strip() \
                    and not line.strip().startswith("#"):
                out.append(f"- {rel}")
                done = True
            else:
                out.append(line)
        if not done:
            raise KitBuildError(f"入力行 {row} を書き換えられません。")
        path.write_text("\n".join(out) + "\n")
        folder = path.parent.relative_to(self.hao)
        run([self.py, "-I", "release/lock.py", "seal",
             str(folder), row], cwd=self.hao)
        ok, detail = self.lock_check_detail(row)
        if not ok:
            raise KitBuildError(
                f"re-pin後に行 {row} が検証を通りません: {detail}")
        print(f"re-pin: {row} -> {rel}", flush=True)

    def artifact_dir(self, name: str) -> Path:
        stamp = time.strftime("%Y%m%d")
        dest = self.store / "artifacts" / f"{name}-local-{stamp}"
        n = 1
        while dest.exists():
            n += 1
            dest = self.store / "artifacts" / \
                f"{name}-local-{stamp}-{n}"
        dest.mkdir(parents=True)
        return dest

    # -- stages ----------------------------------------------------
    def place_inputs(self) -> None:
        self.store.mkdir(parents=True, exist_ok=True)
        self.build.mkdir(parents=True, exist_ok=True)
        link = self.hao / "store"
        if link.is_symlink():
            if link.resolve() != self.store.resolve():
                raise KitBuildError(
                    f"{link} が {self.store} 以外を指しています。")
        elif link.exists():
            raise KitBuildError(
                f"{link} が実在します (symlinkではありません)。")
        else:
            link.symlink_to("../store")
        run([self.py, "-I", "third_party/fetch",
             "OpenCore-Legacy-Patcher", "xnu", "Lilu",
             "MacKernelSDK"], cwd=self.hao)
        for filename, row in PLACED_INPUTS.items():
            src = self.inputs / filename
            dest = self.row_path(row)
            if dest.is_file() and self.lock_check(row):
                # Already placed (a rerun after reclaim below):
                # the download original is not needed again.
                src.unlink(missing_ok=True)
                continue
            if not src.is_file():
                raise KitBuildError(
                    f"入力 {src} がありません (fetch-inputs未完)。")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                dest.unlink()
            try:
                run(["cp", "-c", str(src), str(dest)])
            except KitBuildError:
                shutil.copyfile(src, dest)
            if not self.lock_check(row):
                raise KitBuildError(f"配置後に行 {row} が検証を通りません。")
            # The row copy is verified; drop the download
            # original so a copy-fallback duplicate does not
            # hold tens of GB through the whole build. An APFS
            # clone shares blocks, so this never invalidates
            # the placed copy.
            src.unlink(missing_ok=True)
        self._fetch_row("ipsw_tool", IPSW_TOOL_URL)
        for row_file in sorted(
                (self.hao / "release/inputs/common")
                .glob("python_site_*")):
            text = row_file.read_text()
            m = re.search(r"https://\S+\.whl", text)
            if m:
                self._fetch_row(row_file.name, m.group(0))

    def _fetch_row(self, row: str, url: str) -> None:
        dest = self.row_path(row)
        if dest.is_file() and self.lock_check(row):
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        print(f"取得: {row} <- {url}", flush=True)
        with urllib.request.urlopen(url) as resp, \
                open(tmp, "wb") as out:
            shutil.copyfileobj(resp, out, 1 << 20)
        sha = hashlib.sha256(tmp.read_bytes()).hexdigest()
        if sha != self.row_sha(row):
            tmp.unlink(missing_ok=True)
            raise KitBuildError(
                f"{row} のSHA256がpinと違います ({sha[:12]}…)。"
                "pinは書き換えません。")
        tmp.replace(dest)
        if not self.lock_check(row):
            raise KitBuildError(f"取得後に行 {row} が検証を通りません。")

    def _build_targets(self, targets, out_name, extra=()):
        out = self.build / out_name
        if out.exists():
            shutil.rmtree(out)
        # Re-running a stage the same day regenerates identical
        # artifact folders; the build driver refuses existing
        # ones, so clear today's first (they are rebuilt below).
        stamp = time.strftime("%Y%m%d")
        for target in targets:
            for old in self.store.glob(
                    f"artifacts/{target}-{stamp}-*"):
                shutil.rmtree(old)
        run([self.py, "-I", "release/build/build", *targets,
             "--out", str(out), "--artifact",
             str(self.store / "artifacts"), *extra],
            cwd=self.hao, env=self.toolchain_env())
        return out

    def _repin_built(self, row: str, artifact_glob: str,
                     inner: str = "") -> Path:
        found = sorted(self.store.glob(
            f"artifacts/{artifact_glob}"),
            key=lambda p: p.stat().st_mtime)
        if not found:
            raise KitBuildError(
                f"{row} の生成物 ({artifact_glob}) がありません。")
        dest = found[-1] / inner if inner else found[-1]
        self.repin(row, dest)
        return dest

    def prereq_ours(self) -> None:
        self._build_targets(["ripatch", "oclp-source"],
                            "build-prereq")
        self._repin_built("ripatch", "ripatch-*", "ripatch")
        self._repin_built("oclp_source", "oclp-source-*",
                          "oclp-source.tar")
        site_root = self.artifact_dir("python-site")
        site_root.rmdir()  # python-site make creates OUT itself
        run([self.py, "-I", "release/python-site", "make",
             str(site_root)], cwd=self.hao)
        self.repin("python_site", site_root / "site")

    # Rows made from the IPSW, then rows made from the Tahoe
    # installer. Splitting lets each download be reclaimed as
    # soon as its rows check (see module docstring).
    MADE_ON_MAC_PHASES = (
        (["golden_gate_userspace", "darwin27_kernel",
          "qemu_reference_efi"], "ipsw_27_0"),
        (["tahoe_kmutil", "tahoe_os_cache_x86_64h",
          "tahoe_basesystem", "tahoe_native_donors",
          "tahoe_extensions_donors", "tahoe_driverkit_donors",
          "tahoe_boot_donors", "tahoe_recovery_donors",
          "tahoe_kc_builder"], "installer"),
    )
    # Donor phase peak: the minimal tree plus one reconstructed
    # cryptex image at a time. Refuse clearly below this instead
    # of dying inside ripatch with its stderr suppressed.
    DONOR_MIN_FREE = 8 << 30

    def _free_bytes(self) -> int:
        return shutil.disk_usage(self.work).free

    def _reclaim_download(self, row: str) -> None:
        """Delete a download row's file and its inputs/ original.

        Only called after the rows made from it check; no later
        stage reads it, and a rerun skips checked rows, so the
        download is never needed again within this build. A
        fresh rebuild re-downloads it.
        """
        targets = []
        try:
            targets.append(self.row_path(row))
        except KitBuildError:
            pass
        targets += [self.inputs / name
                    for name, r in PLACED_INPUTS.items() if r == row]
        for target in targets:
            if target.is_file():
                target.unlink()
                print(f"容量回収: {target} を削除", flush=True)
        print(f"空き容量: {self._free_bytes() / (1 << 30):.1f} GiB",
              flush=True)

    def made_on_mac(self) -> None:
        release = {"assembly": ASSEMBLY,
                   "made_on_mac": [{"row": r}
                                   for r in MADE_ON_MAC_ROWS],
                   "assets": []}
        release_path = self.build / "RELEASE.json"
        release_path.parent.mkdir(parents=True, exist_ok=True)
        release_path.write_text(json.dumps(release, indent=1) + "\n")
        for rows, download in self.MADE_ON_MAC_PHASES:
            if download == "installer" and \
                    self._free_bytes() < self.DONOR_MIN_FREE:
                raise KitBuildError(
                    f"空き容量が {self._free_bytes() / (1 << 30):.1f} "
                    "GiBしかありません。donor生成には最低 "
                    f"{self.DONOR_MIN_FREE / (1 << 30):.0f} GiB必要です。"
                    "Tahoe側で容量を空けてから再実行してください"
                    "(完了済みの段階は再開時に省略されます)。")
            run([self.py, "-I", "release/make-on-mac",
                 str(release_path), "--work",
                 str(self.build / "mom3"),
                 *[arg for row in rows for arg in ("--only", row)]],
                cwd=self.hao)
            self._reclaim_download(download)

    def _mount(self, dmg: Path, name: str) -> Path:
        point = self.build / f"mnt-{name}"
        point.mkdir(parents=True, exist_ok=True)
        run(["hdiutil", "attach", "-readonly", "-nobrowse",
             "-owners", "off", "-mountpoint", str(point), str(dmg)])
        return point

    def _unmount(self, point: Path) -> None:
        subprocess.run(["hdiutil", "detach", str(point)],
                       capture_output=True)

    def patch_runtime_sdk_compat(self) -> None:
        """hao-runtime targets Golden Gate, but it is compiled on
        Tahoe: declarations absent from the Tahoe SDK headers
        break the payload compile (2026-12-31): O_CLOFORK
        (0x08000000, kernel fcntl flag) in spawn_pref.c and
        _dyld_get_dlopen_image_header in runtime.c. Add the
        fallback declarations to the pinned clone; idempotent,
        and a missing anchor stops instead of guessing."""
        patches = (
            ("spawn_pref.c", "#include <fcntl.h>\n", "O_CLOFORK",
             "#ifndef O_CLOFORK\n"
             "#define O_CLOFORK 0x08000000\n"
             "#endif\n"),
            ("runtime.c", "#include <mach-o/dyld.h>\n",
             "_dyld_get_dlopen_image_header",
             "const struct mach_header *"
             "_dyld_get_dlopen_image_header(void *handle);\n"),
        )
        for name, anchor, symbol, insert in patches:
            src = self.runtime / "src" / name
            text = src.read_text()
            if insert in text:
                continue
            if anchor not in text or symbol not in text:
                raise KitBuildError(
                    f"{src} に {symbol} 互換定義を入れられません。")
            src.write_text(text.replace(anchor, anchor + insert, 1))
            print(f"patched hao-runtime {name}: {symbol} fallback",
                  flush=True)
        self._commit_runtime_compat(
            tuple(f"src/{name}" for name, *_ in patches))

    def _commit_runtime_compat(self, patched: tuple) -> None:
        """Commit the compat declarations in the runtime clone.

        hao-image-payload records clean=false for a dirty tree
        and the hao_runtime row check refuses it ("payload:
        built from a dirty tree", 2026-12-31), so uncommitted
        compat patches can never re-pin. A local commit on top
        of the pin keeps the tree clean and the payload
        manifest honest about what was built; the fixed
        identity/date make the commit hash reproducible across
        reruns. Any other dirty path stops instead of being
        swept into the commit."""
        if not (self.runtime / ".git").exists():
            return
        proc = subprocess.run(
            ["git", "-C", str(self.runtime), "status",
             "--porcelain"], capture_output=True, text=True)
        if proc.returncode != 0:
            raise KitBuildError(
                f"hao-runtimeの状態を確認できません: "
                f"{proc.stderr.strip()}")
        dirty = [line[3:] for line in proc.stdout.splitlines()
                 if line.strip()]
        if not dirty:
            return
        extra = [p for p in dirty if p not in patched]
        if extra:
            raise KitBuildError(
                "hao-runtimeに互換パッチ以外の変更があります: "
                + ", ".join(extra))
        env = dict(os.environ)
        env.update({
            "GIT_AUTHOR_NAME": "GoldenGate Patcher",
            "GIT_AUTHOR_EMAIL": "ggpatcher@localhost",
            "GIT_AUTHOR_DATE": "2026-12-31T00:00:00+09:00",
            "GIT_COMMITTER_NAME": "GoldenGate Patcher",
            "GIT_COMMITTER_EMAIL": "ggpatcher@localhost",
            "GIT_COMMITTER_DATE": "2026-12-31T00:00:00+09:00",
        })
        run(["git", "-C", str(self.runtime), "add", "--",
             *dirty])
        run(["git", "-C", str(self.runtime), "commit", "-q",
             "-m", "Tahoe SDK compat declarations "
             "(GoldenGate Patcher)"], env=env)
        print("committed hao-runtime Tahoe SDK compat "
              "declarations locally", flush=True)

    def toolchain_env(self, base: dict | None = None) -> dict:
        """Environment with the toolchain Go on PATH.

        hao's build driver shells out to a bare ``go``
        (``env GOTOOLCHAIN=... go -C ... build``), so passing
        an explicit binary is not enough: its directory must
        lead PATH for every build-driver invocation. Under
        the GUI's osascript elevation PATH has no toolchain
        entry and the ours stage died on hao-app
        (2026-12-31). GUI and CLI share this core path."""
        env = dict(os.environ if base is None else base)
        go_dir = str(Path(go_binary(self.work)).parent)
        parts = [p for p in env.get("PATH", "").split(os.pathsep)
                 if p and p != go_dir]
        env["PATH"] = os.pathsep.join([go_dir, *parts])
        return env

    def private_tmp_env(self) -> dict:
        """Environment with a private TMPDIR for hao-embed.

        hao-embed refuses a group/other-writable temp dir
        ("/private/tmp is writable by group or others (mode
        1777)", 2026-12-31). The GUI's osascript elevation
        drops the per-user TMPDIR (/var/folders/.../T), so
        the payload child fell back to /private/tmp. Give it
        a 0700 directory under the build scratch instead;
        GUI and CLI share this core path."""
        tmp = self.build / "tmp-private"
        if tmp.is_symlink():
            raise KitBuildError(
                f"{tmp} がシンボリックリンクのため使えません。")
        tmp.mkdir(parents=True, exist_ok=True)
        os.chmod(tmp, 0o700)
        env = dict(os.environ)
        env["TMPDIR"] = str(tmp)
        return env

    def payload(self) -> None:
        self.patch_runtime_sdk_compat()
        userspace = self.row_path("golden_gate_userspace")
        mounts = {}
        try:
            for name in ("system", "os", "app", "rosetta"):
                mounts[name] = self._mount(
                    userspace / f"{name if name != 'system' else 'filesystem'}.dmg",
                    name)
            out = self.build / "hao-payload"
            if out.exists():
                shutil.rmtree(out)
            run(["tools/hao-image-payload",
                 "--cryptex", f"OS={mounts['os']}",
                 "--cryptex", f"App={mounts['app']}",
                 "--x86-cache",
                 str(mounts["rosetta"] /
                     "System/Library/dyld"),
                 str(out), str(mounts["system"])],
                cwd=self.runtime, env=self.private_tmp_env())
        finally:
            for point in mounts.values():
                self._unmount(point)
        print("PAYLOAD-OK", flush=True)
        dest_root = self.artifact_dir("hao-runtime-26B131")
        dest = dest_root / "payload"
        run(["ditto", str(self.build / "hao-payload"), str(dest)])
        # manifest_sha256 in the # check line must name the new
        # payload; seal only rewrites the sha line.
        manifest = dest / "payload-manifest.json"
        msha = hashlib.sha256(manifest.read_bytes()).hexdigest()
        row_file = self.row_file("hao_runtime")
        text = re.sub(r"manifest_sha256=[0-9a-f]{64}",
                      f"manifest_sha256={msha}",
                      row_file.read_text())
        row_file.write_text(text)
        self.repin("hao_runtime", dest)

    def ours(self) -> None:
        self._build_targets(
            ["corespotlight", "display-state", "corewifi",
             "windowserver-filter", "fl", "volgroup", "hao-app"],
            "build-ours")
        self._repin_built("corespotlight_compat_shim",
                          "corespotlight-*",
                          "corespotlight_compat.dylib")
        self._repin_built("display_state_shim", "dss-shim-*",
                          "dss_shim.dylib")
        self._repin_built("corewifi_compat", "corewifi-*",
                          "corewifi_compat.dylib")
        self._repin_built("windowserver_filter_shim",
                          "windowserver-filter-*",
                          "windowserver_filter.dylib")
        self._repin_built("fl", "fl-*", "fl")
        self._repin_built("volgroup", "volgroup-*", "volgroup")
        self._repin_built("hao_app", "hao-app-*", "hao-app")
        run([self.py, "intel/shims/codeid/codeid",
             str(self.store / "artifacts"),
             "--hao-runtime", str(self.runtime)], cwd=self.hao)
        self._repin_built("codeid_carrier", "codeid-carrier-*")
        self._efi_record()

    def _efi_record(self) -> None:
        py_dir = self.build / "py-x86_64"
        if not (py_dir / "python" / "bin" / "python3.12").exists():
            py_dir.mkdir(parents=True, exist_ok=True)
            run(["tar", "-xzf", str(self.row_path("python_x86_64")),
                 "-C", str(py_dir)])
        dest_root = self.artifact_dir("efi-record-25G342")
        dest = dest_root / "efi-record.json"
        run([self.py, "-I", "release/efi-record", "make", str(dest),
             "--python",
             str(py_dir / "python" / "bin" / "python3.12"),
             "--site", str(self.row_path("python_site")),
             "--source", str(self.row_path("oclp_source")),
             "--opencore", str(self.row_path("opencore_release")),
             "--revision", "fd83bda09",
             "--reference", str(self.row_path("qemu_reference_efi")),
             "--hfsplus",
             str(self.row_path("ocbinarydata_hfsplus")),
             "--virtualsmc",
             str(self.row_path("virtualsmc_release"))],
            cwd=self.hao)
        self.repin("efi_record", dest)

    def kc_link(self) -> None:
        """Privileged: compose kc-sys/kc-tool, link Boot KC."""
        if os.geteuid() != 0:
            raise KitBuildError(
                "kc-linkは管理者権限が必要です (kmutilはroot所有の"
                "kextツリーでないとkernel-only KCになります)。")
        tool = self.build / "kc-tool"
        tool.mkdir(parents=True, exist_ok=True)
        kmutil_src = self.row_path("tahoe_kmutil")
        kmutil = tool / "kmutil"
        shutil.copyfile(kmutil_src, kmutil)
        data = bytearray(kmutil.read_bytes())
        old = b"/usr/lib/libKernelCollectionBuilder.dylib"
        new = b"@executable_path/kcbuilder.dylib"
        if old in data:
            data = data.replace(
                old, new + b"\x00" * (len(old) - len(new)))
            kmutil.write_bytes(bytes(data))
        kmutil.chmod(0o755)
        shutil.copyfile(self.row_path("tahoe_kc_builder"),
                        tool / "kcbuilder.dylib")
        for binary in (kmutil, tool / "kcbuilder.dylib"):
            run(["codesign", "-s", "-", "-f", str(binary)])
        sys_root = self.build / "kc-sys"
        if sys_root.exists():
            shutil.rmtree(sys_root)
        userspace = self.row_path("golden_gate_userspace")
        point = self._mount(userspace / "filesystem.dmg", "kc")
        try:
            run(["ditto", str(point), str(sys_root)])
        finally:
            self._unmount(point)
        donors = self.row_path("tahoe_extensions_donors")
        ext_src = donors / "payload" / "extensions"
        if not ext_src.is_dir():
            ext_src = donors
        run(["ditto", str(ext_src), str(sys_root)])
        kdk_point = self._mount(self.row_path("kdk"), "kdk")
        try:
            kdk_ext = next(kdk_point.glob(
                "*.kdk/System/Library/Extensions"), None)
            if kdk_ext is None:
                raise KitBuildError(
                    "KDK内にExtensionsが見つかりません。")
            run(["ditto", str(kdk_ext),
                 str(sys_root / "System/Library/Extensions")])
        finally:
            self._unmount(kdk_point)
        kernel = self.row_path("darwin27_kernel")
        kernel_src = kernel if kernel.is_file() else \
            next(kernel.rglob("kernel"), None)
        if kernel_src is None:
            raise KitBuildError("darwin27_kernelが見つかりません。")
        kernel_dest = sys_root / "System/Library/Kernels/kernel"
        kernel_dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(kernel_src, kernel_dest)
        (sys_root / ".darwin27-kc-build").mkdir(exist_ok=True)
        run(["chown", "-R", "0:0", str(sys_root)])
        run([str(kmutil), "create", "-n", "boot", "-a", "x86_64",
             "--allow-missing-kdk", "-R", str(sys_root),
             "-k", str(kernel_dest), "-V", "release",
             "-B", "/.darwin27-kc-build/BootKernelExtensions.kc"])
        linked = sys_root / ".darwin27-kc-build" / \
            "BootKernelExtensions.kc"
        if not linked.is_file() or linked.stat().st_size < 30_000_000:
            raise KitBuildError(
                "Boot KCがkernel-onlyの可能性があります "
                f"({linked} size="
                f"{linked.stat().st_size if linked.exists() else 0})。")
        dest_root = self.artifact_dir("boot-kc-26B131-bootstrap")
        dest = dest_root / "BootKernelExtensions.kc"
        shutil.copyfile(linked, dest)
        owner = os.environ.get("SUDO_USER") or ""
        if owner and owner != "root":
            run(["chown", "-R", owner, str(self.store),
                 str(self.build), str(self.hao / "release/inputs")])
        self.repin("darwin27_boot_kc", dest)

    def kernel_repairs(self) -> None:
        kdk_point = self._mount(self.row_path("kdk"), "kdk2")
        userspace = self.row_path("golden_gate_userspace")
        rosetta = self._mount(userspace / "rosetta.dmg", "rosetta2")
        try:
            kdk_root = next(kdk_point.glob("*.kdk"), None)
            if kdk_root is None:
                raise KitBuildError("KDKルートが見つかりません。")
            out = self._build_targets(
                ["intel-commpage"], "build-kernel",
                extra=("--with", f"kdk={kdk_root}",
                       "--with", "rosetta-cache="
                       + str(rosetta / "System/Library/dyld")))
            run([self.py, "-I", "release/build/build",
                 "kernel-repairs", "--out", str(out),
                 "--with", f"commpage={out / 'intel-commpage'}",
                 "--artifact", str(self.store / "artifacts")],
                cwd=self.hao, env=self.toolchain_env())
        finally:
            self._unmount(kdk_point)
            self._unmount(rosetta)
        commpage_root = self.artifact_dir("commpage-26B131")
        run(["ditto", str(out / "intel-commpage"),
             str(commpage_root)])
        self.repin("intel_commpage_abi",
                   commpage_root / "build" / "commpage_abi.hpp")
        repairs_root = self.artifact_dir("kernel-repairs-26B131")
        run(["ditto", str(out / "kernel-repairs"),
             str(repairs_root)])
        self.repin("kernel_repair_efi", repairs_root)
        run([self.py, "-I", "release/build/build",
             "kernel-repair-binding", "--out", str(out),
             "--artifact", str(self.store / "artifacts")],
            cwd=self.hao, env=self.toolchain_env())
        binding_root = self.artifact_dir("kernel-repair-binding")
        run(["ditto", str(out / "kernel-repair-binding" / "binding"),
             str(binding_root / "binding")])
        self.repin("kernel_repair_binding",
                   binding_root / "binding")

    def stage_kit(self, kit: Path) -> None:
        if (kit / "kit.json").exists():
            print(f"kit既存: {kit}", flush=True)
            return
        # Recipe digests include row sha+path: recompute after
        # re-pin instead of trusting docs/MANIFEST.md.
        patches = sorted(p.name for p in
                         (self.hao / "patches").iterdir()
                         if p.is_dir())
        proc = subprocess.run(
            [self.py, "-I", "release/patches.py", "digests",
             *patches], cwd=self.hao, capture_output=True,
            text=True)
        if proc.returncode != 0:
            raise KitBuildError(
                "recipe digest再計算に失敗しました: "
                + proc.stderr[-500:])
        digests = {}
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                digests[parts[0]] = parts[1]
        helper_dir = self.hao / "cmd" / "gg-stage-kit"
        helper_dir.mkdir(parents=True, exist_ok=True)
        (helper_dir / "main.go").write_text(STAGE_KIT_MAIN)
        digests_path = self.build / "digests.json"
        digests_path.write_text(json.dumps(digests))
        kit.parent.mkdir(parents=True, exist_ok=True)
        go = go_binary(self.work)
        run([go, "run", "./cmd/gg-stage-kit",
             "-top", str(self.hao), "-assembly", ASSEMBLY,
             "-out", str(kit), "-digests", str(digests_path)],
            cwd=self.hao, env=self.toolchain_env())
        if not (kit / "kit.json").is_file():
            raise KitBuildError(f"kit生成後も {kit}/kit.json がありません。")


STAGE_KIT_MAIN = '''package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"

	"github.com/lythka/hao/core/work"
	_ "github.com/lythka/hao/internal/register"
	"github.com/lythka/hao/plan/jobs"
	"github.com/lythka/hao/plan/kit"
	"github.com/lythka/hao/plan/place"
)

func main() {
	top := flag.String("top", "", "hao-patcher checkout")
	assembly := flag.String("assembly", "", "profile name")
	out := flag.String("out", "", "kit output folder")
	digestsPath := flag.String("digests", "", "recipe digests JSON")
	flag.Parse()
	rows, err := place.OpenTree(*top, *assembly)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	raw, err := os.ReadFile(*digestsPath)
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	digests := map[string]string{}
	if err := json.Unmarshal(raw, &digests); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	plan := work.Plan{
		Layers: []work.Layer{{ID: "kit"}},
		Steps:  []work.Step{{ID: jobs.StepKit, Layer: "kit"}},
	}
	task := jobs.Begin(context.Background(), plan,
		func(r *jobs.Run) error {
			return r.Step(jobs.StepKit,
				func(ctx context.Context, rep *work.Report) error {
					return kit.Make(ctx, rep, kit.Config{
						Top:      *top,
						Assembly: filepath.Join(*top, "profiles",
							*assembly+".json"),
						Rows:    rows,
						Digests: digests,
						Out:     *out,
					})
				})
		})
	for range task.Events() {
	}
	if err := task.Wait(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	fmt.Println("KIT-OK", *out)
}
'''


STEPS = ("place-inputs", "prereq-ours", "made-on-mac", "payload",
         "ours", "kc-link", "kernel-repairs")


def run_step(step: str, work: Path, kit: Path | None = None) -> int:
    kb = KitBuild(work)
    try:
        if step == "stage-kit":
            kb.stage_kit(kit or (work / "work" / "kit-out"))
        elif step in STEPS:
            getattr(kb, step.replace("-", "_"))()
        else:
            print(f"REFUSED: unknown kitbuild step {step}",
                  file=sys.stderr)
            return 2
    except KitBuildError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    print(f"kitbuild {step}: OK", flush=True)
    return 0
