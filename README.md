# AGY Engineering Productivity Toolkit

*An AI workflow that observes, learns, improves, and executes—with a human in control.*

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-06b6d4?style=flat-square&logo=python&logoColor=white)](#08--quickstart--90-second-demo)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-0%20(Stdlib%20Only)-2dd4bf?style=flat-square)](#05--what-makes-it-different)
[![CI](https://github.com/Anapra/agy-productivity-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/Anapra/agy-productivity-toolkit/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-30363d?style=flat-square)](LICENSE)
[![Built for Antigravity](https://img.shields.io/badge/Agent%20Runtime-Antigravity%20(agy)-161b22?style=flat-square)](#07--architecture--engineering-deep-dive)

![Observe Learn Approve Improve](docs/assets/hero-loop-card.svg)

![90-Second Terminal Demo](docs/assets/demo.gif)

*Real toolkit commands running end-to-end in an isolated workspace — replay locally with `bash examples/run_demo.sh`.*

---

## 02 — The Problem

Out-of-the-box AI coding assistants perform well on single-file edits, then break down across real multi-repository engineering work:

1. **Cold-start amnesia:** Every new terminal session starts from scratch, forcing you to repeat workspace conventions, SQL/IaC guardrails, and formatting expectations.
2. **Repeated mistakes:** Verbal corrections made in one conversation vanish when the window closes instead of becoming durable workspace memory.
3. **Constant permission fatigue:** Without safe command awareness, routine read-only checks get interrupted alongside risky commands—or developers over-approve blindly.
4. **One-size-fits-all model execution:** Sending every task to the same default model slows down debugging and code edits while under-delivering on specialized SQL or schema work.

---

## 03 — How It Works (5 Human Outcomes)

The toolkit turns day-to-day AI usage into an explicit closed loop—**[Observe → Learn → Approve → Improve](docs/assets/feedback-loop.svg)**—built around five practical outcomes:

| Outcome | What It Solves | How Your Day Changes |
|---------|----------------|----------------------|
| **1. Context that survives** | Cold-start re-prompting across 13+ project repositories | Project rules load automatically per workspace without polluting private folders |
| **2. Less workflow friction** | Repetitive approval prompts on harmless utilities & chained checks | Safe read-only inspections run cleanly; recurring friction patterns get surfaced |
| **3. Learns from corrections** | Verbal fixes lost whenever a chat session ends | Corrections are captured incrementally from transcripts with secrets scrubbed |
| **4. Human stays in control** | Uncontrolled agent self-editing or hidden rule drift | Proposed rules wait in staging until you explicitly approve, refine, or reject them |
| **5. Uses the right AI for the job** | Slower, costlier, or error-prone default model selection | Tasks route to the best category-fit model with automatic clean-workspace fallback |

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
- **Tool-Enabled Empirical Calibration (Zero Hype Routing):** Model preferences come from `150` isolated disposable-workspace runs across `6` complete models verified on actual disk mutations, AST/SQL/HCL validators, read-only shell audits, and terminal exit codes—not subjective prompt vibes.
- **Zero External Runtime Dependencies:** Built in **100% Python 3.11+ standard library** (`fcntl`, `sqlite3`, `shlex`, `ast`, `subprocess`, `unittest`) so there is no dependency bloat or supply-chain surface.

---

## 06 — Results & Evidence

<p align="center">
  <img src="docs/assets/evidence-card.svg" alt="Empirical Evidence Scorecard: 47.3% Friction Baseline, 150 V2 Benchmark Runs, 13/15 Live Holdout (9/15 Primary), 74/74 Tests" width="960" />
</p>

### Framework Metrics Snapshot
- **13** active workspaces audited (`learning_quality_report.py`)
- **10** local CLI models discovered and synced (`capability_cache.json`)
- **46/46 -> 74/74** passing unit tests (expanded from efficiency-advisor coverage to model routing, fail-closed diff/validator verification, **15-task expanded offline holdout suite**, sanitized env/isolation, and clean-wheel venv packaging)
- **4** active promoted behavioral rules in the root workspace (`R-002` through `R-005`)

### Five Key Empirical Findings

1. **No single model wins across all engineering tasks:** Across `150` V2 runs (`6` complete models), `gemini-4-hydrogen-low` (`0.989` score, `4.08` avg tools, `24.53s` P50, `24,231` out tokens), `gemini-3.8-flash-low`, and `gemini-4-hydrogen-medium` tie at `22/25 (88.0%)` yet swap category leads.
2. **SQL and repository/code tasks favor distinct routing choices:** `gemini-4-hydrogen-low` wins `python_impl` (`5/5`, `27.4s`) and `repo_investigation` (`5/5`, `21.3s`), `gemini-4-hydrogen-medium` stays the sole `5/5` winner on `bigquery_sql` (`3.60` avg tools), and `gemini-3.8-flash-low` leads `terminal_debugging` (`5/5`) and `arch_infra_plan` (`4/5`).
3. **Heavy reasoning tiers hurt latency and completion:** `gemini-4-hydrogen-xhigh` drops to `11/25 (44.0%)` (`0.766` score, `57.15s` P50, `178,686` out tokens) and `gemini-4-hydrogen-high` (`21/25`, `0.933`) trails all three lighter Gemini tiers.
4. **Re-calibration delivers `+50%` more primary wins on the live 15-task holdout (`--isolation agy-sandbox`):** Comparing the promoted `1.5.19` policy against the Nov 27 baseline head-to-head on 15 unseen tasks keeps `13/15` done (`0.988` score) while raising primary wins from `6/15` to **`9/15`**, cutting avg tools (`4.33` → `3.67`), P50 latency (`33.39s` → `26.42s`, `-20.9%`), and output tokens (`23,432` → `14,775`, `-36.9%`).
5. **Tool-enabled evaluation gives more meaningful evidence than text-only tests:** The early 5-task prompt-only pilot showed `AvgTools = 0.00` across all 4 models, measuring standalone text rather than file reads, edits, and real test runs.

<details>
<summary><strong>Category Winners &amp; Live 15-Task Holdout Summary</strong> (click to expand compact table)</summary>

| Category | Promoted Primary (`1.5.19`) | Fallback 1 | Primary V2 Done | Live 15-Task Holdout (`1.5.19` vs. Nov 27 Baseline) |
|----------|-----------------------------|------------|-----------------|-----------------------------------------------------|
| `python_impl` | **`gemini-4-hydrogen-low`** | `gemini-3.8-flash-low` | `5/5 (100%)` | **`3/3` Primary** (`27.9s` mean) vs. `0/3` Primary (`3/3` rescued) |
| `bigquery_sql` | **`gemini-4-hydrogen-medium`** | `gemini-4-hydrogen-low` | `5/5 (100%)` | **`3/3` Primary** (`29.4s` mean) vs. `3/3` Primary (`34.2s` mean) |
| `repo_investigation` | **`gemini-4-hydrogen-low`** | `gemini-4-hydrogen-medium` | `5/5 (100%)` | **`3/3` Primary** (`18.8s` mean) vs. `3/3` Primary (`22.3s` mean) |
| `terminal_debugging` | **`gemini-3.8-flash-low`** | `gemini-4-hydrogen-low` | `5/5 (100%)` | `3/3` Done (rescued by `hydrogen-low`, `34.6s`) vs. `3/3` Done (rescued by `hydrogen-med`, `39.2s`) |
| `arch_infra_plan` | **`gemini-3.8-flash-low`** | `claude-sonnet-4-6` | `4/5 (80%)` | `1/3` Done (rescued by `hydrogen-low`, `21.7s`) vs. `1/3` Done (`35.4s`) |

</details>

> 📊 **Full Data & Methodology:** See **[docs/BENCHMARKS.md](docs/BENCHMARKS.md)** for the complete 30-row category-by-category V2 matrix (`150` live runs across `6` complete models), early text-only pilot (`AvgTools = 0.00`), 6 detailed findings, and the live 15-task out-of-sample holdout head-to-head (`9/15` primary, `13/15` done, `0.988` score, `3.67` avg tools, `26.42s` P50, `14,775` out tokens).

---

## 07 — Architecture & Engineering Deep Dive

<p align="center">
  <img src="docs/assets/feedback-loop.svg" alt="Observe -> Learn -> Approve -> Improve Technical Architecture" width="960" />
</p>

### Origin Story
This framework began as a personal productivity project after starting on Gemini CLI (as a Gemini Pro user) and migrating to Antigravity (`agy`) inside the Google/GCP ecosystem. Solving repeated cold-start context loss, verbal correction fatigue, and shell-approval bottlenecks grew organically into:
`Personal productivity problem -> automation -> telemetry -> learning -> human governance -> model evaluation`.

### Five Technical Pillars
1. **Workspace Intelligence (`universal_session_start.py`, `rule_registry.py`):** Canonicalizes `file://` URIs, detects native `GEMINI.md` includes vs. `trigger: always_on` frontmatter to prevent double injection, and quarantines `AGY_PRIVATE_DIR`.
2. **Continuous Learning Pipeline (`miner_core.py`, `universal_stop_miner.py`, `eval_miner.py`):** Byte-offset JSONL tailing with torn-line recovery, `1.5s` latency budgets, secret redaction, and corpus-calibrated regex detectors.
3. **Human-Supervised Memory (`promote_candidate.py`):** POSIX `fcntl` locked atomic updates across `candidates.jsonl`, `mined_rules.md`, and `retired_rules.md` with Jaccard overlap checks and token caps.
4. **Efficiency & Observability (`hook_telemetry.py`, `hook_latency_report.py`, `efficiency_advisor.py`, `learning_quality_report.py`):** Zero-PII scalar event logs (`0600` atomic rotation), P50/P95 budget audits, capability-gated friction tips, and post-promotion repeat-correction tracking.
5. **Model Intelligence (`eval_models.py`, `model_router.py`, `agy_routed.py`):** Disposable `mkdtemp()` workspaces, `AGY_DISABLE_HOOKS=1` hook suppression, sanitized subprocess env, optional `--isolation agy-sandbox|unshare-net`, `auto_approve_command` verified read-only shell exploration, quality-first calibration with `report_sha256` provenance, and headless/interactive routing.

### Outcome Verification Integrity

The Stop hook does not treat a successful command, a passing-test count, or static test source as proof of the requested behavior. Behavioral completion requires an explicitly approved expected-behavior oracle bound to the criterion, plus runtime evidence linking the exact target invocation to a passing return-value assertion, supported side effect, or expected exception in the original, opt-in instrumented pytest invocation (`agy_toolkit.pytest_evidence_plugin`). PostToolUse binds that report to the host tool call and session. The verifier requires complete implementation/test file fingerprint sets, and the ledger and Outcome Store bind their aggregate fingerprints to the persisted evidence and reject replayed events. Ambiguous or unsupported analyses fail closed. Bug-fix discrimination additionally requires a matching original-run assertion failure against a different implementation while the oracle, criterion, and tests remain unchanged.

This is a cooperative same-user runtime trust model, not an isolation boundary or cryptographic attestation. Agent- or workspace-authored tests are not independent authorities: AGY may use their narrowly correlated outcomes against a user-/project-approved oracle for routine completion, but the test process runs with the user's OS privileges. A malicious same-user process can forge local reports or state, alter files, or access available credentials; this design does not defend against that threat or make security-sensitive testing trustworthy by itself. Use an independently controlled, isolated runner and/or human review when adversarial code is in scope. Runtime instrumentation currently supports Python pytest workspaces; unsupported or uninstrumented verification remains unresolved and cannot authorize behavioral completion.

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
│   ├── BENCHMARKS.md     # Full 30-row benchmark matrix, methodology & 15-task holdout comparison
│   ├── DEMO_SCRIPT.md    # 90-second terminal recording storyboard
│   └── assets/           # hero-loop-card.svg, demo.gif, feedback-loop.svg, evidence-card.svg & terminal-demo.svg
├── examples/             # hooks.json template, synthetic samples, run_demo.sh & render_demo_gif.py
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
| `50–70s` | **Intelligent routing** `[VERIFIED LIVE EVIDENCE]` | `agy_routed.py --print-route` & `--print-model` display the `1.5.19` calibrated category winners |
| `70–90s` | **Measured evidence** `[DEMO — SYNTHETIC WORKSPACE]` | `eval_models.py --suite holdout --dry-run` verifies the **15-task holdout suite** (`15/15` dry-run), backing the live `--isolation agy-sandbox` head-to-head (`13/15` done, `9/15` primary, `26.42s` P50) |

See [docs/DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) for the narration script synced to each beat.

### 3. Configure Live Lifecycle Hooks

Safely register all required lifecycle hooks — including `PostToolUse` evidence capture (`python3 -m agy_toolkit.post_tool_use` with `"matcher": ""`) — without overwriting existing custom hooks:

```bash
# Preview merge safely first (writes nothing):
python3 -m agy_toolkit.rule_registry --install-hooks ~/.gemini/config/hooks.json --dry-run

# Apply non-destructive merge (creates ~/.gemini/config/hooks.json.bak if modified):
python3 -m agy_toolkit.rule_registry --install-hooks ~/.gemini/config/hooks.json
```

Or copy [examples/hooks.json](examples/hooks.json) into `~/.gemini/config/hooks.json` (or workspace `.agents/hooks.json`), updating `/path/to/agy-productivity-toolkit` for script-path entries while keeping `PostToolUse` registered via `python3 -m agy_toolkit.post_tool_use` (`"matcher": ""`), and set optional overrides:

```bash
export AGY_WORKSPACE_ROOT="$HOME"
export AGY_PRIVATE_DIR="$HOME/private-workspace"
export AGY_CLI_HOME="$HOME/.gemini/antigravity-cli"
export AGY_ROUTING_POLICY_PATH="$(pwd)/benchmarks/routing_policy.json"
```

#### Verify `PostToolUse` Fires in Live Sessions
1. Confirm registration in one command: `bash scripts/agy-status` (`PostToolUse` should show `REGISTERED_UNVERIFIED` before the first tool run and `OBSERVED` afterward).
2. Trigger a tool call in an active session (`write_file`, `edit_file`, or an approved `run_command`), then check `~/.gemini/antigravity-cli/telemetry/hooks.jsonl` for `"hook":"PostToolUse"` entries and verify secret-redacted capture records exist under `$AGY_SUPERVISOR_STATE_DIR` (or `~/.local/share/agy-toolkit/supervisor/<ws_hash>/post_tool_events_<session>.jsonl`).
3. **PostToolUse limitations:** Headless `--print --mode accept-edits` sessions auto-deny unsandboxed `run_command` calls before execution, so `PostToolUse` fires for `write_file`/`edit_file` but only fires for `run_command` when command execution is permitted. MCP `PostToolUse` capture depends on host payload exposure and remains `UNVERIFIED` until exercised against an attached MCP server.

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

## `v2.0.0` Release Highlights

- **Phase 1 — Canonical Venv Runtime & Externalized State:**
  - Single-source non-editable venv deployment (`~/.local/share/agy-toolkit/venv`) with canonical `-m agy_toolkit.*` allowlisting.
  - Externalized runtime state (`routing_policy.json`, `history/`, `agy_toolkit.json` non-interactive `private_dir` persistence).
  - Fixed `empty_response` escalation precedence in `model_router.py` (`+68.6s` eliminated on `holdout_arch_infra_iam_wif_design`), reaching `15/15` primary completion at `436.1s` (`-36.5%` wall time and `-44.6%` weekly quota vs. `--native`).
- **Phase 2 — Zero-LLM `env_memory` Failure-to-Procedure Pipeline:**
  - Transcript-based multi-tool pairing with strict noise, TDD, secret, and private-workspace filtering (`901.9 ms` across 94 sessions, `0` private leaks, `4` strict environment-trap classes, `10` high-signal candidate drafts).
  - `>=2` session + verified recovery threshold, human `--promote --rule` governance, and `pre_promotion_hits` vs. `post_promotion_hits` tracking.

---

Licensed under the [MIT License](LICENSE).
