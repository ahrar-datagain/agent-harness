#!/usr/bin/env bash
# Run from the repository root with its locked environment and Chrome installed.
set -euo pipefail
umask 077
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 124' TERM INT
out="$work/cases"
node integrations/playwright/example.mjs "$out"
ux=(.venv/bin/harness ux)
plan=(--plan "$out/plan.json")
pair=("${plan[@]}" --baseline "$out/before.json" --run "$out/after.json")
"${ux[@]}" baseline "${plan[@]}" --run "$out/before.json" > "$work/prior"
"${ux[@]}" walk "${plan[@]}" --run "$out/after.json" > "$work/current"
"${ux[@]}" compare "${pair[@]}" > "$work/change"
"${ux[@]}" review "${pair[@]}" --template > "$work/review"
.venv/bin/python -IB - "$work" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
def read(name):
    return json.loads((root / name).read_bytes())

assert read("prior")["cases"][0]["ambiguous"] == 3
assert read("current")["cases"][0]["ambiguous"] == 0
assert read("change")["cases"][0]["delta"]["keystrokes"] == 0
assert read("review")["cases"][0]["hierarchy"] == "unseen"
assert read("review")["reviewer"] is None
print("Four ambiguous controls detected. Candidate and reload checked. No release claim.")
PY
