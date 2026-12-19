# Changelog

## 2.2.0rc1 — Unreleased corrective candidate

- Isolate both test runners and wheel subprocesses from inherited runtime destinations.
- Ship the evaluator and verify installed hooks with a reversible split-registry deployment rehearsal.
- Quarantine private descendants, remove blocking startup notices and replace free-text telemetry reasons.
- Scope tool evidence by workspace, session, objective and criteria revision. Require explicit terminal success and invalidate obsolete proof.
- Classify request intent, retain explicit constraints and restore bounded context once per eligible revision.
- Queue distinct Discovery triggers, deduplicate proposals and fail closed on unavailable model research or missing provider limits.
- Keep branch, PR and tag jobs offline. A separate manual job controls live judging.

### Outcome Supervisor and Engineering Evaluation

- **Objective supervision:** added durable objective tracking, criteria readiness and policy evaluation, with a single authoritative outcome decision path in the live Stop lifecycle.
- **Evidence integrity:** added invocation-bound behavioural assertions, approved criterion-specific oracles, correlated exception and side-effect evidence, complete implementation/test fingerprints, replay rejection, and fail-closed ambiguity handling.
- **Lifecycle capture:** added PostToolUse evidence correlation and SessionStart/Stop integration; host registration remains deployment-specific and must be verified against the target runtime.
- **Durable engineering memory:** added evidence ledger and outcome persistence, contradiction tracking, repro-state memory, and governed promotion/review workflows.
- **Bounded asynchronous work:** added race-safe async job execution and lifecycle integration, with environment/platform intelligence as supporting evidence.
- **`agy_eval`:** added deterministic golden replay, trace statistics and invariants, baseline comparison, regression scorecards, calibration, and optional LLM judging. Default replay is zero-token.
- **CI and tests:** CI installs pytest only as a test dependency because runtime-evidence tests launch pytest subprocesses. The earlier supervisor suite contained 407 tests and passes on Python 3.11 and 3.12.
- **Privacy fixtures:** redaction tests use neutral synthetic identities; actual local telemetry, transcripts, runtime state, and machine-specific deployment configuration remain outside the public repository.

## v2.1.0 — 2026-12-06

### Phase 3 — Hardening, Quota Guard, Goal/Workspace Intelligence, and Runtime Activation

- **Quota guard hardening:** added split five-hour and weekly quota thresholds and safer quota-aware decisions.
- **Goal and workspace intelligence:** added explicit goal context and workspace-aware model/context handling, with discovery and cached capability metadata.
- **Runtime hardening:** improved hook and task identity handling, fail-closed permission behavior, and live runtime activation.
- **Learning and efficiency:** strengthened observation/evidence handling and friction-advisory behavior while retaining human approval for durable changes.
- **Release identity:** the existing `v2.1.0` tag remains attached to the Phase 3 release commit; the Outcome Supervisor and `agy_eval` work above is subsequent development and is not retroactively included in that tag.

## v2.0.0

### Phase 1 — Canonical Venv Runtime, Externalized State & Routing Reliability
- **Single-source non-editable venv deployment:** Installed into `~/.local/share/agy-toolkit/venv` for isolated, reproducible hook and CLI execution.
- **Externalized runtime state:** Decoupled runtime artifacts (`routing_policy.json`, `history/`, `agy_toolkit.json` non-interactive `private_dir` persistence) from the package source tree.
- **Canonical `-m agy_toolkit.*` allowlisting:** Standardized hook and CLI invocations on `python -m agy_toolkit.*` entrypoints.
- **Routing escalation fix:** Fixed `empty_response` escalation precedence in `model_router.py`, eliminating `+68.6s` wasted fallback latency on `holdout_arch_infra_iam_wif_design`.

### Phase 2 — Zero-LLM `env_memory` Failure-to-Procedure Pipeline
- **Transcript mining:** Zero-LLM `env_memory` pipeline pairing multi-tool failures with verified recoveries from session transcripts.
- **Strict filtering:** Enforces noise, TDD, secret, and private-workspace filtering across 4 strict environment-trap classes.
- **Promotion & governance:** Requires `>=2` sessions plus verified recovery threshold, with human `--promote --rule` governance and `pre_promotion_hits` vs. `post_promotion_hits` tracking.
