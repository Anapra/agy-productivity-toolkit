# Empirical Benchmarks & Validation Architecture

This document details the complete benchmark methodology, early prompt-only baseline, 150-run V2 tool-enabled evaluation matrix across 6 complete models (`agy 1.5.19`), empirical findings, and the live 15-task out-of-sample holdout comparison behind [routing_policy.json](../benchmarks/routing_policy.json).

---

## 1. Benchmark Methodology & Isolation Guarantees

Every run in [`eval_models.py`](../agy_toolkit/eval_models.py) enforces strict workspace isolation, deterministic scoring, and reproducible policy calibration:

1. **Per-Attempt Disposable Workspaces (`tempfile.mkdtemp()`):** Each `(model, task)` attempt starts in a clean temporary directory seeded by [`benchmarks/fixtures.py`](../benchmarks/fixtures.py), snapshotted before execution, diffed after completion, and removed unconditionally in `finally`—ensuring failed partial edits from a primary model never pollute fallback attempts.
2. **Hook & Environment Isolation:** Runs set `AGY_DISABLE_HOOKS=1` inside `_build_sanitized_env()`, stripping arbitrary host environment variables and credentials unless explicitly forwarded with `--env-passthrough`. Optional `--isolation agy-sandbox|unshare-net|auto` records exact containment mode per attempt.
3. **Antigravity `stream-json` Tool Auditing:** Parses `step_update` and terminal `result` envelopes cleanly to deduplicate active/done events, classify tool usage (`read_search`, `edit_write`, `run_command`), credit read-only shell checks verified against [`auto_approve_command.py`](../agy_toolkit/auto_approve_command.py) on fail-closed clean workspace diffs, and track exact token usage.
4. **Deterministic Validators (Fail-Closed):** Enforces `VALID_VALIDATOR_TYPES` (`python_exec` unittest verification, `python_ast`, `sql` BigQuery CTE/paren rules, `hcl` Terraform brace/resource balance, and `text_constraints` word caps), returning `False` or raising `ValueError` on unknown validator types.
5. **Quality-First Calibration & Cryptographic Provenance:** [`model_router.py`](../agy_toolkit/model_router.py) ranks qualifying models (`>= 80%` completion, `>= 0.85` score) by completion rate and assertion score before latency/tokens, derives headroom budgets (`1.5x` P95 wall time/tokens), archives prior policies to `benchmarks/history/`, and stamps canonical `report_sha256` provenance in `routing_policy.json`.

---

## 2. Early 5-Task Text-Only Pilot (`AvgTools = 0.00`)

An initial 5-task prompt-only baseline ([`benchmarks/tasks.json`](../benchmarks/tasks.json)) demonstrated why isolated workspace fixtures are essential:

- **`AvgTools = 0.00`** across all 4 models—models generated text in isolation without reading real files, modifying code, or running verification commands.
- Pilot completion counts: `gemini-4-hydrogen-medium` (`4/5`), `gemini-3.8-flash-low` (`3/5`), `gemini-4-hydrogen-high` (`3/5`), and `claude-sonnet-4-6` (`2/5`, `35.4s` mean latency).

---

## 3. V2 Tool-Enabled 25-Task Benchmark (150 Live Runs Across 6 Models)

Evaluated across 25 tool-requiring tasks in 5 engineering categories (`python_impl`, `bigquery_sql`, `repo_investigation`, `terminal_debugging`, `arch_infra_plan`) inside disposable `mkdtemp()` workspaces across 6 complete 25/25 models (`agy 1.5.19`, 150 runs total):

### Overall Single-Model Summary (25 Tasks × 6 Complete Models = 150 Live Runs)

| Model | Overall (25 Tasks) | Avg Score | Avg Tools | P50 Latency | Mean Latency | Tokens (in / out) | Routed Primary Categories |
|-------|--------------------|-----------|-----------|-------------|--------------|-------------------|---------------------------|
| **`gemini-4-hydrogen-low`** | **22/25** (88.0%) | **0.989** | **4.08** | **24.53s** | **26.30s** | 432,742 / **24,231** | `default_route`, `python_impl`, `repo_investigation` |
| `gemini-3.8-flash-low` | **22/25** (88.0%) | 0.988 | 7.40 | 27.67s | 29.02s | 492,574 / 22,471 | `terminal_debugging`, `arch_infra_plan` |
| `gemini-4-hydrogen-medium` | **22/25** (88.0%) | 0.988 | 4.76 | 28.23s | 28.25s | 418,318 / 41,234 | `bigquery_sql` |
| `gemini-4-hydrogen-high` | 21/25 (84.0%) | 0.933 | 5.32 | 31.85s | 34.93s | 467,304 / 61,479 | Escalation fallback |
| `claude-sonnet-4-6` | 20/25 (80.0%) | 0.967 | 7.56 | 38.05s | 40.65s | **199,504** / 41,658 | Fallback 1 (`arch_infra_plan`), Fallback 2 (`terminal_debugging`) |
| `gemini-4-hydrogen-xhigh` | 11/25 (44.0%) | 0.766 | 7.28 | 57.15s | 66.33s | 565,010 / 178,686 | Last-resort escalation fallback |

### Full Category-by-Category Comparison (30 Rows Across 5 Categories × 6 Models + Live 15-Task Holdout)

*(Winning **Primary** and **Fallback 1** selections from calibrated [routing_policy.json](../benchmarks/routing_policy.json) are highlighted in bold.)*

| Category | Model / Policy | Role | Done | Avg Score | Avg Tools | Mean Latency | Tokens (in / out) |
|----------|----------------|------|------|-----------|-----------|--------------|-------------------|
| `python_impl` | **`gemini-4-hydrogen-low`** | **Primary** | **5/5 (100%)** | **1.000** | **4.00** | **27.4s** | 89,959 / 6,384 |
| `python_impl` | **`gemini-3.8-flash-low`** | **Fallback 1** | **5/5 (100%)** | **1.000** | 8.00 | 29.1s | 100,259 / **5,456** |
| `python_impl` | `gemini-4-hydrogen-medium` | Fallback 2 | 5/5 (100%) | 1.000 | **4.00** | 29.9s | 87,570 / 10,375 |
| `python_impl` | `gemini-4-hydrogen-high` | Fallback 3 | 5/5 (100%) | 1.000 | 4.20 | 37.1s | 94,493 / 14,576 |
| `python_impl` | `claude-sonnet-4-6` | Fallback 4 | 5/5 (100%) | 1.000 | 7.60 | 38.1s | **39,272** / 7,382 |
| `python_impl` | `gemini-4-hydrogen-xhigh` | Fallback 5 | 0/5 (0%) | 0.856 | 7.60 | 119.7s | 155,147 / 86,779 |
| `python_impl` | `routed-policy` *(15-task holdout -> hydrogen-low)* | Validated | **3/3 (100%)** | **1.000** | **4.00** | **27.9s** | 55,615 / 3,167 |
| `bigquery_sql` | **`gemini-4-hydrogen-medium`** | **Primary** | **5/5 (100%)** | **1.000** | 3.60 | 29.6s | 80,606 / 8,269 |
| `bigquery_sql` | **`gemini-4-hydrogen-low`** | **Fallback 1** | **4/5 (80%)** | **0.978** | **2.20** | **20.6s** | 79,807 / 4,885 |
| `bigquery_sql` | `gemini-4-hydrogen-high` | Fallback 2 | 4/5 (80%) | 0.978 | 5.40 | 44.8s | 110,196 / 16,011 |
| `bigquery_sql` | `gemini-3.8-flash-low` | Fallback 3 | 3/5 (60%) | 0.958 | 5.00 | 26.7s | 90,009 / **3,422** |
| `bigquery_sql` | `claude-sonnet-4-6` | Fallback 4 | 2/5 (40%) | 0.877 | 5.00 | 33.2s | **34,181** / 6,520 |
| `bigquery_sql` | `gemini-4-hydrogen-xhigh` | Fallback 5 | 2/5 (40%) | 0.619 | 7.00 | 68.2s | 124,389 / 37,036 |
| `bigquery_sql` | `routed-policy` *(15-task holdout -> hydrogen-med)* | Validated | **3/3 (100%)** | **1.000** | **3.67** | **29.4s** | 57,247 / 4,670 |
| `repo_investigation` | **`gemini-4-hydrogen-low`** | **Primary** | **5/5 (100%)** | **1.000** | 5.80 | **21.3s** | 78,534 / 4,326 |
| `repo_investigation` | **`gemini-4-hydrogen-medium`** | **Fallback 1** | **5/5 (100%)** | **1.000** | **5.60** | 23.3s | 78,974 / 6,771 |
| `repo_investigation` | `gemini-4-hydrogen-high` | Fallback 2 | 5/5 (100%) | 1.000 | 6.20 | 27.1s | 84,256 / 8,749 |
| `repo_investigation` | `gemini-3.8-flash-low` | Fallback 3 | 5/5 (100%) | 1.000 | 5.80 | 31.3s | 87,828 / **4,270** |
| `repo_investigation` | `gemini-4-hydrogen-xhigh` | Fallback 4 | 5/5 (100%) | 1.000 | 7.40 | 35.6s | 92,457 / 16,708 |
| `repo_investigation` | `claude-sonnet-4-6` | Fallback 5 | 4/5 (80%) | 0.980 | 10.00 | 56.3s | **47,690** / 12,319 |
| `repo_investigation` | `routed-policy` *(15-task holdout -> hydrogen-low)* | Validated | **3/3 (100%)** | **1.000** | **3.33** | **18.8s** | 45,875 / 1,778 |
| `terminal_debugging` | **`gemini-3.8-flash-low`** | **Primary** | **5/5 (100%)** | **1.000** | 11.20 | **33.2s** | 125,157 / 5,699 |
| `terminal_debugging` | **`gemini-4-hydrogen-low`** | **Fallback 1** | **5/5 (100%)** | **1.000** | **5.00** | 36.6s | 108,349 / **4,181** |
| `terminal_debugging` | `claude-sonnet-4-6` | Fallback 2 | 5/5 (100%) | 1.000 | 9.20 | 42.1s | **43,947** / 8,219 |
| `terminal_debugging` | `gemini-4-hydrogen-medium` | Fallback 3 | 4/5 (80%) | 0.971 | 5.60 | 28.6s | 93,699 / 6,621 |
| `terminal_debugging` | `gemini-4-hydrogen-high` | Fallback 4 | 4/5 (80%) | 0.971 | 6.00 | 34.0s | 97,808 / 8,622 |
| `terminal_debugging` | `gemini-4-hydrogen-xhigh` | Fallback 5 | 3/5 (60%) | 0.889 | 9.40 | 78.1s | 114,802 / 29,146 |
| `terminal_debugging` | `routed-policy` *(15-task holdout -> rescued by hydrogen-low)* | Validated | **3/3 (100%)** | **1.000** | **4.33** | **34.6s** | 57,956 / 2,837 |
| `arch_infra_plan` | **`gemini-3.8-flash-low`** | **Primary** | **4/5 (80%)** | **0.982** | 7.00 | **24.9s** | 89,321 / **3,624** |
| `arch_infra_plan` | **`claude-sonnet-4-6`** | **Fallback 1** | **4/5 (80%)** | 0.980 | 6.00 | 33.5s | **34,414** / 7,218 |
| `arch_infra_plan` | `gemini-4-hydrogen-low` | Fallback 2 | 3/5 (60%) | 0.966 | **3.40** | 25.6s | 76,093 / 4,455 |
| `arch_infra_plan` | `gemini-4-hydrogen-medium` | Fallback 3 | 3/5 (60%) | 0.966 | 5.00 | 29.7s | 77,469 / 9,198 |
| `arch_infra_plan` | `gemini-4-hydrogen-high` | Fallback 4 | 3/5 (60%) | 0.716 | 4.80 | 31.5s | 80,551 / 13,521 |
| `arch_infra_plan` | `gemini-4-hydrogen-xhigh` | Fallback 5 | 1/5 (20%) | 0.467 | 5.00 | 30.1s | 78,215 / 9,017 |
| `arch_infra_plan` | `routed-policy` *(15-task holdout -> rescued by hydrogen-low)* | Validated | 1/3 (33%) | 0.941 | **3.00** | **21.7s** | 47,252 / 2,323 |

### Six Detailed Empirical Findings

1. **No single model dominates every engineering workflow:** `gemini-4-hydrogen-low`, `gemini-3.8-flash-low`, and `gemini-4-hydrogen-medium` all tie at `22/25 (88.0%)` overall, yet `gemini-4-hydrogen-low` claims the overall lead (`0.989` score, `4.08` avg tools, `24.53s` P50, `24,231` out tokens) and wins `python_impl` and `repo_investigation`, while `gemini-4-hydrogen-medium` wins `bigquery_sql` and `gemini-3.8-flash-low` holds `terminal_debugging` and `arch_infra_plan`.
2. **`gemini-4-hydrogen-low` cuts latency and tool churn on code and repository tasks:** In V2, `gemini-4-hydrogen-low` completes `python_impl` in `27.4s` mean (`4.00` tools vs. `8.00` for `flash-low`) and `repo_investigation` in `21.3s` mean (`4,326` out tokens vs. `6,771` for `hydrogen-medium`).
3. **`gemini-4-hydrogen-medium` remains the only 100% `bigquery_sql` model:** It is the sole model achieving `5/5 (100%)` on `bigquery_sql` (`3.60` avg tools, `29.6s` mean), while `gemini-4-hydrogen-low` (`4/5`, `0.978`, `20.6s`) serves as `Fallback 1`.
4. **Heavy reasoning tiers hurt latency, token budgets, and HCL/execution completion:** `gemini-4-hydrogen-xhigh` drops to `11/25 (44.0%)` (`0.766` score, `57.15s` P50, `178,686` out tokens) due to timeouts and over-generation, and `gemini-4-hydrogen-high` (`21/25`, `0.933`) trails all three lighter Gemini tiers.
5. **Distinct latency vs. token/tool profiles justify task-level routing:** `claude-sonnet-4-6` sends the fewest input tokens (`199,504` across 25 tasks vs. `418k–565k` for Gemini models) at higher wall-clock latency (`40.65s` mean), whereas `gemini-4-hydrogen-low` delivers the fastest median turnaround (`24.53s` P50) with half the tool calls of `flash-low`.
6. **Clean-workspace fallback escalation rescues out-of-sample failures:** On the live 15-task holdout (`--isolation agy-sandbox`), `model_router.run_with_fallback()` cleanly discarded failing primary workspaces and recovered `4/15` tasks via `gemini-4-hydrogen-low` (`3/3` in `terminal_debugging` and `1/3` in `arch_infra_plan`).

---

## 4. Live 15-Task Out-of-Sample Holdout Comparison (`--isolation agy-sandbox`)

Both policies were evaluated live end-to-end on the disjoint 15-task holdout suite ([`benchmarks/tasks_v2_holdout.json`](../benchmarks/tasks_v2_holdout.json), 3 tasks × 5 categories) with `--isolation agy-sandbox`:

| Policy | Primary Wins | Fallback Rescued | Total Done | Avg Score | Avg Tools | P50 Latency | Mean Latency | Tokens (in / out) |
|--------|--------------|------------------|------------|-----------|-----------|-------------|--------------|-------------------|
| **Nov 27 Baseline (`4` models)** | `6/15` (40.0%) | `7/15` | `13/15` (86.7%) | `0.988` | `4.33` | `33.39s` | `33.63s` | `266,950 / 23,432` |
| **Promoted `1.5.19` Policy (`6` models)** | **`9/15` (60.0%)** | `4/15` | `13/15` (86.7%) | `0.988` | **`3.67`** | **`26.42s`** | **`26.48s`** | **`263,945 / 14,775`** |
| **Delta (`1.5.19` vs. Baseline)** | **`+50%` relative** (`+3` tasks) | `-3` escalations | Equal (`13/15`) | Equal (`0.988`) | **`-15.2%`** | **`-20.9%`** | **`-21.3%`** | **`-36.9%` output** |

- **Where `1.5.19` gained primary wins:** Promoting `gemini-4-hydrogen-low` flipped `python_impl` from `0/3` primary (`3/3` rescued) to **`3/3` primary** while keeping `repo_investigation` at `3/3` primary (`18.8s` mean) and `bigquery_sql` at `3/3` primary via `gemini-4-hydrogen-medium`.
- **Where fallback still mattered:** Both policies finished `13/15` (`0.988` score); in `terminal_debugging` (`3/3` rescued) and `arch_infra_plan` (`1/3` rescued), `gemini-4-hydrogen-low` acted as the fast rescue tier when `gemini-3.8-flash-low` hit `exit_code_1`/sandbox assertion misses.

### Reproducing Benchmarks Offline

```bash
# Run V2 25-task suite offline (deterministic fixtures, 0 LLM calls)
python3 -m agy_toolkit.eval_models --suite v2 --dry-run

# Run Expanded offline holdout suite — 15 tasks
python3 -m agy_toolkit.eval_models --suite holdout --dry-run
```

---

## 5. `v2.0.0` (`agy 1.5.22`) Gate 0.2 Verification & `env_memory`

- **Paired 15-task holdout (`--native` vs. `--policy`):**
  - **Arm A (`--native`, unpinned default):** burned `+1.860%` weekly quota and `686.6s` cumulative wall time.
  - **Arm B (`--policy`):** burned `+1.03%` weekly quota (`-44.6%` quota) and, after fixing `empty_response` escalation precedence in `model_router.py` (`+68.6s` eliminated on `holdout_arch_infra_iam_wif_design`), reaches `15/15` primary completion at `436.1s` (`-36.5%` wall time vs. Arm A).
- **Phase 2 `env_memory` offline 94-session replay:** completed in `901.9 ms` with `0` private leaks, `4` strict environment-trap classes, and `10` high-signal candidate drafts.
- **Live V2 hook latency summary:** `PreToolUse` P95 ~`11 ms`, `SessionStart` P95 ~`97 ms`, and `Stop` P50 ~`132 ms`.
