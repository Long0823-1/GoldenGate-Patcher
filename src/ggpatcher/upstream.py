"""Upstream tracking for hao-patcher / hao-runtime.

The patcher is only known to work against the commits recorded in
upstream-pins.json. Following the LSM freshness rule, a kit whose
manifest records a different (or no) hao_runtime_commit is never used
silently: dry runs warn, --execute refuses. Pins are updated manually
after tests pass and the kit is rebuilt -- nothing auto-updates.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

PIN_NAMES = ("hao-patcher", "hao-runtime")


def pins_path() -> Path:
    """Locate upstream-pins.json in a repo checkout or an .app bundle."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "upstream-pins.json"
        if candidate.is_file():
            return candidate
    return here.parent / "upstream-pins.json"


def load_pins(path: Path | None = None) -> dict:
    return json.loads((path or pins_path()).read_text())


def _short(commit: str) -> str:
    return commit[:12]


def declarations_path(kit: Path) -> Path:
    """Sidecar holding GoldenGate-Patcher declarations for a staged kit.

    A staged kit is immutable: hao-assemble verifies every file against
    kit-files.jsonl, so writing capabilities/pins into kit.json after
    staging breaks assembly ("the contents differ from the list made
    when the kit was staged", seen on real hardware 2026-12-30).
    Declarations therefore live OUTSIDE the kit directory, next to it.
    """
    return kit.parent / (kit.name + ".ggpatcher.json")


def load_declarations(kit: Path) -> dict:
    """Merged declarations: kit.json (if recorded at staging) + sidecar."""
    data: dict = {}
    for path in (kit / "kit.json", declarations_path(kit)):
        try:
            loaded = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(loaded, dict):
            caps = loaded.get("capabilities")
            if isinstance(caps, dict):
                data.setdefault("capabilities", {}).update(caps)
            for key in ("hao_runtime_commit", "hao_patcher_commit"):
                value = loaded.get(key) or \
                    loaded.get("upstream", {}).get(key)
                if value:
                    data[key] = str(value)
    return data


def kit_manifest_problems(kit: Path) -> list[str]:
    """Detect a kit.json edited after staging (kit-files.jsonl mismatch).

    hao-assemble re-hashes the whole kit; catching the common case
    (kit.json rewritten to add declarations) here fails fast with a
    clear reason instead of after minutes of hashing.
    """
    listing = kit / "kit-files.jsonl"
    manifest = kit / "kit.json"
    if not listing.is_file() or not manifest.is_file():
        return []
    recorded = None
    try:
        with listing.open() as fh:
            for line in fh:
                if '"kit.json"' not in line:
                    continue
                entry = json.loads(line)
                if entry.get("path") == "kit.json":
                    recorded = entry.get("sha256")
                    break
    except (OSError, ValueError):
        return []
    if not recorded:
        return []
    actual = hashlib.sha256(manifest.read_bytes()).hexdigest()
    if actual != recorded:
        return ["kit.json differs from kit-files.jsonl: the kit was "
                "edited after staging, so hao-assemble will refuse it. "
                "Re-stage the kit (declarations belong in the sidecar "
                f"{declarations_path(kit).name}, not in kit.json) or "
                "regenerate kit-files.jsonl with hao's files.Record"]
    return []


def kit_commit_problems(kit: Path, pins: dict) -> list[str]:
    """Compare a kit manifest against the pins.

    Reads kit.json plus the sidecar declarations file (the kit itself
    is immutable after staging). Missing or mismatched records are
    problems -- an unrecorded kit is treated as stale, never assumed
    current.
    """
    if not (kit / "kit.json").is_file():
        return [f"kit manifest {kit}/kit.json is missing or unreadable; "
                "its upstream commits cannot be verified"]
    data = load_declarations(kit)
    recorded = {}
    for name, key in (("hao-runtime", "hao_runtime_commit"),
                      ("hao-patcher", "hao_patcher_commit")):
        value = data.get(key)
        if value:
            recorded[name] = str(value)
    problems = []
    for name in PIN_NAMES:
        pin = pins[name]["commit"]
        # A kit staged at an older hao-patcher commit stays valid when
        # only the assemble binary moved (e.g. the already-unmounted
        # fix): those commits are listed explicitly, never assumed.
        accepted = [pin] + list(
            pins[name].get("also_accepted_kit_commits") or [])
        got = recorded.get(name)
        if got is None:
            if name == "hao-runtime":
                problems.append(
                    "kit manifest does not record hao_runtime_commit; "
                    "refusing to assume it matches pin "
                    f"{_short(pin)} (rebuild the kit so it records it)")
        elif not any(a.startswith(got) or got.startswith(a)
                     for a in accepted):
            problems.append(
                f"kit was built against {name} {_short(got)}, but the "
                f"pin is {_short(pin)}; rebuild the kit or update the "
                "pin after verifying compatibility")
    return problems


def assemble_binary_problems(work: Path, pins: dict) -> list[str]:
    """The hao-assemble binary must be the pinned build, not a stale
    file left in the work dir (2026-12-30: an old binary without the
    already-unmounted fix failed the real assembly). Provenance is
    written by the build-assemble stage; missing/mismatched is a
    refusal, never an assumption."""
    import os
    binary = work / "hao-assemble"
    provenance = work / "hao-assemble.json"
    pin = pins["hao-patcher"]["commit"]
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return [f"hao-assemble binary {binary} is missing or not "
                "executable; run the build-assemble stage"]
    try:
        record = json.loads(provenance.read_text())
    except (OSError, ValueError):
        return [f"hao-assemble provenance {provenance} is missing or "
                "unreadable; refusing to use a binary of unknown "
                "origin (run the build-assemble stage)"]
    problems = []
    got = str(record.get("hao_patcher_commit") or "")
    if not (pin.startswith(got) and got) and not got.startswith(pin):
        problems.append(
            f"hao-assemble was built from hao-patcher {_short(got) or '(unrecorded)'}, "
            f"but the pin is {_short(pin)}; refusing a stale binary "
            "(run the build-assemble stage)")
    recorded_sha = str(record.get("sha256") or "")
    actual_sha = hashlib.sha256(binary.read_bytes()).hexdigest()
    if recorded_sha != actual_sha:
        problems.append(
            "hao-assemble binary differs from its provenance sha256; "
            "refusing it (run the build-assemble stage)")
    return problems


@dataclass
class UpstreamStatus:
    name: str
    repo: str
    pin: str
    head: str = ""
    error: str = ""
    commits: list[str] = field(default_factory=list)

    @property
    def state(self) -> str:
        if self.error:
            return "unknown"
        return "current" if self.head == self.pin else "update"

    def render(self) -> str:
        if self.error:
            return (f"UNKNOWN {self.name} ({self.repo}): cannot check "
                    f"upstream ({self.error}); pin {_short(self.pin)} "
                    "is unverified, not assumed current")
        if self.state == "current":
            return (f"OK      {self.name} ({self.repo}): HEAD "
                    f"{_short(self.head)} matches the pin")
        lines = [f"UPDATE  {self.name} ({self.repo}): pin "
                 f"{_short(self.pin)} -> HEAD {_short(self.head)} "
                 "-- 要対応 (pin更新→テスト→kit再構築)"]
        lines += [f"          {c}" for c in self.commits]
        return "\n".join(lines)


def ls_remote_head(url: str, runner=subprocess.run) -> str:
    proc = runner(["git", "ls-remote", url, "HEAD"],
                  capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise OSError((proc.stderr or "git ls-remote failed").strip())
    return proc.stdout.split()[0]


def compare_commits(repo: str, base: str, head: str,
                    opener=urllib.request.urlopen) -> list[str]:
    """Commit subjects between pin and HEAD via the GitHub API."""
    url = f"https://api.github.com/repos/{repo}/compare/{base}...{head}"
    request = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json",
                      "User-Agent": "GoldenGate-Patcher"})
    with opener(request, timeout=30) as response:
        data = json.loads(response.read())
    return [f"{c['sha'][:12]} {c['commit']['message'].splitlines()[0]}"
            for c in data.get("commits", [])]


def check_upstream(pins: dict, head_fn=ls_remote_head,
                   compare_fn=compare_commits) -> list[UpstreamStatus]:
    statuses = []
    for name in PIN_NAMES:
        entry = pins[name]
        status = UpstreamStatus(name=name, repo=entry["repo"],
                                pin=entry["commit"])
        try:
            status.head = head_fn(entry["url"])
        except Exception as e:  # network, git missing, DNS, ...
            status.error = str(e) or e.__class__.__name__
        if status.state == "update":
            try:
                status.commits = compare_fn(entry["repo"], status.pin,
                                            status.head)
            except Exception as e:
                status.commits = [f"(差分コミット一覧を取得できません: {e})"]
        statuses.append(status)
    return statuses


def check_exit_code(statuses: list[UpstreamStatus]) -> int:
    """0 = all current, 1 = update available, 2 = could not check."""
    if any(s.state == "update" for s in statuses):
        return 1
    if any(s.state == "unknown" for s in statuses):
        return 2
    return 0
