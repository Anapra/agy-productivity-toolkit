# Stage 0 — Antigravity Host Contract Matrix, Architecture Map, and Migration Assessment

- **Date:** 2026-12-14
- **Repository Base:** `origin/main` (`86c433d15f5c37ec63522b46f155e1c0726aeb60`)
- **Release Tag (Preserved):** `v2.1.0` (`daeecac7f4a563c283d554aea1d61666d19063f8`)
- **Installed Antigravity CLI:** `agy` `1.5.30` (`~/.local/bin/agy`)
- **Installed Production Toolkit:** `agy-productivity-toolkit` `2.1.0` in `~/.local/share/agy-toolkit/venv` (built from wheel matching `86c433d`, untouched and isolated)
- **Development Worktree / Branch:** `<worktree>/agy-outcome-supervisor` on `feat/outcome-supervisor`

---

## 1. Evidence Classification Legend

- **`HOST_TESTED`**: Directly exercised against installed `agy 1.5.30` in an isolated workspace with `AGY_DISABLE_HOOKS=1` and captured stdin/stdout payloads.
- **`DOCUMENTED`**: Explicitly specified in installed Antigravity CLI 1.5.30 official docs (`~/.gemini/antigravity-cli/builtin/skills/agy-customizations/docs/hooks.md`).
- **`SOURCE_INSPECTED`**: Observed directly in `agy_toolkit` / `agy_eval` source code.
- **`SIMULATED`**: Verified via unit/integration tests using synthetic payloads.
- **`UNVERIFIED`**: Not yet observed at runtime or insufficient evidence.

---

## 2. Antigravity CLI (`1.5.30`) Hook Contract Matrix

| Capability / Field | Verified Semantics | Evidence Class | Confidence | Remaining Uncertainty |
|---|---|---|---|---|
| Supported hook events | `SessionStart`, `PreToolUse`, `PostToolUse`, `PreInvocation`, `PostInvocation`, `Stop` | `DOCUMENTED` + `HOST_TESTED` | High | `PostToolUse`, `PreInvocation`, `PostInvocation`, `SessionStart`, `PreToolUse`, `Stop` all fired in isolated probe (`conv=c00ea91f...`). |
| Common stdin payload fields | `conversationId`, `rootConversationId`, `workspacePaths`, `transcriptPath`, `artifactDirectoryPath`, `modelName`, `lastUserInput`, `hookEventName`, `cwd` | `HOST_TESTED` | High | Note: `transcriptPath` points to `transcript_full.jsonl` in `agy 1.5.30` (contains full untruncated content). |
| `Stop` stdin fields | `executionNum` (`0` on first stop, `1` after 1 continuation), `continuationActive` (`false` then `true`), `fullyIdle` (`true`), `terminationReason` (`"NO_TOOL_CALL"`), `error` (`""`) | `HOST_TESTED` (`NO_TOOL_CALL`, `executionNum` 0->1, `continuationActive` false->true, `fullyIdle=true`); `DOCUMENTED` for other `terminationReason` enums (`MAX_INVOCATIONS`, `MAX_FORCED_INVOCATIONS`, `MAX_TOKEN_BUDGET_EXCEEDED`, `ERROR`, `USER_CANCELED`, `TERMINAL_STEP_TYPE`, `TERMINAL_CUSTOM_HOOK`, `INJECTED_RESPONSE`) | High (tested path) / Medium (other termination reasons) | Non-idle `fullyIdle: false` and `MAX_FORCED_INVOCATIONS` redirect ceiling not yet triggered in live `agy` probe. |
| `Stop` response `{"decision": "continue", "reason": "..."}` | Genuinely blocks stop, injects `<SYSTEM_MESSAGE>Stop hook blocked termination: ...</SYSTEM_MESSAGE>` into trajectory (`step_index: 4, source: SYSTEM`), re-invokes model, and fires next `Stop` with `continuationActive: true`, `executionNum: 1` | `HOST_TESTED` | High | Host-side forced-continuation ceiling (`MAX_FORCED_INVOCATIONS`) exact integer limit is not hardcoded in `hooks.md` (unverified exact max). |
| `Stop` response `{"decision": "stop"}` or `{}` | Allows normal termination; `agy` exits `0` with `status: "SUCCESS"` | `HOST_TESTED` (`{"decision": "stop"}`) + `DOCUMENTED` (any non-`"continue"` value) | High | Strict protojson parsing means unrecognized top-level keys cause deserialization failure -> fail-open (`DOCUMENTED`). |
| `Stop` timeout / crash / malformed JSON | Logged by host and **fails open** (does not block stop) | `DOCUMENTED` | Medium-High | Host fail-open means AGY must NEVER treat hook execution `ok=true` or hook exit as proof of objective completion. |
| `PreToolUse` contract | Receives `toolCall: {id, name, args}`, `stepIdx`. Supports `decision` (`allow`, `deny`, `ask`, `force_ask`), `reason`, `permissionOverrides`, `overwrite` | `DOCUMENTED` + `HOST_TESTED` (`write_file`, `edit_file`, `run_command`) | High | User/workspace `PreToolUse` fails open on malformed output/crash (`DOCUMENTED`). |
| `PostToolUse` native file & command exposure | Fires after `write_file`, `edit_file`, `read_file`, and permitted `run_command` with `toolCall: {id, name, args}`, `stepIdx`, `error` (`""` on success), AND **`result`** (e.g. `"Created file."`, `"Made 1 replacement in ..."`, `"Command exited with code 0. ..."`). Note: `hooks.md` claims `result` is not passed, but `agy 1.5.30` runtime DOES pass `result`. Canonical registration uses `"matcher": ""` with `python3 -m agy_toolkit.post_tool_use`. | `HOST_TESTED` (`write_file`, `edit_file`, `read_file`, permitted `run_command` via `--dangerously-skip-permissions`) / `UNVERIFIED` (MCP) | High (`write_file`, `edit_file`, `run_command`) / Low (MCP) | `run_command` `PostToolUse` does not fire under `--mode accept-edits` when `run_command` is auto-denied before execution; MCP `PostToolUse` payloads remain untested in a live MCP session. |
| Print-mode `run_command` denial | Under `--print --mode accept-edits`, `run_command` is auto-denied without prompt; `transcript_full.jsonl` records `status: "ERROR"`, `error: "permission check failed for unsandboxed ..."`, and `agy` JSON output reports `denied_actions: [{"action": "command", "display_name": "Bash"}]` | `HOST_TESTED` | High | `Stop` hook did NOT fire when jetski aborted due to print-mode permission denial (`probe_events.jsonl` ended at `PreToolUse`). |
| Transcript event provenance | `USER_EXPLICIT` (`type: "USER_INPUT"`), `SYSTEM` / `SYSTEM_SDK` (`type: "SYSTEM_MESSAGE"`), `MODEL` (`type: "PLANNER_RESPONSE"`, `GENERIC`) | `HOST_TESTED` | High | `SYSTEM` messages (including Stop hook `reason` injections and SessionStart briefings) are distinguishable from `USER_EXPLICIT` (`USER_INPUT`). |
| Background worker execution (`efficiency_advisor`) | Spawned detached via `subprocess.Popen(..., start_new_session=True)` throttled by `advisor_state.json` (15m or 10 steps) | `SOURCE_INSPECTED` | High | Currently has no objective-revision binding, idempotency key, or CAS persistence. |

---

## 3. Internal Supervisor Decisions vs Host Response Mapping

| Internal Outcome Supervisor Decision | Valid `agy 1.5.30` Stop Hook Response | Host Enforcement Guarantee | Limitation Preserved |
|---|---|---|---|
| `ALLOW_COMPLETION` | `{"decision": "stop"}` | Host terminates turn cleanly | Only emitted after deterministic evidence satisfies all criteria. |
| `REDIRECT_VERIFICATION` | `{"decision": "continue", "reason": "<structured guidance>"}` | Host blocks stop and resumes turn (`HOST_TESTED`) unless `continuationActive` / host limit / hook crash occurs | If `continuationActive` is true or `max_redirects` reached, host cannot be looped infinitely; state stays incomplete/blocked. |
| `REDIRECT_CORRECTION` | `{"decision": "continue", "reason": "<structured guidance>"}` | Same as above | Same as above. |
| `BLOCK_UNVERIFIED` | `{"decision": "stop"}` (if redirect exhausted/unavailable) or `{"decision": "continue", ...}` (if redirect budget remains) | Host has NO native `PAUSE` or `BLOCK_WITH_APPROVAL` Stop verb | When redirect cannot proceed, objective remains `BLOCKED` / `NEEDS_WORK` in durable state; never marked `COMPLETED`. |
| `ESCALATE_USER` | `{"decision": "stop"}` | Host has NO native Stop-time interactive `ESCALATE` UI prompt | Preserves `BLOCKED` / `NEEDS_CRITERIA` / `ESCALATE_USER` decision in durable store + telemetry and surfaces notice on next SessionStart/CLI. |

---

## 4. Write and Execution Evidence Capture Matrix

| Tool Category | Invocation Observable | Arguments Observable | Completion & Error Observable | Correlation ID | Sequence / Timestamp | Changed-File Info |
|---|---|---|---|---|---|---|
| `run_command` | `PreToolUse`, `PostToolUse`, `transcript_full.jsonl` (`PLANNER_RESPONSE`) | `CommandLine`, `WaitMsBeforeAsync`, `BypassSandbox` | `GENERIC` result step (`Command exited with code N`), `PostToolUse.error`/`result` | `toolCall.id` (hooks), `step_index` (transcript) | `stepIdx`, `created_at` | Shell write targets parsed via `objective_guard._extract_command_write_targets` + Git diff/status snapshots |
| `write_file` / `edit_file` | `PreToolUse`, `PostToolUse`, `transcript_full.jsonl` | `Path`, `Overwrite`, `Target`, `Replacement` (bounded metadata only; do not store secrets) | `PostToolUse.result` / `error`, `GENERIC` step `status=DONE/ERROR` | `toolCall.id`, `stepIdx` | `stepIdx`, `created_at` | Exact `Path` + post-write file SHA-256 fingerprint |
| MCP tools (`mcp_*`, `call_mcp_tool`) | `PreToolUse` / `PostToolUse` (when registered with `matcher: "*"`) | `toolCall.args` | `PostToolUse.error` / `result` | `toolCall.id`, `stepIdx` | `stepIdx`, `created_at` | No guaranteed file change info unless workspace diff changes; marked `partial` capture if unattributed edits occur |
| Subagent / external shell edits | Indirect via workspace Git diff / watched path hashes | N/A in parent `PreToolUse` | Parent tool result | `stepIdx` | Filesystem mtime/hash | Reconciled via workspace change-set snapshot; unattributed diffs recorded as external/incomplete capture |

---

## 5. Existing Implementation Audit & Legacy Migration Assessment

### Current Ownership & State Files
1. `objective_guard.py`:
   - Resolves `AGY_OBJECTIVE_CONTRACT` or creates `<auth_dir>/session_contract_<safe_sess>.json` (`0o600`).
   - Currently initializes `success_criteria: []` (fail-closed) and keys contract files strictly by `safe_sess` (`session_contract_<safe_sess>.json`), with `task_seq` incremented on explicit new-task prompts.
2. `objective_supervisor.py`:
   - `ObservationStore` writes `<workspace>/.agy/supervisor/observations.jsonl` (`0o600`) and `<auth_dir>/redirect_state.json` (`0o600`, `fcntl.flock` + atomic replace).
   - `evaluate_objective_progress` checks `_all_success_criteria_satisfied` (`command_exit_code`, `path_exists` only), then counts trailing `failed`/`denied` observations.
3. `universal_stop_miner.py`:
   - `extract_trusted_evidence_from_transcript` currently filters strictly to `run_command` with `_EXIT_CODE_RE`, ignoring `write_file`/`edit_file` and ignoring user contradiction turns.
   - `Stop` latency budget: existing `run_stop_mine_with_stats` budget is `0.075s`; `INV-5` SLO for `Stop` is `200ms` p95 (`PreToolUse` SLO is `100ms` p95).
4. `hook_telemetry.py`:
   - Strict allowlists `ALLOWED_COMMON_KEYS` and `ALLOWED_HOOK_KEYS` drop any unlisted keys. Must be updated in code whenever new Stop/PostToolUse/Supervisor telemetry fields are emitted.
5. `env_memory.py` & `discover.py` & `workspace_model.py` & `quota_guard.py`:
   - `env_memory.py` classifies 5 environmental failure classes (`missing_python_module`, `sandbox_hidden_path`, `sandbox_network_isolation`, `missing_binary_or_cmd`, `permission_or_ro_fs`) and filters out `tdd_exit`, `authentication_failure`, `repo_or_config_failure`, `policy_or_execution_failure`.
   - `quota_guard.py` checks `agy usage --json` (AGY's own account quota) only.
6. `agy_eval/`:
   - Authoritative evaluation suite (`agy_eval/`, `evals/`, `docs/agy-eval.md`, `docs/telemetry-schema.md`, `scripts/agy-eval-prepush.sh`, `scripts/gen_golden_suite.py`, `.github/workflows/agy-eval-*.yml`, `tests/test_eval_*.py`) validates invariants `INV-1..INV-8` and passes 124/124 unit tests + 30/30 golden replay tasks.

### Migration Plan (Zero Silent Data Loss)
- Introduce a single ACID SQLite state store under `<auth_dir>/outcome_supervisor.db` (`0o700` dir, `0o600` DB files, WAL mode + `BEGIN IMMEDIATE` + `fcntl.flock` fallback) for durable objectives, criteria, change sets, verification records, contradictions, discredited methods, append-only events, and async jobs.
- Keep `session_contract_<safe_sess>.json`, `observations.jsonl`, and `redirect_state.json` intact as rollback sources.
- Versioned migration (`schema_migrations` table, v1):
  - Imports existing `session_contract_*.json`, `observations.jsonl`, and `redirect_state.json` idempotently into `outcome_supervisor.db` with `migration_source` provenance.
  - Never merges different sessions' objectives without explicit matching `objective_id`, never resets `redirect_count`, and never deletes legacy files.
- Keep `PreToolUse` fast (<100ms p95) and pure local: no SQLite full scans, no network calls, no LLM inference in synchronous `PreToolUse`.
