#!/usr/bin/env bash
# Pre-push audit for public releases: tests, replay vs baseline, leak scan, doc parity (inside tests).
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m unittest discover -s tests -p 'test_eval_*.py'
python3 -m agy_eval run --out .agy-eval/prepush.json
python3 -m agy_eval diff --baseline evals/baselines/baseline.json --candidate .agy-eval/prepush.json

# Leak scan over everything git would publish from the eval surface.
python3 - <<'PY'
import subprocess, sys
from agy_eval.redact import scan_for_leaks
files = subprocess.run(["git", "ls-files", "agy_eval", "evals", "docs", "scripts", ".github"],
                       capture_output=True, text=True, check=True).stdout.split()
bad = []
for f in files:
    try:
        hits = scan_for_leaks(open(f, encoding="utf-8").read())
    except (OSError, UnicodeDecodeError):
        continue
    if hits:
        bad.append((f, hits))
for f, hits in bad:
    print("LEAK", f, hits)
sys.exit(1 if bad else 0)
PY
echo "agy-eval pre-push audit: OK"
