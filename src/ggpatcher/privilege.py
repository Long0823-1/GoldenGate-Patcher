"""Privilege model, in one place.

Ask once at the start: the GUI/CLI re-executes itself once through
`osascript ... with administrator privileges`; macOS shows the
password dialog, this code never sees the password. osascript
elevation is not sudo -- it sets no SUDO_USER/SUDO_UID, which
hao-assemble's kit ownership check needs -- so the authorizing
user is carried explicitly (GG_ORIGINAL_USER + SUDO_USER/SUDO_UID)
through the one elevation entry point here. Inside the elevated
run, non-privileged stages drop back to that user.
"""
from __future__ import annotations

import json
import os
import pwd
import shlex


def is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def original_user() -> str:
    """User who authorized elevation, however we were launched."""
    return (os.environ.get("GG_ORIGINAL_USER", "")
            or os.environ.get("SUDO_USER", "")
            or os.environ.get("USER", ""))


def sudo_env_for(user: str) -> dict[str, str]:
    """SUDO_USER/SUDO_UID naming the authorizing user.

    Unknown users yield {} (fail-closed: hao-assemble then refuses
    user-owned kit paths instead of guessing)."""
    if not user:
        return {}
    try:
        uid = pwd.getpwnam(user).pw_uid
    except (KeyError, AttributeError):
        return {}
    return {"SUDO_USER": user, "SUDO_UID": str(uid)}


def elevation_command(argv: list[str], user: str) -> list[str]:
    """One-shot macOS admin authorization for a whole run."""
    pythonpath = os.environ.get("PYTHONPATH", "")
    sudo_env = "".join(
        f"{key}={shlex.quote(value)} "
        for key, value in sudo_env_for(user).items())
    inner = "GG_ORIGINAL_USER=" + shlex.quote(user) + " " \
        + sudo_env \
        + (f"PYTHONPATH={shlex.quote(pythonpath)} "
           if pythonpath else "") \
        + shlex.join(argv)
    script = ("do shell script " + json.dumps(inner)
              + " with administrator privileges")
    return ["osascript", "-e", script]


def drop_privilege_prefix(user: str) -> list[str]:
    """Prefix running a command as the original user from root."""
    if not user:
        return []
    prefix = ["sudo", "-u", user, "-H", "env"]
    pythonpath = os.environ.get("PYTHONPATH", "")
    if pythonpath:
        prefix.append(f"PYTHONPATH={pythonpath}")
    return prefix
