# 90-Second Terminal Demo Storyboard (`examples/run_demo.sh`)

Use this script alongside [`examples/run_demo.sh`](../examples/run_demo.sh) when recording with `asciinema rec demo.cast` or terminal capture. Every command executes the real toolkit modules against a disposable `/tmp/agy-demo.XXXXXX` environment without exposing personal workspaces, credentials, or live telemetry.

To keep synthetic walkthrough data separate from measured production results, both the terminal script and narration distinguish:
- **`[DEMO — SYNTHETIC WORKSPACE]`**: Simulated workspace (`workspace-alpha`), synthetic correction transcript, sample telemetry (`hooks_telemetry.sample.jsonl`), and offline deterministic fixtures.
- **`[VERIFIED LIVE EVIDENCE]`**: Real calibrated Nov 27 routing policy (`benchmarks/routing_policy.json`), 100 live V2 benchmark runs across 4 models, and the **Live out-of-sample routing validation — 5 tasks** (`5/5` completed, `1.000` assertion score, `6.60` avg tools, `29.7s` P50 latency).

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

### `[00–15s]` 1. The Starting Problem: Friction & Security Quarantine `[DEMO — SYNTHETIC WORKSPACE]`
- **On screen:** `auto_approve_command.py` evaluates three `run_command` inputs inside `workspace-alpha`:
  1. `ls -la && git status` -> `{"decision": "ask"}` (chaining friction)
  2. `cat ../private-workspace/notes.md` -> `{"decision": "force_ask"}` (cross-workspace quarantine block)
  3. `ls -la` -> `{"decision": "allow"}` (safe single read-only command)
- **Narration cue:** *"In this isolated synthetic workspace, PreToolUse catches shell chaining that causes permission fatigue while blocking cross-workspace reads into the private folder—and auto-approves safe read-only checks."*

### `[15–30s]` 2. System Observes: Telemetry & Incremental Mining `[DEMO — SYNTHETIC WORKSPACE]`
- **On screen:** `hook_latency_report.py` summarizes `hooks.jsonl` within P95 budgets, and `universal_stop_miner.py` scans a new correction turn incrementally from `transcript.jsonl` into `.agents/staging/candidates.jsonl`.
- **Narration cue:** *"Real host telemetry showed 47.3% of 110 PreToolUse checks triggering confirmation prompts. Here, on a synthetic turn end, the Stop hook scans only newly appended transcript bytes, scrubs secrets, and stages the raw correction without silently modifying any rule files."*

### `[30–50s]` 3. Learns & Human Approves: Governed Memory -> Reload `[DEMO — SYNTHETIC WORKSPACE]`
- **On screen:**
  1. `promote_candidate.py --list` displays staged item `[1]` verbatim (`Staged candidate (raw): ...`).
  2. Terminal prints the explicit human review step (`Human-refined rule: ...`).
  3. `--promote 1 --rule "..."` writes `R-001` atomically to `.agents/rules/mined_rules.md`, and `universal_session_start.py` reloads it cleanly on the next startup.
- **Narration cue:** *"Notice the human gate: we inspect the raw staged correction first, refine the phrasing into an explicit guardrail, promote it atomically to R-001, and see the next SessionStart load it automatically."*

### `[50–70s]` 4. Intelligent Execution: Category-Calibrated Routing `[VERIFIED LIVE EVIDENCE]`
- **On screen:** `agy_routed.py --category bigquery_sql --print-route` and `-p "Debug failing unittest traceback" --print-model` inspect the calibrated Nov 27 `routing_policy.json`.
- **Narration cue:** *"Rather than routing every prompt to one default model, these real calibrated routes from 100 live V2 runs pick hydrogen-medium for BigQuery SQL and flash-low for debugging—with clean temp-workspace fallback."*

### `[70–90s]` 5. Measured Evidence: Two-Stage Holdout Validation `[DEMO — SYNTHETIC WORKSPACE]` / `[VERIFIED LIVE EVIDENCE]`
- **On screen:** `eval_models.py --suite holdout --dry-run` validates the **Expanded offline holdout suite — 15 tasks** (`15/15` disjoint fixtures, 3 per category), paired with the summary of the **Live out-of-sample routing validation — 5 tasks** (`5/5` completed, `1.000` assertion score, `6.60` avg tools, `29.7s` P50 latency).
- **Narration cue:** *"Finally, we run the expanded 15-task offline holdout suite via deterministic fixtures—building on the Nov 27 live 5-task out-of-sample validation where calibrated routing with fallback scored 5 out of 5 in stdlib Python 3.11+."*
