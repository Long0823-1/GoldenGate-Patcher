#!/bin/sh
# Compare hao-patcher / hao-runtime HEADs with upstream-pins.json.
# Exit codes: 0 = pins current, 1 = update available (要対応),
# 2 = could not check (network etc.; never treated as current).
# This only reports; updating a pin is a manual, tested change
# (see docs/upstream.md).
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}" \
    exec python3 -m ggpatcher check-upstream "$@"
