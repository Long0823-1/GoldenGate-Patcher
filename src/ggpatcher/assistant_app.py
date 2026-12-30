"""Bundle the assistant app into Golden Gate at first assembly.

Standard behaviour (user, 2026-12-30): GoldenGatePatcher.app is
copied into the Golden Gate Data volume's /Applications during the
first install, so after booting Golden Gate the user can open it
from Launchpad / Finder > Applications and immediately do patch
work from inside Golden Gate -- picker/verbose adjustment, ESP
space ensuring, GG OpenCore regeneration (Tahoe configuration
reuse is already part of standard generation; no separate
import-apply step) --
without going back to Tahoe.

The source is the running app itself when the GUI drives the core
(the core is bundled in Contents/Resources), an explicit
--assistant-app path, or a repo dist/ build. When no app can be
found the stage records a skip instead of failing an otherwise
complete assembly. An existing copy of the same version is left
alone; a different version is replaced atomically-ish (copy to a
temporary name, then swap). Quarantine is cleared on the copy: it
is our own app, placed by the installer, ad-hoc signed.
"""
from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

APP_NAME = "GoldenGatePatcher.app"


def _app_version(app: Path) -> str:
    try:
        info = plistlib.loads(
            (app / "Contents" / "Info.plist").read_bytes())
    except Exception:
        return ""
    return str(info.get("CFBundleShortVersionString")
               or info.get("CFBundleVersion") or "")


def is_assistant_app(path: Path) -> bool:
    path = Path(path)
    return path.is_dir() and not path.is_symlink() \
        and (path / "Contents" / "Info.plist").is_file() \
        and (path / "Contents" / "MacOS"
             / "GoldenGatePatcher").is_file()


def find_assistant_app(explicit: str = "",
                       package_file: str | Path | None = None,
                       cwd: str | Path | None = None) -> Path | None:
    """Locate GoldenGatePatcher.app to bundle, or None.

    Order: explicit path, the .app this core is bundled in
    (Contents/Resources/ggpatcher), then dist/ builds near the
    package or the working directory.
    """
    candidates = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    pkg = Path(package_file or __file__).resolve()
    for parent in pkg.parents:
        if parent.name == APP_NAME:
            candidates.append(parent)
            break
    candidates += [pkg.parents[2] / "dist" / APP_NAME,
                   pkg.parents[1] / "dist" / APP_NAME]
    if cwd:
        candidates.append(Path(cwd) / "dist" / APP_NAME)
    candidates.append(Path.cwd() / "dist" / APP_NAME)
    for candidate in candidates:
        if is_assistant_app(candidate):
            return candidate
    return None


@dataclass
class AssistantAppReport:
    source: str = ""
    destination: str = ""
    version: str = ""
    installed: bool = False
    already_current: bool = False
    skipped_reason: str = ""
    notes: list[str] = field(default_factory=list)

    def render(self) -> str:
        if self.skipped_reason:
            return f"アシスタントApp同梱: スキップ ({self.skipped_reason})"
        if self.already_current:
            return (f"アシスタントApp: {self.destination} は"
                    f"同版 ({self.version}) のためそのまま")
        return (f"アシスタントAppを配置: {self.destination} "
                f"(版 {self.version or '不明'})。Golden Gate起動後、"
                "Launchpad / Finderの「アプリケーション」から "
                "GoldenGatePatcher を開いてパッチ作業ができます")


def install_assistant_app(data_volume_dir: Path,
                          source: Path | None,
                          owner: str = "") -> AssistantAppReport:
    """Copy the app into <Data volume>/Applications/.

    data_volume_dir is the mounted Golden Gate Data volume root
    (its Applications folder is /Applications when Golden Gate is
    booted). Refuses a destination that is not a plain directory
    tree we may replace; the source app is never modified.
    """
    report = AssistantAppReport()
    if source is None or not is_assistant_app(Path(source)):
        report.skipped_reason = (
            "GoldenGatePatcher.appが見つかりません "
            "(GUIから実行するか --assistant-app で指定してください)")
        return report
    source = Path(source)
    report.source = str(source)
    report.version = _app_version(source)
    data_volume_dir = Path(data_volume_dir)
    if data_volume_dir.is_symlink() or not data_volume_dir.is_dir():
        raise ValueError(
            f"Dataボリューム {data_volume_dir} が実ディレクトリでは"
            "ありません。アシスタントAppを配置しません。")
    apps_dir = data_volume_dir / "Applications"
    if apps_dir.exists() and (apps_dir.is_symlink()
                              or not apps_dir.is_dir()):
        raise ValueError(
            f"{apps_dir} が実ディレクトリではありません。"
            "アシスタントAppを配置しません。")
    apps_dir.mkdir(parents=True, exist_ok=True)
    destination = apps_dir / APP_NAME
    report.destination = str(destination)
    if destination.exists() and not destination.is_symlink() \
            and _app_version(destination) == report.version \
            and report.version:
        report.already_current = True
        return report
    if destination.is_symlink() or (destination.exists()
                                    and not destination.is_dir()):
        raise ValueError(
            f"{destination} が想定外の形のため上書きしません。")
    staging = apps_dir / (APP_NAME + ".installing")
    if staging.exists():
        shutil.rmtree(staging)
    shutil.copytree(source, staging, symlinks=True)
    # Clear quarantine on our own copy so it opens without the
    # downloaded-app detour; best effort (xattr may be absent).
    try:
        subprocess.run(["xattr", "-dr", "com.apple.quarantine",
                        str(staging)], capture_output=True)
    except OSError:
        pass
    if destination.exists():
        shutil.rmtree(destination)
    staging.rename(destination)
    if owner:
        # Installed as root during the pipeline; hand it to the
        # user so it can be updated/removed from Golden Gate.
        try:
            import pwd
            uid = pwd.getpwnam(owner).pw_uid
            gid = pwd.getpwnam(owner).pw_gid
            for root, dirs, files in os.walk(destination):
                os.chown(root, uid, gid)
                for name in dirs + files:
                    path = os.path.join(root, name)
                    if not os.path.islink(path):
                        os.chown(path, uid, gid)
        except (KeyError, OSError) as exc:
            report.notes.append(f"所有者変更に失敗 ({exc})")
    report.installed = True
    return report
