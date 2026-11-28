# AGY Engineering Productivity Toolkit

*An AI workflow that observes, learns, improves, and executes—with a human in control.*

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-06b6d4?style=flat-square&logo=python&logoColor=white)](#08--quickstart--90-second-demo)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-0%20(Stdlib%20Only)-2dd4bf?style=flat-square)](#05--what-makes-it-different)
[![CI](https://github.com/Anapra/agy-productivity-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/Anapra/agy-productivity-toolkit/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-30363d?style=flat-square)](LICENSE)
[![Built for Antigravity](https://img.shields.io/badge/Agent%20Runtime-Antigravity%20(agy)-161b22?style=flat-square)](#03--how-my-system-works)

> *"AI shouldn't need to be managed every session. It should remember what matters, recognize its own workflow friction, learn from corrections, and execute more intelligently next time."*

<p align="center">
  <img src="docs/assets/feedback-loop.svg" alt="Observe -> Learn -> Approve -> Improve Closed Feedback Loop" width="960" /><br />
  <sub><strong>OBSERVE → LEARN → APPROVE → IMPROVE</strong> — A continuous improvement loop for personal AI-assisted engineering</sub>
</p>

### 🚀 See It Run in 90 Seconds
Run the self-contained **[90-Second Terminal Demo](#08--quickstart--90-second-demo)** (`bash examples/run_demo.sh`) inside an isolated disposable workspace, or preview the governed promotion and category routing flow below:

<p align="center">
  <img src="docs/assets/terminal-demo.svg" alt="AGY Toolkit Terminal Demo Preview: promote_candidate --list to --promote to agy_routed --print-route" width="960" />
</p>

---

## 02 — The Problem

Out-of-the-box AI coding assistants perform well in single-file snippets, then break down across real multi-repository workflows:

1. **Cold-start amnesia:** Every new terminal session starts from scratch, forcing engineers to repeat workspace conventions, SQL/IaC guardrails, and formatting expectations.
2. **Repeated mistakes:** Verbal corrections during one conversation disappear when the session closes instead of hardening into durable project memory.
3. **Constant permission fatigue:** Without granular shell validation, safe read-only checks get interrupted alongside dangerous commands—or developers over-grant permissions blindly.
4. **One-size-fits-all model execution:** Sending every task to the heaviest reasoning model slows routine coding and debugging, while fast models underperform on specialized SQL or schema work unless routed intentionally.

---

## 03 — How My System Works (`Observe -> Learn -> Approve -> Improve`)

The toolkit closes the loop across four tightly governed stages:

1. **Observe (`SessionStart` + `PreToolUse`):** Loads workspace-scoped context and enforces fail-closed command safety while recording zero-PII latency and permission-friction telemetry.
2. **Learn (`Stop` + `efficiency_advisor`):** Incrementally scans new transcript bytes (under a `1.5s` latency budget), scrubs secrets, and surfaces recurring shell/tool inefficiencies.
3. **Approve (`promote_candidate`):** Stages findings in `.agents/staging/candidates.jsonl` so a human engineer reviews provenance and promotes, rejects, or retires rules explicitly.
4. **Improve (`mined_rules.md` + `agy_routed`):** Approved rules load automatically in future sessions while calibrated model routing assigns each task to the strongest category-fit model with fallback recovery.

### 5 Human-Centered Capabilities

| Capability | What It Solves | Outcome |
|------------|----------------|---------|
| **1. Context that survives** | Cold-start re-prompting across 13+ project repositories | Workspace-scoped rules load automatically without polluting private sessions |
| **2. Less workflow friction** | Repetitive approval prompts on harmless utilities & chained checks | Read-only inspections auto-approve safely; recurring friction patterns get flagged |
| **3. Learns from corrections** | Verbal fixes lost when chat windows close | Incremental byte-offset mining extracts durable rules directly from transcripts |
| **4. Human stays in control** | Uncontrolled agent self-editing or hidden rule drift | Nothing reaches `.agents/rules/mined_rules.md` without explicit human promotion |
| **5. Uses the right AI for the job** | Slower, costlier, or error-prone default model selection | Calibrated task routing picks category winners with isolated fallback escalation |

---

## 04 — Real-World Case Study: From Observed Friction to Changed Behavior

Rather than guessing how the workflow slowed down day-to-day work, the toolkit instrumented live `PreToolUse` shell evaluations to measure, diagnose, and fix real friction:

| Phase | Observed System Behavior & Evidence |
|-------|-------------------------------------|
| **1. Problem (Measured Baseline)** | Across **110 live `PreToolUse` command evaluations**, **47.3%** (**52/110** checks) triggered user confirmation prompts (`default_ask` / `deny_shell_meta` friction)—largely from chained utilities (`&&`, `;`) and ad-hoc `python3 -c` one-liners. |
| **2. Detection (Automated Advisory)** | `efficiency_advisor.py` correlated `hooks.jsonl` friction counts with workspace transcripts and staged actionable efficiency tips (`efficiency_prompt_friction_v1`, `efficiency_sequential_batch_v1`) capped at 1 tip per startup. |
| **3. Human Intervention (Governed Promotion)** | Reviewing the staged proposals with `promote_candidate.py` produced explicit, human-approved rules (`R-002` parallel fan-out across directories, `R-003` unchained single read-only commands, `R-005` native file tools over inline Python). |
| **4. Execution & Ongoing Measurement** | Future `SessionStart` hooks inject those promoted rules into active sessions so the agent avoids friction triggers up front. **Baseline vs. ongoing tracking:** the `47.3%` (`52/110`) figure is the measured pre-intervention baseline; `hooks.jsonl` continues accumulating post-promotion `PreToolUse` telemetry to measure long-term friction reduction across subsequent sessions. |

---

## 05 — What Makes It Different

- **Human-Supervised Continuous Improvement:** Unlike autonomous self-modifying agents, this framework separates *detection* (`Stop` / `efficiency_advisor`) from *commitment* (`promote_candidate.py`). Every rule retains conversation provenance, timestamp, and non-reusable `R-nnn` IDs (`retired_rules.md`).
- **True Multi-Workspace Quarantine:** Sensitive directories configured via `AGY_PRIVATE_DIR` cannot leak candidates into root briefings, cannot be read by sibling workspace shell calls, and are excluded from benchmark corpus mining.
- **Tool-Enabled Empirical Calibration (Zero Hype Routing):** Model preferences come from `100` isolated disposable-workspace runs verified on actual disk mutations, AST/SQL/HCL validators, read-only shell audits, and terminal exit codes—not subjective prompt vibes.
- **Zero External Runtime Dependencies:** Built in **100% Python 3.11+ standard library** (`fcntl`, `sqlite3`, `shlex`, `ast`, `subprocess`, `unittest`) so there is no dependency bloat or supply-chain surface.

---

## 06 — Results & Evidence

<p align="center">
  <img src="docs/assets/evidence-card.svg" alt="Empirical Evidence Scorecard: 47.3% Friction Baseline, 100 V2 Benchmark Runs, 5/5 Live Holdout Validation, 74/74 Tests" width="960" />
</p>

### Framework Metrics Snapshot
- **13** active workspaces audited (`learning_quality_report.py`)
- **10** local CLI models discovered and synced (`capability_cache.json`)
- **46/46 -> 74/74** passing unit tests (expanded from efficiency-advisor coverage to model routing, fail-closed diff/validator verification, **15-task expanded offline holdout suite**, sanitized env/isolation, and clean-wheel venv packaging)
- **4** active promoted behavioral rules in the root workspace (`R-002` through `R-005`)

### Five Key Empirical Findings

1. **No single model wins across all engineering tasks:** `gemini-3.8-flash-low` and `gemini-4-hydrogen-medium` tie overall at `22/25 (88.0%)` / `0.988`, yet swap category leads depending on tool use vs. structured querying.
2. **SQL and repository exploration favor different routing choices than debugging and Python implementation:** `gemini-4-hydrogen-medium` dominates `bigquery_sql` (`5/5`, `3.60` avg tools) and `repo_investigation` (`5/5`, `23.3s` mean), while `gemini-3.8-flash-low` leads `python_impl` (`5/5`, `29.1s`) and `terminal_debugging` (`5/5`).
3. **Higher reasoning tiers aren't automatically better:** `gemini-4-hydrogen-high` (`21/25`, `0.933`) trails both lighter Gemini tiers due to HCL/assertion misses in `arch_infra_plan` (`3/5`), while `claude-sonnet-4-6` (`20/25`) struggles mostly on `bigquery_sql` (`2/5`).
4. **Fallback can recover failed tasks:** On the **live out-of-sample routing validation — 5 tasks**, `routed-policy` achieved **`5/5` completed (`1.000` assertion score, `6.60` avg tools, `29.7s` P50 latency)**—recovering `holdout_arch_infra_vpcsc_tf` across isolated retries (`Primary: 4/5`, `Rescued: 1/5`).
5. **Tool-enabled evaluation gives more meaningful evidence than text-only tests:** The early 5-task prompt-only pilot showed `AvgTools = 0.00` across all 4 models, measuring standalone text rather than file reads, edits, and real test runs.

<details>
<summary><strong>Category Winners & Holdout Summary</strong> (click to expand compact table)</summary>

| Category | Calibrated Primary | Fallback 1 | Primary V2 Done | Live Out-of-Sample Routing Validation (5 Tasks) |
|----------|--------------------|------------|-----------------|-------------------------------------------------|
| `python_impl` | **`gemini-3.8-flash-low`** | `gemini-4-hydrogen-medium` | `5/5 (100%)` | `1/1 (100%)` via `flash-low` (`30.9s`) |
| `bigquery_sql` | **`gemini-4-hydrogen-medium`** | `gemini-4-hydrogen-high` | `5/5 (100%)` | `1/1 (100%)` via `hydrogen-med` (`23.4s`) |
| `repo_investigation` | **`gemini-4-hydrogen-medium`** | `gemini-4-hydrogen-high` | `5/5 (100%)` | `1/1 (100%)` via `hydrogen-med` (`22.4s`) |
| `terminal_debugging` | **`gemini-3.8-flash-low`** | `claude-sonnet-4-6` | `5/5 (100%)` | `1/1 (100%)` via `flash-low` (`29.8s`) |
| `arch_infra_plan` | **`gemini-3.8-flash-low`** | `claude-sonnet-4-6` | `4/5 (80%)` | `1/1 (100%)` rescued by `hydrogen-high` (`29.7s`) |

</details>

> 📊 **Full Data & Methodology:** See **[docs/BENCHMARKS.md](docs/BENCHMARKS.md)** for the complete 25-row category-by-category V2 matrix (100 live runs), early text-only pilot (`AvgTools = 0.00`), 6 detailed findings, and both the **Live out-of-sample routing validation — 5 tasks** (`5/5`, `1.000`, `6.60` tools, `29.7s` P50) and the **Expanded offline holdout suite — 15 tasks** (`15/15` disjoint fixture suite).

---

## 07 — Architecture & Engineering Deep Dive

### Origin Story
This framework began as a personal productivity project after starting on Gemini CLI (as a Gemini Pro user) and migrating to Antigravity (`agy`) inside the Google/GCP ecosystem. Solving repeated cold-start context loss, verbal correction fatigue, and shell-approval bottlenecks grew organically into:
`Personal productivity problem -> automation -> telemetry -> learning -> human governance -> model evaluation`.

### Five Technical Pillars
1. **Workspace Intelligence (`universal_session_start.py`, `rule_registry.py`):** Canonicalizes `file://` URIs, detects native `GEMINI.md` includes vs. `trigger: always_on` frontmatter to prevent double injection, and quarantines `AGY_PRIVATE_DIR`.
2. **Continuous Learning Pipeline (`miner_core.py`, `universal_stop_miner.py`, `eval_miner.py`):** Byte-offset JSONL tailing with torn-line recovery, `1.5s` latency budgets, secret redaction, and corpus-calibrated regex detectors.
3. **Human-Supervised Memory (`promote_candidate.py`):** POSIX `fcntl` locked atomic updates across `candidates.jsonl`, `mined_rules.md`, and `retired_rules.md` with Jaccard overlap checks and token caps.
4. **Efficiency & Observability (`hook_telemetry.py`, `hook_latency_report.py`, `efficiency_advisor.py`, `learning_quality_report.py`):** Zero-PII scalar event logs (`0600` atomic rotation), P50/P95 budget audits, capability-gated friction tips, and post-promotion repeat-correction tracking.
5. **Model Intelligence (`eval_models.py`, `model_router.py`, `agy_routed.py`):** Disposable `mkdtemp()` workspaces, `AGY_DISABLE_HOOKS=1` hook suppression, sanitized subprocess env, optional `--isolation agy-sandbox|unshare-net`, `auto_approve_command` verified read-only shell exploration, quality-first calibration with `report_sha256` provenance, and headless/interactive routing.

### Module Reference & Security

| # | Capability | Module(s) | Key Mechanism |
|---|------------|-----------|---------------|
| 1 | Config & path isolation | `config.py` | Env-overridable workspace, private dir, CLI home & wheel resource paths |
| 2 | Hook lifecycle & context | `universal_session_start.py` | Bounded startup scan, native vs fallback delivery, route line |
| 3 | Command security & gating | `auto_approve_command.py` | Deny-first guard, `shlex` pipeline parsing, `AGY_PRIVATE_DIR` quarantine |
| 4 | Incremental transcript mining | `miner_core.py`, `universal_stop_miner.py` | Byte-offset JSONL cursor, torn-line guard, `1.5s` soft latency budget |
| 5 | Tuned ruleset evaluation | `eval_miner.py`, `build_miner_corpus.py` | Stratified corpus, secret hard-fail, IPW recall weighting |
| 6 | Human rule governance | `promote_candidate.py`, `rule_registry.py` | Atomic promote/reject/retire, Jaccard overlap & token budget caps |
| 7 | Zero-PII hook telemetry | `hook_telemetry.py`, `hook_latency_report.py` | Whitelisted scalar fields, `0600` rotation, P50/P95 budget checks |
| 8 | Learning & efficiency audit | `learning_quality_report.py`, `efficiency_advisor.py` | Delivery gaps, repeat-correction rate, unbenchmarked model tips |
| 9 | Model evaluation & routing | `eval_models.py`, `model_router.py`, `agy_routed.py` | Isolated `mkdtemp()` workspaces, 4-field outcomes, `--verify-cmd`, fallback routing |

For full threat model details, deny-list patterns, and known guard boundaries, see [SECURITY.md](SECURITY.md).

### Repository Structure

```text
agy-productivity-toolkit/
├── README.md
├── SECURITY.md
├── CITATION.cff
├── LICENSE
├── pyproject.toml
├── agy_toolkit/          # 17 stdlib-only modules (config, hooks, mining, governance, routing, evals)
├── benchmarks/           # Sanitized 25-task V2 suite, 15-task expanded holdout, fixtures, calibrated policy
├── docs/
│   ├── BENCHMARKS.md     # Full 25-row benchmark matrix, methodology & dual holdout details
│   ├── DEMO_SCRIPT.md    # 90-second terminal recording storyboard
│   └── assets/           # feedback-loop.svg, evidence-card.svg & terminal-demo.svg
├── examples/             # hooks.json template, synthetic JSONL/MD/JSON samples, run_demo.sh
└── tests/                # 8 unittest suites (74 passing tests incl. clean-wheel venv packaging)
```

---

## 08 — Quickstart & 90-Second Demo

### 1. Run Unit Tests & Offline Benchmarks

```bash
git clone https://github.com/Anapra/agy-productivity-toolkit.git
cd agy-productivity-toolkit

# Run all 74 unit tests (Python 3.11+ stdlib only, zero pip dependencies)
python3 -m unittest discover -s tests -v

# Verify 25-task V2 suite & Expanded offline holdout suite — 15 tasks
python3 -m agy_toolkit.eval_models --suite v2 --dry-run
python3 -m agy_toolkit.eval_models --suite holdout --dry-run
```

### 2. Run the Self-Contained 90-Second Demo

`examples/run_demo.sh` executes the real toolkit scripts end-to-end inside a disposable synthetic `/tmp/agy-demo.XXXXXX` directory (cleaned up automatically on exit) while clearly separating `[DEMO — SYNTHETIC WORKSPACE]` actions from `[VERIFIED LIVE EVIDENCE]`:

```bash
bash examples/run_demo.sh
```

| Timestamp | Demo Beat | What Runs Live on Screen |
|-----------|-----------|--------------------------|
| `00–15s` | **Starting problem & guard** `[DEMO — SYNTHETIC WORKSPACE]` | `auto_approve_command.py` blocks chained/private commands while allowing safe reads |
| `15–30s` | **System observes** `[DEMO — SYNTHETIC WORKSPACE]` | `hook_latency_report.py` summarizes telemetry; `universal_stop_miner.py` stages a correction |
| `30–50s` | **Learns & human approves** `[DEMO — SYNTHETIC WORKSPACE]` | `promote_candidate.py --list` displays the raw candidate, human review refines it, `--promote 1` writes `R-001`, and `universal_session_start.py` reloads it |
| `50–70s` | **Intelligent routing** `[VERIFIED LIVE EVIDENCE]` | `agy_routed.py --print-route` & `--print-model` display the Nov 27 calibrated category winners |
| `70–90s` | **Measured evidence** `[DEMO — SYNTHETIC WORKSPACE]` | `eval_models.py --suite holdout --dry-run` verifies the **Expanded offline holdout suite — 15 tasks** (`15/15`), contrasting with the **Live out-of-sample routing validation — 5 tasks** (`5/5`, `1.000`, `6.60` tools, `29.7s` P50) |

See [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) for the narration script synced to each beat.

### 3. Configure Live Lifecycle Hooks

Copy [examples/hooks.json](examples/hooks.json) to `~/.gemini/config/hooks.json` (updating `/path/to/agy-productivity-toolkit`) and set optional overrides:

```bash
export AGY_WORKSPACE_ROOT="$HOME"
export AGY_PRIVATE_DIR="$HOME/private-workspace"
export AGY_CLI_HOME="$HOME/.gemini/antigravity-cli"
export AGY_ROUTING_POLICY_PATH="$(pwd)/benchmarks/routing_policy.json"
```

---

## 09 — Limitations & Roadmap

### Honest Operational Boundaries
- **Hook scope:** `auto_approve_command.py` evaluates `PreToolUse` `run_command` tool calls initiated by the agent; it does not intercept manual interactive terminal commands typed directly by the user.
- **POSIX locking:** Atomic state updates use `fcntl.flock` (Linux, WSL2, macOS); native non-WSL Windows hosts would require an alternative lock wrapper.
- **Post-promotion friction delta:** The `47.3%` (`52/110`) baseline is empirically measured; post-promotion `hooks.jsonl` telemetry is continuously accumulating across live sessions rather than claimed as a final static reduction percentage here.

### Next-Phase Roadmap (Three Independent Experiments)
1. **Experiment 1 — Model intelligence:** Which model performs best for each specialized engineering task category as new CLI models release (`--from-report ... --calibrate-policy` with automated policy archiving and `report_sha256` provenance)?
2. **Experiment 2 — Prompt intelligence:** How much does structured workspace context (`GEMINI.md`, promoted `R-nnn` rules, concise framing) shift quality, latency, and token consumption on the exact same base model?
3. **Experiment 3 — Cost and quota intelligence:** Which model and fallback threshold policy delivers the best quality outcome inside a fixed token, latency, or quota budget?

---

Licensed under the [MIT License](LICENSE).
