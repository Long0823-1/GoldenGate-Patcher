"""Single source of truth for every path the core touches.

Before this module, the work root default (~/gg-build), kit
location, assemble-local, volgroup glob, markers and backups were
re-derived with string literals in pipeline / recreate /
autodetect / cli, and expanduser/resolve handling differed per
call site (fresh_purge resolved, --confirm-work did not, so a
symlinked work root was refused). GUI and CLI both go through
Layout now; nothing else spells these paths.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

DEFAULT_WORK = "~/gg-build"
STATE_NAME = "pipeline-state.json"
# The child folder historically named "work" under the work root
# (~/gg-build/work/kit-out). Kept for layout compatibility with
# kits already staged on real machines; named once here so the
# collision is explicit instead of repeated literals.
BUILD_SUBDIR = "work"


def expand(path: str | Path) -> Path:
    return Path(path).expanduser()


def resolve(path: str | Path) -> Path:
    return expand(path).resolve()


@dataclass(frozen=True)
class Layout:
    """All paths under one work root, resolved exactly once."""

    root: Path

    @classmethod
    def of(cls, work: str | Path | None = None) -> "Layout":
        return cls(resolve(work or DEFAULT_WORK))

    # -- top level -------------------------------------------------
    @property
    def build(self) -> Path:            # <root>/work (legacy name)
        return self.root / BUILD_SUBDIR

    @property
    def inputs(self) -> Path:
        return self.root / "inputs"

    @property
    def store(self) -> Path:
        return self.root / "store"

    @property
    def state(self) -> Path:
        return self.root / STATE_NAME

    @property
    def backup_dir(self) -> Path:
        return self.root / "backup"

    @property
    def esp_backup(self) -> Path:
        return self.backup_dir / "esp-backup.tar"

    @property
    def hao_assemble(self) -> Path:
        return self.root / "hao-assemble"

    @property
    def hao_assemble_record(self) -> Path:
        return self.root / "hao-assemble.json"

    @property
    def refind_cache(self) -> Path:
        return self.root / "refind"

    @property
    def gpu_donor_staged(self) -> Path:
        return self.root / "gpu-donor" / "staged"

    @property
    def store_patches(self) -> Path:
        return self.store / "patches"

    def clone(self, name: str) -> Path:
        return self.root / name

    # -- build subtree ---------------------------------------------
    @property
    def kit(self) -> Path:
        return self.build / "kit-out"

    @property
    def assemble_local(self) -> Path:
        return self.build / "assemble-local"

    @property
    def mom(self) -> Path:
        return self.build / "mom3"

    def marker(self, relative: str) -> Path:
        return self.root / relative

    def volgroup(self) -> Path:
        """Newest staged volgroup, or the legacy fallback path."""
        found = sorted(self.root.glob(
            "store/artifacts/volgroup-*/volgroup"))
        return found[-1] if found else self.build / "volgroup"

    def resolve_kit(self, explicit: str = "") -> Path:
        """The one kit location every stage/gate agrees on.

        Explicit kit wins; an explicit parent (<root>/work) or the
        work root itself descends to kit-out inside it only when
        kit-out/kit.json actually exists there. Anything else is
        returned as-is and refused fail-closed by the gate.
        """
        if not explicit:
            return self.kit
        kit = expand(explicit)
        if (kit / "kit.json").is_file():
            return kit
        for candidate in (kit / "kit-out",
                          kit / BUILD_SUBDIR / "kit-out"):
            if (candidate / "kit.json").is_file():
                return candidate
        return kit
