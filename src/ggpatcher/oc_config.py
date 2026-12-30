"""OpenCore config.plist primitives shared by esp/boot_profile/cli.

One GUID, one boot-args token handling, one plist write path:
atomic (tmp + replace) and only when content differs, so an
interrupted write never corrupts the ESP config and re-runs are
idempotent everywhere (previously 17 direct write_bytes sites
with mixed unconditional/conditional behaviour).
"""
from __future__ import annotations

import os
import plistlib
from pathlib import Path

# Apple NVRAM variable GUID holding boot-args / csr-active-config.
BOOT_ARGS_GUID = "7C436110-AB2A-4BBB-A880-FE41995C9F82"


def read_plist(path: Path) -> dict:
    return plistlib.loads(Path(path).read_bytes())


def write_plist_if_differs(path: Path, data: dict) -> bool:
    """Atomically write DATA to PATH iff it changes. Returns
    True when written."""
    path = Path(path)
    blob = plistlib.dumps(data)
    try:
        if path.read_bytes() == blob:
            return False
    except OSError:
        pass
    tmp = path.with_name(path.name + ".ggpatcher-tmp")
    tmp.write_bytes(blob)
    os.replace(tmp, path)
    return True


def boot_arg_tokens(config: dict) -> list[str]:
    nvram = config.get("NVRAM", {}).get("Add", {})
    value = nvram.get(BOOT_ARGS_GUID, {}).get("boot-args", "")
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return value.split()


def set_boot_arg_tokens(config: dict, tokens: list[str]) -> None:
    add = config.setdefault("NVRAM", {}).setdefault("Add", {})
    guid = add.setdefault(BOOT_ARGS_GUID, {})
    guid["boot-args"] = " ".join(tokens)
