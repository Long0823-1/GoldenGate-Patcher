"""Preflight checks on the Tahoe machine. Read-only.

Prerequisite (user requirement): Tahoe is already installed. The patcher
never installs Tahoe and never erases it; it verifies the running system
is Tahoe on Intel, that the security relaxations the hao method needs are
in place, and reports the GPU so a pack can be selected.
"""
from __future__ import annotations

import platform
import plistlib
import re
import subprocess
from dataclasses import dataclass, field


@dataclass
class Report:
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    def add(self, name: str, ok: bool, detail: str) -> None:
        self.checks.append((name, ok, detail))

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.checks)

    def render(self) -> str:
        lines = [
            f"{'OK ' if ok else 'NG '} {name}: {detail}"
            for name, ok, detail in self.checks
        ]
        lines.append("READY" if self.ok else "NOT READY")
        return "\n".join(lines)


def parse_sw_vers(text: str) -> tuple[int, int, int] | None:
    m = re.search(r"ProductVersion:\s*(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)


def is_tahoe(version: tuple[int, int, int] | None) -> bool:
    return bool(version) and version[0] == 26


def parse_csrutil(text: str) -> bool:
    """True when SIP filesystem protection is off (hao assembly needs it)."""
    return "Filesystem Protections: disabled" in text or \
        "System Integrity Protection status: disabled" in text


def parse_boot_args(text: str) -> dict[str, str]:
    args: dict[str, str] = {}
    for token in text.split():
        if "=" in token:
            k, v = token.split("=", 1)
            args[k] = v
        elif token:
            args[token] = ""
    return args


def _run(*cmd: str) -> str:
    try:
        return subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT)
    except (OSError, subprocess.CalledProcessError) as e:
        return getattr(e, "output", "") or ""


def parse_diskutil_info(data: bytes) -> dict:
    try:
        return plistlib.loads(data)
    except Exception:
        return {}


def esp_free_bytes(info: dict) -> int | None:
    for key in ("FreeSpace", "VolumeFreeSpace", "APFSVolumeFreeSpace"):
        if isinstance(info.get(key), int):
            return info[key]
    return None


def run_preflight(esp_device: str = "",
                  config_mode: str = "separate") -> Report:
    r = Report()
    machine = platform.machine()
    r.add("arch", machine == "x86_64", f"{machine} (Intel x86_64 required)")

    version = parse_sw_vers(_run("sw_vers"))
    r.add("tahoe", is_tahoe(version),
          f"macOS {'.'.join(map(str, version)) if version else 'unknown'}"
          " (Tahoe 26.x must already be installed)")

    r.add("sip", parse_csrutil(_run("csrutil", "status")),
          "SIP filesystem protection must be disabled for assembly")

    boot_args = parse_boot_args(_run("nvram", "boot-args"))
    current = " ".join(k if not v else f"{k}={v}"
                       for k, v in boot_args.items() if k != "boot-args")
    r.add("amfi", boot_args.get("amfi_get_out_of_my_way") == "1",
          "boot-args must contain amfi_get_out_of_my_way=1"
          + (f" (current: {current})" if current else " (none set)"))

    if esp_device:
        from pathlib import Path

        from . import esp as esp_mod
        try:
            raw = subprocess.check_output(
                ["diskutil", "info", "-plist", esp_device],
                stderr=subprocess.STDOUT)
        except (OSError, subprocess.CalledProcessError):
            raw = b""
        info = parse_diskutil_info(raw)
        free = esp_free_bytes(info)
        # Borrow an existing mount; if unmounted, mount it ourselves
        # just for the assessment and unmount it ourselves after.
        with esp_mod.borrow_esp_mount(esp_device) as mount:
            efi_dir = Path(mount) / "EFI" if mount else None
            try:
                tahoe_config = bool(
                    efi_dir and (esp_mod.tahoe_oc_dir(efi_dir)
                                 / "config.plist").is_file())
            except ValueError:
                tahoe_config = False   # ambiguous layout: not assessed
            assessed = bool(free is not None and tahoe_config)
            if assessed:
                assessment = esp_mod.assess_esp(efi_dir, free)
                ok = config_mode == "merge" or assessment.separate_fits
                detail = assessment.render()
                if not ok:
                    detail += (" -- separate mode does not fit this ESP; "
                               "use config_mode=merge or free ESP space")
                r.add("esp-space", ok, detail)
            elif free is not None:
                r.add("esp-space", True,
                      f"ESP {esp_device} free "
                      f"{free // (1024 * 1024)}MiB "
                      "(could not mount to assess separate vs merge)")
            else:
                r.add("esp-space", False,
                      f"cannot read ESP {esp_device} free space via "
                      "diskutil info; check the device name")
    return r
