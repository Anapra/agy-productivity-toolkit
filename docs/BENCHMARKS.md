# Empirical Benchmarks & Validation Architecture

This document details the complete benchmark methodology, early prompt-only baseline, 100-run V2 tool-enabled evaluation matrix, empirical findings, and the two distinct holdout validation stages behind [routing_policy.json](../benchmarks/routing_policy.json).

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

## 3. V2 Tool-Enabled 25-Task Benchmark (100 Live Runs Across 4 Models)

Evaluated across 25 tool-requiring tasks in 5 engineering categories (`python_impl`, `bigquery_sql`, `repo_investigation`, `terminal_debugging`, `arch_infra_plan`) inside disposable `mkdtemp()` workspaces on November 27, 2026:

### Overall Single-Model Summary (25 Tasks × 4 Models = 100 Live Runs)

| Model | Overall (25 Tasks) | Avg Score | Avg Tools | Mean Latency | Routed Primary Categories |
|-------|--------------------|-----------|-----------|--------------|---------------------------|
| `gemini-3.8-flash-low` | **22/25** (88.0%) | **0.988** | 7.40 | 29.0s | `python_impl`, `terminal_debugging`, `arch_infra_plan` |
| `gemini-4-hydrogen-medium` | **22/25** (88.0%) | **0.988** | **4.76** | **28.2s** | `bigquery_sql`, `repo_investigation` |
| `gemini-4-hydrogen-high` | 21/25 (84.0%) | 0.933 | 5.32 | 34.9s | Escalation fallback (saved `arch_infra_plan` holdout) |
| `claude-sonnet-4-6` | 20/25 (80.0%) | 0.967 | 7.56 | 40.7s | Fallback 1 (`terminal_debugging`, `arch_infra_plan`) |

### Full Category-by-Category Comparison (25 Rows Across 5 Categories × 4 Models + Live Holdout Validation)

*(Winning **Primary** and **Fallback 1** selections from calibrated [routing_policy.json](../benchmarks/routing_policy.json) are highlighted in bold.)*

| Category | Model / Policy | Role | Done | Avg Score | Avg Tools | Mean Latency | Tokens (in / out) |
|----------|----------------|------|------|-----------|-----------|--------------|-------------------|
| `python_impl` | **`gemini-3.8-flash-low`** | **Primary** | **5/5 (100%)** | **1.000** | 8.00 | **29.1s** | 100,259 / 5,456 |
| `python_impl` | **`gemini-4-hydrogen-medium`** | **Fallback 1** | **5/5 (100%)** | **1.000** | **4.00** | 29.9s | 87,570 / 10,375 |
| `python_impl` | `gemini-4-hydrogen-high` | Fallback 2 | 5/5 (100%) | 1.000 | 4.20 | 37.1s | 94,493 / 14,576 |
| `python_impl` | `claude-sonnet-4-6` | Fallback 3 | 5/5 (100%) | 1.000 | 7.60 | 38.1s | 39,272 / 7,382 |
| `python_impl` | `routed-policy` *(live 5-task holdout -> flash-low)* | Validated | **1/1 (100%)** | **1.000** | 9.00 | 30.9s | 22,292 / 1,045 |
| `bigquery_sql` | **`gemini-4-hydrogen-medium`** | **Primary** | **5/5 (100%)** | **1.000** | **3.60** | 29.6s | 80,606 / 8,269 |
| `bigquery_sql` | **`gemini-4-hydrogen-high`** | **Fallback 1** | **4/5 (80%)** | **0.978** | 5.40 | 44.8s | 110,196 / 16,011 |
| `bigquery_sql` | `gemini-3.8-flash-low` | Fallback 2 | 3/5 (60%) | 0.958 | 5.00 | **26.7s** | 90,009 / 3,422 |
| `bigquery_sql` | `claude-sonnet-4-6` | Fallback 3 | 2/5 (40%) | 0.877 | 5.00 | 33.2s | 34,181 / 6,520 |
| `bigquery_sql` | `routed-policy` *(live 5-task holdout -> hydrogen-med)* | Validated | **1/1 (100%)** | **1.000** | **3.00** | **23.4s** | 15,995 / 1,475 |
| `repo_investigation` | **`gemini-4-hydrogen-medium`** | **Primary** | **5/5 (100%)** | **1.000** | **5.60** | **23.3s** | 78,974 / 6,771 |
| `repo_investigation` | **`gemini-4-hydrogen-high`** | **Fallback 1** | **5/5 (100%)** | **1.000** | 6.20 | 27.1s | 84,256 / 8,749 |
| `repo_investigation` | `gemini-3.8-flash-low` | Fallback 2 | 5/5 (100%) | 1.000 | 5.80 | 31.3s | 87,828 / 4,270 |
| `repo_investigation` | `claude-sonnet-4-6` | Fallback 3 | 4/5 (80%) | 0.980 | 10.00 | 56.3s | 47,690 / 12,319 |
| `repo_investigation` | `routed-policy` *(live 5-task holdout -> hydrogen-med)* | Validated | **1/1 (100%)** | **1.000** | **5.00** | **22.4s** | 16,267 / 808 |
| `terminal_debugging` | **`gemini-3.8-flash-low`** | **Primary** | **5/5 (100%)** | **1.000** | 11.20 | 33.2s | 125,157 / 5,699 |
| `terminal_debugging` | **`claude-sonnet-4-6`** | **Fallback 1** | **5/5 (100%)** | **1.000** | 9.20 | 42.1s | 43,947 / 8,219 |
| `terminal_debugging` | `gemini-4-hydrogen-medium` | Fallback 2 | 4/5 (80%) | 0.971 | **5.60** | **28.6s** | 93,699 / 6,621 |
| `terminal_debugging` | `gemini-4-hydrogen-high` | Fallback 3 | 4/5 (80%) | 0.971 | 6.00 | 34.0s | 97,808 / 8,622 |
| `terminal_debugging` | `routed-policy` *(live 5-task holdout -> flash-low)* | Validated | **1/1 (100%)** | **1.000** | 10.00 | **29.8s** | 21,815 / 1,172 |
| `arch_infra_plan` | **`gemini-3.8-flash-low`** | **Primary** | **4/5 (80%)** | **0.982** | 7.00 | **24.9s** | 89,321 / 3,624 |
| `arch_infra_plan` | **`claude-sonnet-4-6`** | **Fallback 1** | **4/5 (80%)** | 0.980 | 6.00 | 33.5s | 34,414 / 7,218 |
| `arch_infra_plan` | `gemini-4-hydrogen-medium` | Fallback 2 | 3/5 (60%) | 0.966 | 5.00 | 29.7s | 77,469 / 9,198 |
| `arch_infra_plan` | `gemini-4-hydrogen-high` | Fallback 3 | 3/5 (60%) | 0.716 | **4.80** | 31.5s | 80,551 / 13,521 |
| `arch_infra_plan` | `routed-policy` *(live 5-task holdout -> hydrogen-high)* | Validated | **1/1 (100%)** | **1.000** | 6.00 | 29.7s | 18,213 / 1,627 |

### Six Detailed Empirical Findings

1. **No single model dominates every engineering workflow:** `gemini-3.8-flash-low` and `gemini-4-hydrogen-medium` tie overall at `22/25 (88.0%)` / `0.988`, yet `gemini-3.8-flash-low` leads on `python_impl`, `terminal_debugging` (`5/5`), and `arch_infra_plan` (`4/5`) while dropping to `3/5` on `bigquery_sql`.
2. **`gemini-4-hydrogen-medium` leads on structured SQL and read-only exploration with the lowest tool churn:** It is the only model achieving `5/5 (100%)` on `bigquery_sql` (`3.60` avg tools) and completes `repo_investigation` at `5/5` in the fastest mean latency (`23.3s`, `5.60` tools).
3. **Quality-first calibration prevents speed from masking lower reliability:** Ranking qualifying models (`>= 80%` completion, `>= 0.85` score) by completion rate and assertion score before latency chooses `gemini-3.8-flash-low` (`5/5`, `33.2s`) over faster `gemini-4-hydrogen-medium` (`4/5`, `28.6s`) on `terminal_debugging`, paired with `claude-sonnet-4-6` (`5/5`) as `Fallback 1`.
4. **Larger reasoning tiers do not guarantee higher tool-use accuracy:** `gemini-4-hydrogen-high` (`21/25`, `0.933`) trails both `gemini-3.8-flash-low` and `gemini-4-hydrogen-medium` due to HCL/assertion misses in `arch_infra_plan` (`3/5`, `0.716`), while `claude-sonnet-4-6` (`20/25`) struggles primarily on `bigquery_sql` (`2/5`, `0.877`).
5. **Distinct latency vs. token/tool profiles justify task-level routing:** `claude-sonnet-4-6` sends the fewest input tokens (`34k–48k` per 5-task category vs. `77k–125k` for Gemini models) at higher wall-clock latency (`40.7s` overall; `56.3s` on `repo_investigation`), whereas `gemini-3.8-flash-low` produces compact outputs (`3.4k–5.7k` tokens) alongside higher step counts during debugging (`11.20` avg tools).
6. **Clean-workspace fallback escalation recovers failing out-of-sample tasks:** When the primary model failed assertions on `holdout_arch_infra_vpcsc_tf` (`0.3077`), `model_router.run_with_fallback()` discarded the failed temp workspace cleanly and escalated across fallback tiers to reach full completion.

---

## 4. Two-Stage Holdout Validation Architecture

To prevent benchmark over-fitting while supporting multi-model head-to-head validation as new CLI models arrive (e.g., `agy 1.5.19` releasing 6 additional models), the toolkit distinguishes two explicit holdout stages:

| Stage | Scope & Purpose | Measured Status | Metrics Breakdown |
|-------|-----------------|-----------------|-------------------|
| **Live out-of-sample routing validation — 5 tasks** | Initial unseen validation (1 task per category) executed live against the calibrated Nov 27 `routing_policy.json` | **5/5 completed** (`100%`) | `Primary: 4/5`, `Rescued: 1/5` (`holdout_arch_infra_vpcsc_tf` escalated via `claude-sonnet-4-6` and `gemini-4-hydrogen-medium` -> solved by `gemini-4-hydrogen-high`), `1.000` avg score, `6.60` avg tools, `29.7s` P50 latency, `94,582 / 6,127` total tokens |
| **Expanded offline holdout suite — 15 tasks** | Expanded disjoint suite in [`benchmarks/tasks_v2_holdout.json`](../benchmarks/tasks_v2_holdout.json) (3 tasks × 5 categories) built for regression testing & head-to-head multi-model policy validation | **15/15 offline dry-run** (`CI` + `unittest`) | Zero overlap with 25-task V2 training suite; pairs with `eval_models.py --suite holdout` to track `Primary`, `Rescued`, and `Done` attribution cleanly |

### Reproducing Benchmarks Offline

```bash
# Run V2 25-task suite offline (deterministic fixtures, 0 LLM calls)
python3 -m agy_toolkit.eval_models --suite v2 --dry-run

# Run Expanded offline holdout suite — 15 tasks
python3 -m agy_toolkit.eval_models --suite holdout --dry-run
```
