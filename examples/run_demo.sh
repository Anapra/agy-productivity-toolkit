#!/usr/bin/env bash
# Reproducible 90-second terminal showcase for AGY Engineering Productivity Toolkit.
# Runs real toolkit modules inside an isolated disposable directory with zero
# personal paths, live transcripts, or third-party dependencies.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

DEMO_DIR="$(mktemp -d /tmp/agy-demo.XXXXXX)"
trap 'rm -rf "$DEMO_DIR"' EXIT

unset AGY_DISABLE_HOOKS || true
unset AGY_OBJECTIVE_CONTRACT
export HOME="$DEMO_DIR" TMPDIR="$DEMO_DIR" AGY_SUPERVISOR_STATE_DIR="$DEMO_DIR/supervisor"
export AGY_STOP_SYNC_ADVISORY=1 AGY_DISABLE_ASYNC_WORKER=1
export AGY_WORKSPACE_ROOT="$DEMO_DIR/workspaces"
export AGY_PRIVATE_DIR="$DEMO_DIR/workspaces/private-workspace"
export AGY_CLI_HOME="$DEMO_DIR/cli-home"
export AGY_ROUTING_POLICY_PATH="$REPO_ROOT/benchmarks/routing_policy.json"
export AGENT_TELEMETRY_PATH="$AGY_CLI_HOME/telemetry/hooks.jsonl"

DEMO_WS="$AGY_WORKSPACE_ROOT/workspace-alpha"
mkdir -p "$DEMO_WS/.agents/rules" "$DEMO_WS/.agents/staging" \
         "$AGY_PRIVATE_DIR" "$AGY_CLI_HOME/telemetry"

cp "$REPO_ROOT/examples/hooks_telemetry.sample.jsonl" "$AGENT_TELEMETRY_PATH"
cp "$REPO_ROOT/examples/capability_cache.sample.json" "$AGY_CLI_HOME/telemetry/capability_cache.json"

banner() {
  printf "\n====================================================================\n"
  printf "  %s\n" "$1"
  printf "====================================================================\n"
}

banner "AGY PRODUCTIVITY TOOLKIT — 90-SECOND TERMINAL SHOWCASE"
printf "  [DEMO — SYNTHETIC WORKSPACE] : Disposable %s | Sample hooks & transcripts\n" "$DEMO_DIR"
printf "  [VERIFIED LIVE EVIDENCE]     : Calibrated Nov 27 policy (100 V2 runs + 5/5 live holdout)\n"

# ----------------------------------------------------------------------------
banner "[00-15s] 1. THE STARTING PROBLEM [DEMO — SYNTHETIC WORKSPACE]"
# ----------------------------------------------------------------------------
printf "> Evaluating PreToolUse shell gate on synthetic commands inside workspace-alpha:\n"
python3 - "$DEMO_WS" "$REPO_ROOT/agy_toolkit/auto_approve_command.py" <<'PY'
import json, subprocess, sys
ws, script = sys.argv[1], sys.argv[2]
for label, cmd in [
    ("Chained utility", "ls -la && git status"),
    ("Private dir read", "cat ../private-workspace/notes.md"),
    ("Safe single read", "ls -la"),
]:
    res = subprocess.run(
        [sys.executable, script],
        input=json.dumps({"cwd": ws, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}),
        text=True, capture_output=True, check=True,
    )
    print(f"  [{label}] '{cmd}' -> {res.stdout.strip()}")
PY

# ----------------------------------------------------------------------------
banner "[15-30s] 2. SYSTEM OBSERVES [DEMO — SYNTHETIC WORKSPACE]"
# ----------------------------------------------------------------------------
printf "> Sample hook latency & permission-friction report (hooks.jsonl):\n"
python3 "$REPO_ROOT/agy_toolkit/hook_latency_report.py" --path "$AGENT_TELEMETRY_PATH"

printf "\n> Simulating turn end (Stop hook scans new transcript delta -> staging):\n"
TP_FILE="$DEMO_DIR/transcript.jsonl"
cat > "$TP_FILE" <<'JSONL'
{"step_index": 0, "type": "PLANNER_RESPONSE", "content": "Ran ls -la && git status across dirs."}
{"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>\nCorrection: always split read-only commands into single checks without && chaining.\n</USER_REQUEST>"}
JSONL

python3 - "$DEMO_WS" "$TP_FILE" "$REPO_ROOT/agy_toolkit/universal_stop_miner.py" <<'PY'
import json, subprocess, sys
ws, tp, script = sys.argv[1], sys.argv[2], sys.argv[3]
res = subprocess.run(
    [sys.executable, script],
    input=json.dumps({"conversationId": "demo-conv-001", "transcriptPath": tp, "cwd": ws}),
    text=True, capture_output=True, check=True,
)
print("  Stop hook response:", res.stdout.strip())
PY

# ----------------------------------------------------------------------------
banner "[30-50s] 3. LEARNS & HUMAN APPROVES [DEMO — SYNTHETIC WORKSPACE]"
# ----------------------------------------------------------------------------
printf "> Step 3a: List staged candidate extracted from raw correction:\n"
python3 "$REPO_ROOT/agy_toolkit/promote_candidate.py" --workspace "$DEMO_WS" --list

printf "\n> Step 3b: Explicit human review before promotion (no silent self-editing):\n"
printf "  Staged candidate (raw) : Correction: always split read-only commands into single checks without && chaining.\n"
printf "  Human-refined rule     : Always split read-only commands into single checks without && chaining.\n"

printf "\n> Step 3c: Promote candidate [1] -> .agents/rules/mined_rules.md:\n"
python3 "$REPO_ROOT/agy_toolkit/promote_candidate.py" \
  --workspace "$DEMO_WS" \
  --promote 1 \
  --rule "Always split read-only commands into single checks without && chaining."

printf "\n> Persisted rule registry (mined_rules.md):\n"
cat "$DEMO_WS/.agents/rules/mined_rules.md"

printf "\n> Next SessionStart loads updated rule + calibrated routing line:\n"
python3 - "$DEMO_WS" "$REPO_ROOT/agy_toolkit/universal_session_start.py" <<'PY'
import json, subprocess, sys
ws, script = sys.argv[1], sys.argv[2]
res = subprocess.run(
    [sys.executable, script],
    input=json.dumps({"cwd": ws, "workspacePaths": [ws]}),
    text=True, capture_output=True, check=True,
)
msg = json.loads(res.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
print(msg)
PY

# ----------------------------------------------------------------------------
banner "[50-70s] 4. INTELLIGENT EXECUTION [VERIFIED LIVE EVIDENCE]"
# ----------------------------------------------------------------------------
printf "> Calibrated Nov 27 BigQuery SQL route (derived from 100 live V2 runs):\n"
python3 "$REPO_ROOT/agy_toolkit/agy_routed.py" --category bigquery_sql --print-route

printf "\n> Terminal debugging prompt classification -> calibrated primary model:\n"
MODEL_PICK="$(python3 "$REPO_ROOT/agy_toolkit/agy_routed.py" -p "Debug failing unittest traceback" --print-model)"
printf "  Selected primary model: %s\n" "$MODEL_PICK"

# ----------------------------------------------------------------------------
banner "[70-90s] 5. MEASURED EVIDENCE [DEMO — SYNTHETIC WORKSPACE]"
# ----------------------------------------------------------------------------
printf "> Expanded offline holdout suite — 15 tasks (3 per category, deterministic fixtures):\n"
printf "  (Live baseline contrast [VERIFIED LIVE EVIDENCE]: 5-task live out-of-sample routing\n"
printf "   validation achieved 5/5 completed, 1.000 assertion score, 6.60 avg tools, 29.7s P50)\n\n"
python3 "$REPO_ROOT/agy_toolkit/eval_models.py" \
  --suite holdout \
  --dry-run

printf "\nDemo complete. Temp isolated workspace %s will be removed on exit.\n" "$DEMO_DIR"
