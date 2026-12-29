"""Upstream tracking for hao-patcher / hao-runtime.

The patcher is only known to work against the commits recorded in
upstream-pins.json. Following the LSM freshness rule, a kit whose
manifest records a different (or no) hao_runtime_commit is never used
silently: dry runs warn, --execute refuses. Pins are updated manually
after tests pass and the kit is rebuilt -- nothing auto-updates.
"""
from __future__ import annotations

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


def kit_commit_problems(kit: Path, pins: dict) -> list[str]:
    """Compare a kit manifest against the pins.

    Reads kit.json; hao_runtime_commit may sit at the top level or
    under "upstream". Missing or mismatched records are problems --
    an unrecorded kit is treated as stale, never assumed current.
    """
    try:
        data = json.loads((kit / "kit.json").read_text())
    except (OSError, ValueError):
        return [f"kit manifest {kit}/kit.json is missing or unreadable; "
                "its upstream commits cannot be verified"]
    recorded = {}
    for name, key in (("hao-runtime", "hao_runtime_commit"),
                      ("hao-patcher", "hao_patcher_commit")):
        value = data.get(key) or data.get("upstream", {}).get(key)
        if value:
            recorded[name] = str(value)
    problems = []
    for name in PIN_NAMES:
        pin = pins[name]["commit"]
        got = recorded.get(name)
        if got is None:
            if name == "hao-runtime":
                problems.append(
                    "kit manifest does not record hao_runtime_commit; "
                    "refusing to assume it matches pin "
                    f"{_short(pin)} (rebuild the kit so it records it)")
        elif not (pin.startswith(got) or got.startswith(pin)):
            problems.append(
                f"kit was built against {name} {_short(got)}, but the "
                f"pin is {_short(pin)}; rebuild the kit or update the "
                "pin after verifying compatibility")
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
