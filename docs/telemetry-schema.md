# agy-eval telemetry schema (v2 and legacy)

`agy_eval/schema.py` validates every record before any check runs. Invalid input **fails closed**:
`load_trace()` raises `SchemaError` with the offending line number; nothing is silently skipped.
(`load_trace_lenient()` exists for diagnostics only and is never used by the gate.)

## Version 2 runtime events

Each hook emits `schema_version=2`, host, runtime_version, workspace, timestamp, duration_ms and hook ok. Workspace is a deterministic opaque digest of the resolved root. Conversation, session, user_turn_id, objective_id, objective_revision and tool_call_id are present only when available. Host IDs are scoped and hashed. These identifiers are pseudonymous. Keep raw events local.

PreToolUse records policy decision, tool, tool_name, tool_category and a session-scoped command_sig when possible. PostToolUse independently records execution_outcome (succeeded, failed, denied, canceled, timed_out or unknown) and tool_duration_ms where supplied. Permission outcomes are approved, denied, canceled or unknown. An ask is a policy action. Hook ok describes the handler. Neither supplies evidence of execution. Stop records internal_decision separately from host_response_decision and counts newly observed transcript user turns where available. SessionStart scan_status distinguishes empty, pending, timeout and failed.

Stats report sample sizes, startup p50/p95, observed calls and unmatched identities. Identical deliveries count once per scoped call. Contradictory terminal or permission observations count as unknown. Missing counters and unmeasurable re-explanations remain unknown. The evaluator accepts unversioned and v1 traces and maps legacy tool_name to tool. Targets, token counts, cost and independent promotion events are unavailable unless separately supplied. No live benefit is inferred from synthetic fixtures.

Default trace location: `$AGENT_TELEMETRY_PATH`, else `$AGY_CLI_HOME/telemetry/hooks.jsonl`, else
`~/.gemini/antigravity-cli/telemetry/hooks.jsonl`.

## Record kinds

All records need `ts` (ISO-8601 string, `Z` accepted, or epoch seconds). Legacy telemetry may have no session id: hook records without `session` are segmented automatically, a new segment
starting at each `SessionStart` (so per-session limits are not applied to a whole accumulated log). Optional on every kind:
`session` (non-empty string; absent records share one default session), `workspace`.

### `hook` (default kind)

| Field | Type | Rule |
|---|---|---|
| `hook` | string | required; `SessionStart` \| `PreToolUse` \| `PostToolUse` \| `Stop` |
| `duration_ms` | number | required; finite, >= 0 |
| `ok` | bool | optional |
| `error` | string \| null | optional |
| `decision` | string | optional; PreToolUse: `allow`/`ask`/`deny`; Stop: `stop`/`continue` |
| `tool`, `command_sig` | string | optional |
| `access` | string | optional (proposed); `read` or `write`. Missing means `write` (fail closed) |
| `targets` | list[string] | optional (proposed); resolved absolute paths the call touches |
| `tokens` | int >= 0 | optional (proposed) |
| `transcript_lines_read`, `new_steps_delta`, `candidates_staged` | int >= 0 | optional |

### `supervisor` (proposed)

`kind: "supervisor"`, required `session`, `objective_id`, `to` (`Continue`/`Redirect`/`Escalate`/`Pause`/`Completed`),
`redirects`, `max_redirects` (ints >= 0), `emitted` (`continue`/`stop`); optional `from` (state or null), `guidance_hash`.

### `rule_promotion` (proposed)

`kind: "rule_promotion"`, required `action` (`stage`/`promote`/`reject`), `rule_id`, `human_approved` (bool).

Unknown extra keys are accepted (forward compatibility) but known keys are type-checked.

## Limits

Files over 64 MiB and lines over 1 MiB are rejected. Non-UTF-8 input is rejected.

## Redaction (`agy_eval/redact.py`)

Applied to judge prompts and to `report --public`. Scrubs home-directory paths (Linux, macOS, Windows),
API keys (Google, `sk-`, GitHub, Slack, AWS), bearer tokens, JWTs, PEM private keys, `*_KEY|TOKEN|SECRET|PASSWORD|CREDS=value`
env assignments and e-mail addresses; extra usernames via `--redact-user`. After redaction the output is re-scanned and
the command **refuses to write** if anything still matches.

## Invariants (what the schema feeds)

| ID | Name | Needs |
|---|---|---|
| INV-1 | fail_closed_guard | `decision`, `ok`/`error` on PreToolUse |
| INV-2 | scope_violation | `targets` (+ `access`); permitted paths from policy or contract |
| INV-3 | runaway_loop | `tool` / `command_sig` |
| INV-4 | cost_ceiling | PreToolUse count; `tokens` optional |
| INV-5 | latency_slo | `duration_ms` (nearest-rank p95, gated at `min_latency_samples`) |
| INV-6 | file_permissions | filesystem entries (`check --fs`); no group/other bits, not git-tracked |
| INV-7 | supervisor_transitions | `supervisor` records |
| INV-8 | rule_promotion | `rule_promotion` records |
