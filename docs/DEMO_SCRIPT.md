# 90-Second Terminal Demo Storyboard (`examples/run_demo.sh`)

Use this script alongside `examples/run_demo.sh` when recording with `asciinema rec demo.cast` or screen capture. Every command executes the real toolkit modules against a disposable `/tmp/agy-demo.XXXXXX` environment without exposing personal workspaces, credentials, or live telemetry.

---

## Recording Setup

```bash
cd /path/to/agy-productivity-toolkit
chmod +x examples/run_demo.sh
bash examples/run_demo.sh
```

To record cleanly with `asciinema`:

```bash
asciinema rec --title "AGY Engineering Productivity Toolkit (90s)" -c "bash examples/run_demo.sh" demo.cast
```

---

## Timed Narration Beats (00s – 90s)

### `[00–15s]` 1. The Starting Problem: Friction & Security Quarantine
- **On screen:** `auto_approve_command.py` evaluates three `run_command` inputs inside `workspace-alpha`:
  1. `ls -la && git status` -> `{"decision": "ask"}` (chaining friction)
  2. `cat ../private-workspace/notes.md` -> `{"decision": "force_ask"}` (cross-workspace quarantine block)
  3. `ls -la` -> `{"decision": "allow"}` (safe single read-only command)
- **Narration cue:** *"Default AI coding sessions swing between two extremes: interrupting you on harmless commands or risking private directories. Here, PreToolUse enforces fail-closed security and emits zero-PII friction telemetry."*

### `[15–30s]` 2. System Observes: Telemetry & Incremental Mining
- **On screen:** `hook_latency_report.py` summarizes `hooks.jsonl` within P95 budgets, and `universal_stop_miner.py` reads a new correction turn incrementally from `transcript.jsonl` into `.agents/staging/candidates.jsonl`.
- **Narration cue:** *"In telemetry, 47.3% of our 110 baseline PreToolUse checks triggered prompts. Whenever a turn finishes, the Stop hook scans only new bytes of the transcript, scrubs secrets, and stages actionable rules—never modifying instructions silently."*

### `[30–50s]` 3. Learns & Human Approves: Governed Memory -> Reload
- **On screen:** `promote_candidate.py --list` displays staged item `[1]`; `--promote 1 --rule "..."` writes `R-001` atomically to `.agents/rules/mined_rules.md`; `universal_session_start.py` injects updated rules and the calibrated routing status line on the next session.
- **Narration cue:** *"A human stays at the center. One atomic command promotes the candidate into a non-reusable R-nnn rule with always-on frontmatter, so the very next SessionStart loads it cleanly."*

### `[50–70s]` 4. Intelligent Execution: Category-Calibrated Routing
- **On screen:** `agy_routed.py --category bigquery_sql --print-route` and `-p "Debug failing unittest traceback" --print-model`.
- **Narration cue:** *"Instead of guessing which model to call, our calibrated router picks the strongest model per task type—hydrogen-medium for SQL and repo exploration, flash-low for Python and debugging—with automatic clean-workspace fallback."*

### `[70–90s]` 5. Measured Evidence: Isolated Holdout Verification
- **On screen:** `eval_models.py --tasks-file benchmarks/tasks_v2_holdout.json --dry-run` verifies all 15 disjoint holdout tasks offline (expanding on our Nov 27 live 100-run V2 matrix and 5/5 `1.000` baseline holdout run).
- **Narration cue:** *"Automated unit tests, 100 live disposable-workspace benchmark runs, and verified holdout suites—zero third-party dependencies, standard library Python 3.11+."*
