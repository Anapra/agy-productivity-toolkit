# AGY Engineering Productivity Toolkit

*An AI workflow that observes, learns, improves, and executes—with a human in control.*

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-06b6d4?style=flat-square&logo=python&logoColor=white)](#08--quickstart--90-second-demo)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-0%20(Stdlib%20Only)-2dd4bf?style=flat-square)](#05--what-makes-it-different)
[![CI](https://github.com/Anapra/agy-productivity-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/Anapra/agy-productivity-toolkit/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-30363d?style=flat-square)](LICENSE)
[![Built for Antigravity](https://img.shields.io/badge/Agent%20Runtime-Antigravity%20(agy)-161b22?style=flat-square)](#03--how-my-system-works)

> **From AI-assisted coding to an AI engineering workflow:**
> *"I built an AI engineering workflow that learns from my work, removes repetitive friction, and improves how AI executes tasks—while keeping me in control."*

<p align="center">
  <img src="docs/assets/feedback-loop.svg" alt="Observe -> Learn -> Approve -> Improve Closed Feedback Loop" width="960" />
</p>

- **Zero Context Drift & Strict Isolation:** Persists workspace context safely across sessions while quarantining sensitive directories (`AGY_PRIVATE_DIR`) from sibling projects and shell commands.
- **Human-Governed Learning (No Silent Self-Modification):** Mined corrections and telemetry-detected friction wait in staging until an engineer explicitly runs `--promote`, `--reject`, or `--retire`.
- **Empirically Calibrated Multi-Model Execution:** Routes tasks by engineering category (`python_impl`, `bigquery_sql`, `repo_investigation`, `terminal_debugging`, `arch_infra_plan`) with clean-workspace fallback escalation (`5/5` live holdout validation on the Nov 27 baseline, `1.000` score).
- **See It Live:** Run the self-contained **[90-Second Terminal Demo](#08--quickstart--90-second-demo)** (`bash examples/run_demo.sh`).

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
  <img src="docs/assets/evidence-card.svg" alt="Empirical Evidence Scorecard: 47.3% Friction Baseline, 100 V2 Benchmark Runs, 5/5 Holdout Validation, 66/66 Tests" width="960" />
</p>

### Framework Metrics Snapshot
- **13** active workspaces audited (`learning_quality_report.py`)
- **10** local CLI models discovered and synced (`capability_cache.json`)
- **46/46 -> 74/74** passing unit tests (expanded from efficiency-advisor milestone coverage to model routing, fail-closed diff/validator verification, 15-task holdout suite, sanitized env/isolation, and clean-wheel venv packaging)
- **4** active promoted behavioral rules in the root workspace (`R-002` through `R-005`)

### Benchmark Progression (Text Pilot -> 100-Run Tool Matrix -> Out-of-Sample Holdout)

#### Initial 5-Task Text-Only Pilot (`AvgTools = 0.00`)
An initial 5-task prompt-only baseline (`benchmarks/tasks.json`) showed why workspace fixtures are essential: `AvgTools` was **`0.00`** across all 4 models (`gemini-4-hydrogen-medium`: `4/5`, `gemini-3.8-flash-low`: `3/5`, `gemini-4-hydrogen-high`: `3/5`, `claude-sonnet-4-6`: `2/5` / `35.4s` mean), measuring standalone text generation instead of file exploration, editing, and test verification.

#### V2 Tool-Enabled 25-Task Benchmark (100 Live Disposable-Workspace Runs + Out-of-Sample Holdout)
Evaluated across 25 tool-requiring tasks in 5 engineering categories (`python_impl`, `bigquery_sql`, `repo_investigation`, `terminal_debugging`, `arch_infra_plan`) inside isolated disposable `tempfile.mkdtemp()` workspaces (`AGY_DISABLE_HOOKS=1` + sanitized subprocess env + optional `--isolation agy-sandbox|unshare-net`) with Antigravity `stream-json` verification, followed by live `routed-policy` validation on the Nov 27 5-task holdout baseline (`benchmarks/tasks_v2_holdout.json`, now expanded to 15 disjoint tasks for regression testing):

| Model | Overall (25 Tasks) | Avg Score | Avg Tools | Mean Latency | Routed Primary Categories |
|-------|--------------------|-----------|-----------|--------------|---------------------------|
| `gemini-3.8-flash-low` | **22/25** (88.0%) | **0.988** | 7.40 | 29.0s | `python_impl`, `terminal_debugging`, `arch_infra_plan` |
| `gemini-4-hydrogen-medium` | **22/25** (88.0%) | **0.988** | **4.76** | **28.2s** | `bigquery_sql`, `repo_investigation` |
| `gemini-4-hydrogen-high` | 21/25 (84.0%) | 0.933 | 5.32 | 34.9s | Escalation fallback (saved `arch_infra_plan` holdout) |
| `claude-sonnet-4-6` | 20/25 (80.0%) | 0.967 | 7.56 | 40.7s | Fallback 1 (`terminal_debugging`, `arch_infra_plan`) |

##### Category-by-Category Comparison (25 Rows Across 5 Categories × 4 Models + Routed Holdout)

*(Winning **Primary** and **Fallback 1** selections from calibrated `routing_policy.json` are highlighted in bold.)*

| Category | Model / Policy | Role | Done | Avg Score | Avg Tools | Mean Latency | Tokens (in / out) |
|----------|----------------|------|------|-----------|-----------|--------------|-------------------|
| `python_impl` | **`gemini-3.8-flash-low`** | **Primary** | **5/5 (100%)** | **1.000** | 8.00 | **29.1s** | 100,259 / 5,456 |
| `python_impl` | **`gemini-4-hydrogen-medium`** | **Fallback 1** | **5/5 (100%)** | **1.000** | **4.00** | 29.9s | 87,570 / 10,375 |
| `python_impl` | `gemini-4-hydrogen-high` | Fallback 2 | 5/5 (100%) | 1.000 | 4.20 | 37.1s | 94,493 / 14,576 |
| `python_impl` | `claude-sonnet-4-6` | Fallback 3 | 5/5 (100%) | 1.000 | 7.60 | 38.1s | 39,272 / 7,382 |
| `python_impl` | `routed-policy` *(holdout -> flash-low)* | Validated | **1/1 (100%)** | **1.000** | 9.00 | 30.9s | 22,292 / 1,045 |
| `bigquery_sql` | **`gemini-4-hydrogen-medium`** | **Primary** | **5/5 (100%)** | **1.000** | **3.60** | 29.6s | 80,606 / 8,269 |
| `bigquery_sql` | **`gemini-4-hydrogen-high`** | **Fallback 1** | **4/5 (80%)** | **0.978** | 5.40 | 44.8s | 110,196 / 16,011 |
| `bigquery_sql` | `gemini-3.8-flash-low` | Fallback 2 | 3/5 (60%) | 0.958 | 5.00 | **26.7s** | 90,009 / 3,422 |
| `bigquery_sql` | `claude-sonnet-4-6` | Fallback 3 | 2/5 (40%) | 0.877 | 5.00 | 33.2s | 34,181 / 6,520 |
| `bigquery_sql` | `routed-policy` *(holdout -> hydrogen-med)* | Validated | **1/1 (100%)** | **1.000** | **3.00** | **23.4s** | 15,995 / 1,475 |
| `repo_investigation` | **`gemini-4-hydrogen-medium`** | **Primary** | **5/5 (100%)** | **1.000** | **5.60** | **23.3s** | 78,974 / 6,771 |
| `repo_investigation` | **`gemini-4-hydrogen-high`** | **Fallback 1** | **5/5 (100%)** | **1.000** | 6.20 | 27.1s | 84,256 / 8,749 |
| `repo_investigation` | `gemini-3.8-flash-low` | Fallback 2 | 5/5 (100%) | 1.000 | 5.80 | 31.3s | 87,828 / 4,270 |
| `repo_investigation` | `claude-sonnet-4-6` | Fallback 3 | 4/5 (80%) | 0.980 | 10.00 | 56.3s | 47,690 / 12,319 |
| `repo_investigation` | `routed-policy` *(holdout -> hydrogen-med)* | Validated | **1/1 (100%)** | **1.000** | **5.00** | **22.4s** | 16,267 / 808 |
| `terminal_debugging` | **`gemini-3.8-flash-low`** | **Primary** | **5/5 (100%)** | **1.000** | 11.20 | 33.2s | 125,157 / 5,699 |
| `terminal_debugging` | **`claude-sonnet-4-6`** | **Fallback 1** | **5/5 (100%)** | **1.000** | 9.20 | 42.1s | 43,947 / 8,219 |
| `terminal_debugging` | `gemini-4-hydrogen-medium` | Fallback 2 | 4/5 (80%) | 0.971 | **5.60** | **28.6s** | 93,699 / 6,621 |
| `terminal_debugging` | `gemini-4-hydrogen-high` | Fallback 3 | 4/5 (80%) | 0.971 | 6.00 | 34.0s | 97,808 / 8,622 |
| `terminal_debugging` | `routed-policy` *(holdout -> flash-low)* | Validated | **1/1 (100%)** | **1.000** | 10.00 | **29.8s** | 21,815 / 1,172 |
| `arch_infra_plan` | **`gemini-3.8-flash-low`** | **Primary** | **4/5 (80%)** | **0.982** | 7.00 | **24.9s** | 89,321 / 3,624 |
| `arch_infra_plan` | **`claude-sonnet-4-6`** | **Fallback 1** | **4/5 (80%)** | 0.980 | 6.00 | 33.5s | 34,414 / 7,218 |
| `arch_infra_plan` | `gemini-4-hydrogen-medium` | Fallback 2 | 3/5 (60%) | 0.966 | 5.00 | 29.7s | 77,469 / 9,198 |
| `arch_infra_plan` | `gemini-4-hydrogen-high` | Fallback 3 | 3/5 (60%) | 0.716 | **4.80** | 31.5s | 80,551 / 13,521 |
| `arch_infra_plan` | `routed-policy` *(holdout -> hydrogen-high)* | Validated | **1/1 (100%)** | **1.000** | 6.00 | 29.7s | 18,213 / 1,627 |

##### Six Empirical Findings from V2 & Holdout Evaluations
1. **No single model dominates every engineering workflow:** `gemini-3.8-flash-low` and `gemini-4-hydrogen-medium` tie overall at `22/25 (88.0%)` / `0.988`, yet `gemini-3.8-flash-low` leads on `python_impl`, `terminal_debugging` (`5/5`), and `arch_infra_plan` (`4/5`) while dropping to `3/5` on `bigquery_sql`.
2. **`gemini-4-hydrogen-medium` leads on structured SQL and read-only exploration with the lowest tool churn:** It is the only model achieving `5/5 (100%)` on `bigquery_sql` (`3.60` avg tools) and completes `repo_investigation` at `5/5` in the fastest mean latency (`23.3s`, `5.60` tools).
3. **Quality-first calibration prevents speed from masking lower reliability:** Ranking qualifying models (`>= 80%` completion, `>= 0.85` score) by completion rate and assertion score before latency chooses `gemini-3.8-flash-low` (`5/5`, `33.2s`) over faster `gemini-4-hydrogen-medium` (`4/5`, `28.6s`) on `terminal_debugging`, paired with `claude-sonnet-4-6` (`5/5`) as `Fallback 1`.
4. **Larger reasoning tiers do not guarantee higher tool-use accuracy:** `gemini-4-hydrogen-high` (`21/25`, `0.933`) trails both `gemini-3.8-flash-low` and `gemini-4-hydrogen-medium` due to HCL/assertion misses in `arch_infra_plan` (`3/5`, `0.716`), while `claude-sonnet-4-6` (`20/25`) struggles primarily on `bigquery_sql` (`2/5`, `0.877`).
5. **Distinct latency vs. token/tool profiles justify task-level routing:** `claude-sonnet-4-6` sends the fewest input tokens (`34k–48k` per 5-task category vs. `77k–125k` for Gemini models) at higher wall-clock latency (`40.7s` overall; `56.3s` on `repo_investigation`), whereas `gemini-3.8-flash-low` produces compact outputs (`3.4k–5.7k` tokens) alongside higher step counts during debugging (`11.20` avg tools).
6. **Clean-workspace fallback escalation rescues failing out-of-sample tasks:** Across the unseen Nov 27 5-task holdout baseline, `routed-policy` achieved **5/5 (`100%`, `1.000` avg score, `6.60` avg tools, `29.7s` P50, `94,582 / 6,127` tokens)**; when `gemini-3.8-flash-low` failed assertions on `holdout_arch_infra_vpcsc_tf` (`0.3077`), `model_router.run_with_fallback()` cleanly discarded the temp workspace and escalated through `claude-sonnet-4-6` (`0.9231`) and `gemini-4-hydrogen-medium` (`0.9231`) to `gemini-4-hydrogen-high` (`1.000` in `29.7s`).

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
5. **Model Intelligence (`eval_models.py`, `model_router.py`, `agy_routed.py`):** Disposable `mkdtemp()` workspaces, `AGY_DISABLE_HOOKS=1` hook suppression, sanitized subprocess env, optional `--isolation agy-sandbox|unshare-net`, `auto_approve_command` verified read-only shell exploration, quality-first calibration with policy archiving, and headless/interactive routing.

### Module Reference & Security

| # | Capability | Module(s) | Key Mechanism |
|---|------------|-----------|---------------|
| 1 | Config & path isolation | `config.py` | Env-overridable workspace, private dir & CLI home resolution |
| 2 | Hook lifecycle & context | `universal_session_start.py` | Bounded startup scan, native vs fallback delivery, route line |
| 3 | Command security & gating | `auto_approve_command.py` | Deny-first guard, `shlex` pipeline parsing, `AGY_PRIVATE_DIR` quarantine |
| 4 | Incremental transcript mining | `miner_core.py`, `universal_stop_miner.py` | Byte-offset JSONL cursor, torn-line guard, `1.5s` soft latency budget |
| 5 | Tuned ruleset evaluation | `eval_miner.py`, `build_miner_corpus.py` | Stratified corpus, secret hard-fail, IPW recall weighting |
| 6 | Human rule governance | `promote_candidate.py`, `rule_registry.py` | Atomic promote/reject/retire, Jaccard overlap & token budget caps |
| 7 | Zero-PII hook telemetry | `hook_telemetry.py`, `hook_latency_report.py` | Whitelisted scalar fields, `0600` rotation, P50/P95 budget checks |
| 8 | Learning & efficiency audit | `learning_quality_report.py`, `efficiency_advisor.py` | Delivery gaps, repeat-correction rate, capability-gated friction tips |
| 9 | Model evaluation & routing | `eval_models.py`, `model_router.py`, `agy_routed.py` | Isolated `mkdtemp()` workspaces, `stream-json` metrics, fallback routing |

For full threat model details, deny-list patterns, and known guard boundaries, see [SECURITY.md](SECURITY.md).

### Repository Structure

```text
agy-productivity-toolkit/
├── README.md
├── SECURITY.md
├── LICENSE
├── pyproject.toml
├── agy_toolkit/          # 17 stdlib-only modules (config, hooks, mining, governance, routing, evals)
├── benchmarks/           # Sanitized 25-task V2 suite, 15-task holdout, fixture builders, calibrated policy
├── docs/
│   ├── DEMO_SCRIPT.md    # 90-second terminal recording storyboard
│   └── assets/           # feedback-loop.svg & evidence-card.svg
├── examples/             # hooks.json template, synthetic JSONL/MD/JSON samples, run_demo.sh
└── tests/                # 8 unittest suites (including clean-wheel venv verification)
```

---

## 08 — Quickstart & 90-Second Demo

### 1. Run Unit Tests & Offline Benchmarks

```bash
git clone https://github.com/Anapra/agy-productivity-toolkit.git
cd agy-productivity-toolkit

# Run all unit tests (Python 3.11+ stdlib only, zero pip dependencies)
python3 -m unittest discover -s tests -v

# Verify 25-task V2 and 15-task holdout suites offline
python3 -m agy_toolkit.eval_models --suite v2 --dry-run
python3 -m agy_toolkit.eval_models --suite holdout --dry-run
```

### 2. Run the Self-Contained 90-Second Demo

`examples/run_demo.sh` executes the real toolkit scripts end-to-end inside a disposable `/tmp/agy-demo.XXXXXX` directory (cleaned up automatically on exit):

```bash
bash examples/run_demo.sh
```

| Timestamp | Demo Beat | Real Command Executed |
|-----------|-----------|----------------------|
| `00–15s` | **Starting problem & guard** | `auto_approve_command.py` blocks chained/private commands while allowing safe reads |
| `15–30s` | **System observes** | `hook_latency_report.py` summarizes telemetry; `universal_stop_miner.py` stages a correction |
| `30–50s` | **Learns & human approves** | `promote_candidate.py --promote 1` writes `R-001`; `universal_session_start.py` reloads it |
| `50–70s` | **Intelligent routing** | `agy_routed.py --print-route` & `--print-model` pick category winners |
| `70–90s` | **Measured evidence** | `eval_models.py --tasks-file benchmarks/tasks_v2_holdout.json --dry-run` verifies all 15 holdout tasks |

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
1. **Experiment 1 — Model intelligence:** Which model performs best for each specialized engineering task category as new CLI models release (`--from-report ... --calibrate-policy` with automated policy archiving)?
2. **Experiment 2 — Prompt intelligence:** How much does structured workspace context (`GEMINI.md`, promoted `R-nnn` rules, concise framing) shift quality, latency, and token consumption on the exact same base model?
3. **Experiment 3 — Cost and quota intelligence:** Which model and fallback threshold policy delivers the best quality outcome inside a fixed token, latency, or quota budget?

---

Licensed under the [MIT License](LICENSE).
