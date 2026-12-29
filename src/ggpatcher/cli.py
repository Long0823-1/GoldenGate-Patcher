"""ggpatcher CLI. Dry-run by default; writing is gated and fail-closed.

The assembly entry inherited from ARM-Support/hao-patcher erases a whole
disk and refuses the running disk. Until the kit declares container-target
support (kit.json: capabilities.partition_target == true), --execute stops
with rc=3 before any write. That gate is the product's core safety rule:
Tahoe must never be the thing that gets erased.
"""
from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

from . import gpu, plan as plan_mod, preflight


def cmd_preflight(_args) -> int:
    report = preflight.run_preflight()
    print(report.render())
    return 0 if report.ok else 1


def cmd_gpu(args) -> int:
    g = gpu.classify(gpu.parse_pci_id(args.vendor), gpu.parse_pci_id(args.device))
    print(f"{g.name}  family={g.family}  pack={g.pack}  "
          f"{'proven' if g.proven else 'UNVERIFIED on real hardware'}")
    return 0


def cmd_plan(args) -> int:
    disk = plan_mod.DiskState(
        whole_disk=args.disk,
        tahoe_container=args.container,
        tahoe_container_bytes=args.container_gib * plan_mod.GIB,
        tahoe_free_bytes=args.free_gib * plan_mod.GIB,
        unallocated_bytes=args.unallocated_gib * plan_mod.GIB,
    )
    p = plan_mod.make_plan(disk, args.size_gib)
    for refusal in p.refusals:
        print(f"REFUSED: {refusal}")
    for i, step in enumerate(p.steps, 1):
        print(f"{i}. {step}")
    for cmd in p.commands:
        print("   $ " + shlex.join(cmd))
    print("Plan only -- nothing was written.")
    return 0 if p.ok else 1


def kit_supports_partition_target(kit: Path) -> bool:
    try:
        data = json.loads((kit / "kit.json").read_text())
    except (OSError, ValueError):
        return False
    return bool(data.get("capabilities", {}).get("partition_target"))


def cmd_install(args) -> int:
    if not args.execute:
        print("Dry run. Re-run with --execute --confirm-partition <diskXsY> "
              "to write. Nothing was written.")
        return 0
    if not args.confirm_partition:
        print("REFUSED: --confirm-partition <diskXsY> is required; "
              "the target partition is never guessed.", file=sys.stderr)
        return 2
    if not kit_supports_partition_target(Path(args.kit)):
        print("REFUSED: this kit does not declare container-target "
              "assembly (capabilities.partition_target). The inherited "
              "assembly erases a whole disk, which would destroy Tahoe. "
              "Stopping before any write.", file=sys.stderr)
        return 3
    print("Container-target assembly is not implemented yet "
          "(see ROADMAP.md). Stopping before any write.", file=sys.stderr)
    return 3


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ggpatcher")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("preflight").set_defaults(fn=cmd_preflight)

    g = sub.add_parser("gpu")
    g.add_argument("--vendor", required=True)
    g.add_argument("--device", required=True)
    g.set_defaults(fn=cmd_gpu)

    p = sub.add_parser("plan")
    p.add_argument("--size-gib", type=int, default=80)
    p.add_argument("--disk", default="disk0")
    p.add_argument("--container", default="disk0s2")
    p.add_argument("--container-gib", type=int, required=True)
    p.add_argument("--free-gib", type=int, required=True)
    p.add_argument("--unallocated-gib", type=int, default=0)
    p.set_defaults(fn=cmd_plan)

    i = sub.add_parser("install")
    i.add_argument("--kit", required=True)
    i.add_argument("--execute", action="store_true")
    i.add_argument("--confirm-partition", default="")
    i.set_defaults(fn=cmd_install)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
