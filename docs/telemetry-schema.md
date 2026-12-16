# agy-eval telemetry schema (v1)

`agy_eval/schema.py` validates every record before any check runs. Invalid input **fails closed**:
`load_trace()` raises `SchemaError` with the offending line number; nothing is silently skipped.
(`load_trace_lenient()` exists for diagnostics only and is never used by the gate.)

## What is confirmed vs proposed

| Status | Fields |
|---|---|
| **Confirmed in toolkit code** (Stop hook `emit_hook_event`, `agy-status`) | `hook`, `ts`, `duration_ms`, `decision` (PreToolUse), `workspace`, `ok`, `error`, `transcript_lines_read`, `new_steps_delta`, `candidates_staged` |
| **Proposed, not yet emitted** | `session`, `tool`, `command_sig`, `access`, `targets`, `tokens`, and the `supervisor` / `rule_promotion` record kinds |

Checks that depend on proposed fields report `na` (never `pass`) until the hooks emit them. There is
**no token or cost field in current telemetry**, so "cost" is a proxy: tool calls per session (INV-4).
`max_tokens` is honoured only if events carry `tokens`; otherwise the report says it was not evaluated.

Default trace location: `$AGENT_TELEMETRY_PATH`, else `$AGY_CLI_HOME/telemetry/hooks.jsonl`, else
`~/.gemini/antigravity-cli/telemetry/hooks.jsonl`.

## Record kinds

All records need `ts` (ISO-8601 string, `Z` accepted, or epoch seconds). Real telemetry has no session id: hook records without `session` are segmented automatically, a new segment
starting at each `SessionStart` (so per-session limits are not applied to a whole accumulated log). Optional on every kind:
`session` (non-empty string; absent records share one default session), `workspace`.

### `hook` (default kind)

| Field | Type | Rule |
|---|---|---|
| `hook` | string | required; `SessionStart` \| `PreToolUse` \| `Stop` |
| `duration_ms` | number | required; finite, >= 0 |
| `ok` | bool | optional |
| `error` | string \| null | optional |
| `decision` | string | optional; PreToolUse: `allow`/`ask`/`deny`; Stop: `stop`/`continue` |
| `tool`, `command_sig` | string | optional (proposed) |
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
