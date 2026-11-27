# AGY Engineering Productivity & Continuous Improvement Toolkit

*A workspace-aware automation and learning framework for AI coding agents, combining lifecycle hooks, telemetry, incremental mining, human-approved engineering rules, and model evaluation.*

> **Core Philosophy — Human-Supervised Continuous Improvement:**
> Every workflow insight—whether mined from developer corrections in transcripts or detected from shell-permission friction telemetry—is staged with provenance, scrubbed for secrets, and applied **only** after explicit human approval. The agent never silently mutates its own permanent rules.

---

## Engineering Narrative & Motivation

**AGY Engineering Productivity & Human-Supervised Continuous Improvement Framework** began as a personal effort to eliminate repetitive friction in daily AI-assisted software and data engineering work, and evolved through a deliberate engineering arc:

`Personal productivity problem -> automation -> telemetry -> learning -> human governance -> model evaluation`

After starting on Gemini CLI as a Gemini Pro user and migrating to Antigravity (`agy`) within the Google/GCP ecosystem, recurring challenges emerged across multi-repository workspaces: cold-start context loss, repeated verbal corrections across sessions, slow manual command-approval prompts, and uncertainty over which model performed best for different coding, SQL, or debugging tasks.

Rather than writing ad-hoc wrapper scripts or letting an agent rewrite its own system prompts unchecked, this repository implements the full closed loop in **pure Python 3.11+ standard library** (`0` third-party runtime dependencies):
- Lifecycle hooks inject deterministic context and enforce security boundaries
- Zero-PII telemetry measures permission friction and hook latency
- Incremental transcript & usage mining stages candidate improvements
- Human-supervised promotion manages versioned, non-reusable rules (`R-nnn`)
- Isolated workspace benchmarks calibrate a category-aware fallback router (`agy_routed`)

**Technologies:** Python 3.11+ (stdlib-only), CLI automation, JSON / JSONL atomic persistence (`fcntl` locking), subprocess orchestration, zero-PII telemetry, model evaluation harnesses, Git, and Antigravity (`agy`) agent lifecycle hooks.

---

## End-to-End Architecture Loop

```text
  +-------------------------------------------------------------------------+
  |                        1. WORKSPACE INITIALIZATION                       |
  |  SessionStart (`universal_session_start.py`)                            |
  |   - Incremental catch-up scan + native vs fallback rule delivery check  |
  |   - Quarantined multi-workspace candidate briefing + active route line  |
  +-----------------------------------+-------------------------------------+
                                      |
                                      v
  +-------------------------------------------------------------------------+
  |                     2. GUARDED EXECUTION & TELEMETRY                     |
  |  PreToolUse (`auto_approve_command.py`)                                 |
  |   - Strict deny/glob/secret/private-dir checks -> `shlex` allowlist     |
  |   - Emits zero-PII latency & friction decision events (`hooks.jsonl`)   |
  +-----------------------------------+-------------------------------------+
                                      |
                                      v
  +-------------------------------------------------------------------------+
  |                 3. INCREMENTAL MINING & EFFICIENCY ADVISOR               |
  |  Stop (`universal_stop_miner.py` -> `miner_core.py`, `efficiency_advisor`)|
  |   - Byte-offset JSONL transcript scan within 1.5s latency budget        |
  |   - Friction & sequential-batch detectors gated against `agy` cache     |
  |   - Scrubs secrets -> deduplicates -> `.agents/staging/candidates.jsonl` |
  +-----------------------------------+-------------------------------------+
                                      |
                                      v
  +-------------------------------------------------------------------------+
  |                     4. HUMAN GOVERNANCE & QUALITY AUDIT                  |
  |  `promote_candidate.py` & `learning_quality_report.py`                  |
  |   - Explicit human `--promote` / `--reject --reason` / `--retire`       |
  |   - Writes non-reusable `R-nnn` IDs to `.agents/rules/mined_rules.md`   |
  |   - Audits delivery gaps, repeat-correction rate & token budgets        |
  +-----------------------------------+-------------------------------------+
                                      |
                                      v
  +-------------------------------------------------------------------------+
  |                   5. EMPIRICAL MODEL EVALUATION & ROUTING                |
  |  `eval_models.py` + `model_router.py` + `agy_routed.py`                 |
  |   - Per-attempt `mkdtemp()` sandboxes + NDJSON `stream-json` telemetry  |
  |   - Quality-first calibration -> `routing_policy.json` + history        |
  |   - Daily CLI wrapper escalates cleanly across fallback models          |
  +-------------------------------------------------------------------------+
```

---

## Quickstart

### 1. Clone & Verify Offline Tests (Zero Dependencies)

```bash
git clone <your-repo-url> agy-productivity-toolkit
cd agy-productivity-toolkit

# Run the full 66-test unit suite
python3 -m unittest discover -s tests -v

# Run offline benchmark dry-runs (25-task V2 suite + 5-task holdout suite)
python3 -m agy_toolkit.eval_models --dry-run
python3 -m agy_toolkit.eval_models --tasks-file benchmarks/tasks_v2_holdout.json --dry-run
```

### 2. Configure Workspace Paths (Optional Env Vars)

All locations default cleanly to standard home/repo directories and require no edits to source files:

```bash
export AGY_WORKSPACE_ROOT="$HOME"
export AGY_PRIVATE_DIR="$HOME/private-workspace"
export AGY_CLI_HOME="$HOME/.gemini/antigravity-cli"
export AGY_ROUTING_POLICY_PATH="$(pwd)/benchmarks/routing_policy.json"
```

### 3. Install Lifecycle Hooks & Daily Router

Copy `examples/hooks.json` to `~/.gemini/config/hooks.json` (updating `/path/to/agy-productivity-toolkit`), then inspect or invoke routed prompts directly:

```bash
python3 agy_toolkit/agy_routed.py --category bigquery_sql --print-route
python3 agy_toolkit/agy_routed.py -p "Investigate why tests fail without editing files" --print-model
python3 agy_toolkit/hook_latency_report.py
python3 agy_toolkit/learning_quality_report.py --all-workspaces
```

---

## 9-Capability Overview

| # | Capability | Module | Key Mechanism |
|---|------------|--------|---------------|
| 1 | Hook lifecycle & context | `universal_session_start.py` | Bounded startup scan, native `always_on` vs fallback injection, route summary |
| 2 | Command security & gating | `auto_approve_command.py` | Deny-first guard, `shlex` pipeline parsing, `AGY_PRIVATE_DIR` quarantine |
| 3 | Incremental transcript mining | `miner_core.py`, `universal_stop_miner.py` | Byte-offset JSONL cursor, torn-line recovery, `1.5s` soft latency budget |
| 4 | Tuned ruleset evaluation | `eval_miner.py`, `build_miner_corpus.py` | Stratified blind-review corpus, secret hard-fail, IPW recall weighting |
| 5 | Human rule governance | `promote_candidate.py`, `rule_registry.py` | Atomic promotion/rejection/retirement, Jaccard redundancy & token caps |
| 6 | Zero-PII hook telemetry | `hook_telemetry.py`, `hook_latency_report.py` | Whitelisted scalar fields, `0600` atomic rotation, P50/P95 latency budgets |
| 7 | Learning quality audit | `learning_quality_report.py` | Delivery gaps, post-promotion repeat corrections, staleness graduation queue |
| 8 | Proactive efficiency advisor | `efficiency_advisor.py` | Capability-gated friction & batching detectors with cooldown suppression |
| 9 | Model evaluation & routing | `eval_models.py`, `model_router.py`, `agy_routed.py` | Isolated `mkdtemp()` sandboxes, `stream-json` metrics, fallback routing |

---

## 5-Pillar Deep Dive

### 1. Workspace Intelligence
Multi-project environments frequently mix shared engineering repositories with sensitive workspaces. `miner_core.py` canonicalizes `file://` URIs via `os.path.realpath` across SQLite conversation indexes, while `universal_session_start.py` and `auto_approve_command.py` enforce a hard boundary around `AGY_PRIVATE_DIR`: sibling or root sessions can never view staged private candidates or read private paths via shell commands. `rule_registry.py` inspects both `GEMINI.md` `@[...]` includes and YAML `trigger: always_on` frontmatter across parent workspaces so rules are never injected twice.

### 2. Continuous Learning Pipeline
`universal_stop_miner.py` triggers `run_stop_mine_with_stats()` on turn completion, seeking deterministically from the persisted byte offset in `miner_state.json` (automatically resetting to `0` if a transcript truncated). Single corrupted JSONL lines increment error telemetry instead of aborting the scan. Matched corrections pass through secret redaction (`SECRET_INPUT_PATTERNS`) and deduplicate cleanly by `(conversation_id, stepIndex)` before staging.

### 3. Human-Supervised Memory
Nothing enters permanent memory without human consent. `promote_candidate.py` locks both `.agents/staging/candidates.jsonl` and `.agents/rules/mined_rules.md` (`fcntl.flock` + `os.replace`), supporting atomic multi-index approvals (`--promote 1 2`), structured rejection taxonomy (`--reject 1 --reason episodic_only`), redundancy warnings against `GEMINI.md`, and retirement (`--retire R-001 --reason consolidated_to_gemini`) into `retired_rules.md` so retired rule IDs are never reused.

### 4. Efficiency and Observability
Every hook invocation emits whitelisted timing/decision records to `hooks.jsonl` (`hook_telemetry.py`). `efficiency_advisor.py` syncs local CLI capabilities (`agy --version`, `agy models`, built-in skills) into `capability_cache.json` and detects recurring friction—such as shell-chaining prompts, sequential multi-directory tool runs, native-tool misses, or skill candidates—surfacing at most **1 actionable recommendation per startup** with configurable rejection cooldowns. `learning_quality_report.py` tracks delivery gaps and post-promotion repeat-correction rates as a North Star quality signal.

### 5. Model Intelligence
Prompt-only evals miss tool usage, multi-step exploration, and real command execution. `eval_models.py` runs each attempt inside an isolated `tempfile.mkdtemp()` fixture sandbox (`benchmarks/fixtures.py`), captures Antigravity v1.5.18 NDJSON `stream-json` events (`step_type: "tool"`, `tool_calls_by_type`, `usage`), verifies pre/post filesystem diffs cleanly, validates `run_command` read-only exploration credit strictly through `auto_approve_command`, and enforces strict `CATEGORY_ALLOWED_MODES`. `model_router.py` calibrates `routing_policy.json` quality-first (archiving prior policies to `history/`), and `agy_routed.py` brings calibrated routing + automatic fallback escalation to daily terminal workflows.

---

## Empirical Evidence & Case Study

### Framework Metrics Snapshot
- **13** active project workspaces audited by `learning_quality_report.py`
- **10** local CLI models discovered via `capability_cache.json` (`agy models` capability sync)
- **46/46 -> 66/66** passing offline unit tests (expanded from the efficiency-advisor milestone to full router, holdout, read-only diff, and sandbox hardening coverage)
- **4** active promoted behavioral rules in the root workspace (`R-002` through `R-005`)

### End-to-End Friction Case Study
1. **Problem:** Live telemetry across **110** `PreToolUse` evaluations showed a **47.3% prompt friction rate** (frequent user interruptions on chained commands and ad-hoc script one-liners).
2. **Detection:** `efficiency_advisor.py` analyzed `hooks.jsonl` and recent conversation transcripts, staging concrete `efficiency_prompt_friction_v1` and `efficiency_sequential_batch_v1` tips capped at 1 recommendation per session.
3. **Human Intervention:** Reviewing staged findings via `promote_candidate.py` led to promoting explicit guardrails: parallel subagent fan-out for multi-directory batches, single unchained read-only commands, and native file tools over ad-hoc inline Python.
4. **Measurement:** Subsequent `hooks.jsonl` events provide continuous visibility into `allow` vs `ask`/`force_ask` ratios across future sessions to quantify friction reduction.

### Benchmark Progression (Pilot -> 100-Run Tool Matrix -> Out-of-Sample Holdout)

#### Initial 5-Task Text-Only Pilot (`AvgTools = 0.00`)
An initial 5-task prompt-only baseline (`tasks.json`) showed why workspace fixtures are mandatory: `AvgTools` was **`0.00`** across all 4 models (`gemini-4-hydrogen-medium`: `4/5`, `gemini-3.8-flash-low`: `3/5`, `gemini-4-hydrogen-high`: `3/5`, `claude-sonnet-4-6`: `2/5` / `35.4s` mean), measuring text generation rather than tool execution or debugging.

#### V2 Tool-Enabled 25-Task Benchmark (100 Live Sandbox Runs Across 4 Models)
Across 25 tasks in 5 engineering categories (`python_impl`, `bigquery_sql`, `repo_investigation`, `terminal_debugging`, `arch_infra_plan`) inside isolated `mkdtemp()` sandboxes with live `stream-json` verification:

| Model | Completed | Avg Score | Avg Tools | Mean Latency | Routed Specialty |
|-------|-----------|-----------|-----------|--------------|------------------|
| `gemini-3.8-flash-low` | **22/25** (88.0%) | **0.988** | 7.40 | 29.0s | `python_impl`, `terminal_debugging`, `arch_infra_plan` |
| `gemini-4-hydrogen-medium` | **22/25** (88.0%) | **0.988** | **4.76** | **28.2s** | `bigquery_sql`, `repo_investigation` |
| `gemini-4-hydrogen-high` | 21/25 (84.0%) | 0.933 | 5.32 | 34.9s | Escalation fallback |
| `claude-sonnet-4-6` | 20/25 (80.0%) | 0.967 | 7.56 | 40.7s | Escalation fallback |

#### Live Out-of-Sample 5-Task Holdout Validation (Calibrated `routing_policy.json`)
Evaluated with zero overlap against calibration tasks (`tasks_v2_holdout.json`, 1 unseen task per category):

| Policy | Done | Score | Code/SQL/Test Valid | Avg Tools | P50 Latency | Mean Latency | Tokens (in/out) |
|--------|------|-------|---------------------|-----------|-------------|--------------|-----------------|
| `routed-policy` | **5/5** | **1.000** | **5/5** | **6.60** | 29.7s | 27.2s | 94,582 / 6,127 |

---

## Next-Phase Roadmap: Controlled Experiments

The toolkit is designed to support three independent empirical experiments on top of the current harness:

1. **Experiment 1 — Model Intelligence:** Expand task suites per domain to measure per-category accuracy, tool efficiency, and failure modes across new model releases (`--from-report ... --calibrate-policy` with automated policy history archiving).
2. **Experiment 2 — Prompt Intelligence:** Quantify how prompt framing, project instructions (`GEMINI.md`), and promoted learned rules (`mined_rules.md`) alter task completion rate, wall-clock latency, and token consumption on the exact same base model.
3. **Experiment 3 — Cost and Quota Intelligence:** Evaluate cost-normalized routing thresholds (`max_wall_ms`, `max_tool_calls`, `max_tokens`) to find the optimal quality-per-token and quota-preserving fallback policy across multi-step workloads.

---

## Security & License

- Read [SECURITY.md](SECURITY.md) before enabling `PreToolUse` hooks or automated benchmarks.
- Licensed under the [MIT License](LICENSE).
