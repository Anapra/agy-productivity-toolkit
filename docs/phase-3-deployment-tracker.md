# Phase 3 deployment tracker

**Option B · Offline candidate 2.2.0rc1 · Live acceptance pending**

Keep adding evidence here. Follow the [corrective engineering and GitHub handoff](phase-3-corrective-handoff.md) for stages 0–6. Verify deterministic fixes before fresh production use. Keep host-dependent findings open. A reset by itself supplies no new usage. Keep probe, smoke, replay and temporary-workspace results separate. Never publish raw prompts, paths, credentials or conversation IDs here.

## Production baseline

17 December 2026, 08:55–23:10 IST (first and last observed decisions, one day of partial coverage). The deployed supervisor recorded **3 objectives in 3 conversations, 11 user inputs and 10 Stop decisions**. Nine other supervisor decisions came from host probes and are excluded. Do not count repeated stops as distinct objectives.

All three objectives were user-sourced, classified as unknown and had zero criteria. All ten decisions were BLOCK_UNVERIFIED with NEEDS_CRITERIA and returned stop to the host. No change sets, verification records or contradictions were stored. No environmental classification was recorded. All three transcripts referenced active guidelines, learned rules and pending candidates. A reference alone cannot establish application.

The weekly quota then ran out. Google manages the quota windows. This sample cannot establish a completion rate, quota savings or the impact of supervision.

## Original register

Confirmed describes a reproduced behavior or source finding. Observed describes production evidence whose cause or user impact needs investigation. Pending marks an untested capability. Priority indicates review order only.

| ID | Priority | Initial evidence | Finding | Evidence to collect or closure test |
|---|---|---|---|---|
| P3-01 | High | Observed | All 3 objectives remained unknown with no criteria. | Separate actionable engineering work from advice and exploration. Trace requirement → task type → criteria → verification for each eligible objective. |
| P3-02 | High | Observed | Ten internal blocks returned host stop. No redirects in this cohort. | Check intended policy for missing criteria and whether users saw a useful next step or an unsupported success claim. |
| P3-03 | High | Observed | Zero PostToolUse records loaded across ten stops. | Identify executed, permitted tools first. Check deployment registration, payload, session binding, storage and ingestion. Exclude denied or never-executed calls from expected outcomes. |
| P3-04 | High | Confirmed | Runtime emits PostToolUse but the evaluator rejects it. Tool field aliases and absent correlation IDs also impede attribution. | Round-trip every emitted hook through the evaluator. Check interleaved conversations, duplicate basenames and legacy logs. |
| P3-05 | High | Confirmed | Discovery's --use-model checks quota but performs no model inference. | Verify whether the intended issue research path actually runs, records sources and improves on deterministic suggestions. Track blocked attempts separately. |
| P3-06 | High | Confirmed | Stop records one pending trigger per workspace. A different trigger replaces the previous record. Within one Stop, advisor or miner staging can overwrite a supervisor trigger (universal_stop_miner.py, lines 929–953). Discovery reads it without marking it resolved. | Follow two distinct issues and a duplicate through detection, research, resolution and later reuse. Check for lost or stale triggers. |
| P3-07 | High | Pending | No end-to-end proof that a known issue retrieves the right verified procedure when encountered again. | Use the discovery review below. Record applicable opportunities, successful reuse, misses and unsafe or stale matches. |
| P3-08 | Medium | Confirmed | Stop reads cached platform advisories but does not pass that collection to evaluate_outcome. Local environmental findings do reach it. | Determine whether a relevant, current advisory reaches the agent and changes troubleshooting appropriately. External reports alone cannot verify local success. |
| P3-09 | Medium | Confirmed | SessionStart mandates acknowledgment with zero candidates. Pending candidates can interrupt unrelated work. | Count empty acknowledgments and unrelated interruptions separately. Preserve useful notifications and explicit rule approval. |
| P3-10 | Medium | Pending | Objective persistence exists. Reliable handoff and compaction refresh remain unverified. | Check same-thread resume, linked objectives, unrelated conversations, stale state and duplicate refresh. Verify native CHECKPOINT timing before treating it as a recovery signal. |
| P3-11 | Medium | Pending | User friction and startup effects lack a Phase 3 baseline. | Count distinct user turns, actual approval outcomes where visible, repeated requests, re-explanations and startup p50/p95 with sample sizes. Record missing data as unknown. |
| P3-12 | Medium | Confirmed | Explicit five-hour guard check returned allowed while weekly capacity was zero and five-hour reporting was disabled. | Verify actual callers and effective provider eligibility. No manual window selection. Keep API capacity separate from model listing and account quota. |
| P3-13 | Medium | Confirmed | Evaluator is source-only in package discovery. Wheel smoke coverage omits PostToolUse in the three-hook test. | Check supported install scope, documentation, active hook registrations and clean-environment parity separately from production metrics. |
| P3-14 | High | Confirmed | External sources cover cloud status, package metadata and security advisories. Ordinary repository issues and product release notes are missing (env_platform_intel.py, lines 725–784). | Check whether a known upstream issue is discoverable for an installed product. Separate reported versions from locally reproduced effects. |
| P3-15 | Medium | Confirmed | Alternatives use the first three cached skills and a missing-Ruff heuristic (discover.py, lines 104–139). Available model count does not establish relevance. | Compare unrelated tasks against the same inventory. Check prerequisites, relevance and whether returning no suggestion would be better. |
| P3-16 | High | Observed | Discovery proposals are staged for review, but SessionStart only counts them among non-promotable proposals. No verified path from reviewed proposal to reusable remedy was found. | Trace one proposal through review, validation, storage, later retrieval and retirement. Keep unverified advice separate from approved rules. |
| P3-17 | Medium | Pending | The trigger policy supports version changes and repeated failures. The inspected Stop call supplies the local signal only. Coverage across active technologies is unknown. | Check which callers detect installation or version changes, invalidate old findings and refresh relevant knowledge before another failure. |
| P3-18 | Critical | Reproduced | Revised criteria can retain obsolete verified evidence (outcome_store.py 961–1037, 1156–1178). | Change the criterion, oracle, paths and verification plan independently. Each material revision must require fresh matching evidence. |
| P3-19 | Critical | Reproduced | SessionStart excludes the private root by equality but can include its descendants (universal_session_start.py 139–195, 341–373). | Test nested and symlinked private origins. No private candidates or paths may reach an unrelated briefing. Keep legitimate siblings visible. |
| P3-20 | Critical | Reproduced | Correction text flows into supervisor reasons and Stop telemetry (contradiction_memory.py 104–130, universal_stop_miner.py 915–935). | Inject synthetic private markers and verify their absence from telemetry and discovery references. Retain safe reason codes. |
| P3-21 | High | Reproduced | Change-set deduplication can discard a genuine return to a previous fingerprint (evidence_ledger.py 920–939, 1025–1059). | Replay A → B → A. Current state must be A, history must retain both transitions and an actual duplicate delivery must be idempotent. |
| P3-22 | High | Reproduced | Generic candidate deduplication ignores distinct discovery tip keys (discover.py 143–155, miner_core.py 717–727, 826–854). | Stage two different proposals and repeat both. Retain exactly two distinct proposals. Separate from trigger loss in P3-06. |
| P3-23 | High | Reproduced | A canceled native write can become successful trusted evidence (universal_stop_miner.py 1144–1164). | Exercise success, error, cancellation, denial, timeout and missing results. Only explicit success may establish a successful write. |
| P3-24 | High | Source only | PostToolUse records are scoped to workspace and session without equivalent current-objective slicing (post_tool_use.py 500–584, universal_stop_miner.py 110–182). | Run two objectives in one session and revise the second. Reject unrelated, stale and ambiguous evidence. Production impact unknown. |
| P3-25 | High | Reproduced | A successful retry can leave an earlier environmental failure blocking progress (env_platform_intel.py 362–398, objective_supervisor.py 698–717). | A verified matching retry should clear the relevant blocker. Unrelated success must leave it intact. |
| P3-26 | High | Source only | Test isolation can retain inherited production state and telemetry destinations (tests/_isolation.py 12–28, tests/conftest.py 8–29). | Before broad tests use disposable synthetic destinations. Verify unittest, pytest and wheel subprocesses leave inherited sentinel files untouched. |
| P3-27 | Medium | Reproduced | Incident lookup treats version ranges as literal values (env_platform_intel.py 307–332, 650–676). | For an advisory affecting versions below 2.0 check earlier, equal, later and unknown versions. Surface only applicable current advice. |
| P3-28 | Medium | Source only | Retiring a rule may leave its procedure marked promoted (promote_candidate.py 508–565, env_memory.py 825–855). | Promote, retire and encounter the same failure again. Preserve history without treating the retired procedure as active. |
| P3-29 | Medium | Reproduced | Blocked Discovery exits 0 in JSON mode and 2 in text mode (discover.py 176–191). | Feed the same blocked result to both formats. Require matching nonzero exit codes, parseable JSON and successful exit for allowed runs. |

## Independent audit context

P3-18 through P3-29 summarize the 19 December Codex audit. Reproduced means the auditor demonstrated the behavior offline. Source only means the auditor identified the code path without reproducing the impact. Neither label estimates production frequency. Module references are relative to agy_toolkit unless prefixed with tests/.

**Deployment evidence for P3-03 and P3-13.** The audit found two installed environments and two supervisor state locations. The registered PostToolUse interpreter lacked the hook module. Verify each registered interpreter, release identity and state root before interpreting missing evidence. Check P3-26 before running broad test suites.

## Discovery and reusable issue knowledge

**Goal** — identify known issues in advance where possible, record reliable workarounds and retrieve them when the matching problem occurs.

| Path | Current behavior | Limit of evidence |
|---|---|---|
| [Local discovery](../agy_toolkit/discover.py) | Reads goal, workspace inventory, capabilities and pending trigger. Suggests up to two alternatives from the first cached skills and a missing-ruff check. Can stage proposals for review. | Model inventory is counted. No issue-specific model research or verified remedy lookup occurs in this function. The installed file matches the checkout. |
| [Platform intelligence](../agy_toolkit/env_platform_intel.py) | Bounded source selection includes Google Cloud status, google-genai package metadata and GitHub advisories. Stores incident records. [SessionStart](../agy_toolkit/universal_session_start.py) can surface up to two advisories. | Default incident registry absent at inspection. No proof of a qualifying trigger, successful fetch or applicable incident in the production cohort. |
| [Environment memory](../agy_toolkit/env_memory.py) | Captures local failure signatures, recovery procedures, applicability boundaries and promotion history. | Primary workspace cumulative snapshot contained 46 signatures, 63 verified recovery episodes and 9 promoted procedures. Mixed provenance, outside the one-day baseline. |
| [Supervisor](../agy_toolkit/universal_stop_miner.py) | Classifies current observations, records discovery triggers and can launch external incident discovery. | Explicit alternative discovery and external incident discovery are separate paths. The former is invoked by its CLI. Neither candidate creation nor startup delivery proves use. |

**Discovery snapshot** — 10 pending files across the default CLI discovery directory, comprising 5 environmental recovery patterns, 4 advisor friction triggers and 1 supervisor redirect. No discovery proposals found in primary-workspace staging JSONL at inspection. These populations differ and may include probes. Do not infer a conversion rate or ten unresolved production issues.

For each genuine recurring issue, record a sanitized signature, affected versions and scope, source and freshness, known remedy, prerequisites, negative boundaries, verification evidence, retrieval decision and actual result. Check a similar but inapplicable case as well. Distinguish a catalogued issue, a proposed workaround, a locally verified recovery and a successful later reuse.

### Reference case for the next review

[Antigravity CLI issue 1886](https://github.com/google-antigravity/antigravity-cli/issues/1886) reports safety-review escalation on 1.5.17. The observed installation was 1.6.0. Weekly exhaustion alone cannot establish causation. Compare version, workload, monitor errors and available quota snapshots after refresh. Record missing counters as unknown. Do not infer billing from transcript counts or weaken safety checks.

The [Phase 4 Codex proposal](phase-4-codex-proposal.md) is separate from this deployment.

## Next review

1. Record the observed quota recovery, deployment revision, host version and first fresh production event. Keep the December 17 cohort separate. Mark any instrumentation changes.
2. Reconcile objectives, session records, transcript steps and hook events. Count unique objectives, conversations and decisions separately. Flag ambiguous joins and missing hooks.
3. Review eligible engineering objectives and recurring environmental failures. If neither occurs, leave the relevant question pending. Report denominators alongside outcomes.
4. Update existing IDs first. Append new issues below the last register row. Promote findings to the next deployment only after recording reproduction or production impact and a verification condition.

## Evidence log

| Date | IDs | Source and scope | Result or next action |
|---|---|---|---|
| 2026-12-18 | P3-01–04, P3-09–13 | Initial audit of deployed database, telemetry, matched transcripts, source and prior isolated checks | Preserve first-day baseline and await fresh production evidence. |
| 2026-12-18 | P3-05–08 | Installed discovery code, local inventory and source trace | Follow a genuine issue from detection through later reuse. No live model or incident fetch attempted in this review. |
| 2026-12-19 | P3-05–08, P3-14–17 | Static Discovery review | Added same-Stop overwrite scenario, source coverage, relevance, proposal lifecycle and refresh checks. No new production observations. |
| 2026-12-19 | P3-18 through P3-29, P3-03, P3-13 | Independent Codex audit supplied by user | Added nine offline reproductions and three source findings plus deployment mismatch evidence. No fixes or live validation. |

The corrective candidate covers 21 IDs. Of these, 13 are VERIFIED_OFFLINE and 8 are PENDING_LIVE_VALIDATION. Another 8 are DEFERRED. Both Python 3.11 pytest and Python 3.12 unittest passed 431 tests in disposable source copies, with zero failures or skips and unchanged inherited sentinels. The 24 additions comprise 21 corrective, two deployment and one isolation test. Included integration coverage spans three wheel tests, three Stage 8 deployment scenarios, six Stage 4 outcome and concurrency tests and twelve release gate tests. Counts overlap the full suite.

An additional installed rehearsal runs `scripts/verify-wheel.py` outside the source tree. A successful command was ingested once, while unverified work remained blocked internally. `tests/test_deployment.py` covers repeatable reconciliation, conflicting rows, incompatible schema, changed prepared configuration, preservation of unrelated hooks and retention of post-switch data. The legacy migration and rollback case in `test_outcome_stage1.py` also passed. The baseline comparison found no regressions across 30 golden tasks. The five-trial replay achieved pass@3 of 1. No model ran.

Append entries as findings arrive. Use the next P3 number, date, evidence source, cohort, observed versus expected behavior, impact, and next check. Retain closed entries with the verifying release and result.

## Corrective implementation evidence · 2.2.0rc1

The original register above retains the initial observations and tests for closure. The following table is the current disposition. All implementation references are to the uncommitted candidate on `fix/phase3-corrective-rc` from `d884286`. Test names without a file prefix refer to `tests/test_corrective.py`. A pass is synthetic. No deployment approval, live validation, cost savings or actual use is implied. Deferred rows have no code changes, new regression or verification in this assignment.

| ID | Status | Mechanism and implementation | Regression and observed result | Outstanding check |
|---|---|---|---|---|
| P3-01 | PENDING_LIVE_VALIDATION | Keyword-only derivation was detached from request form. criteria_policy and objective_guard now classify intent and retain constraints, requirements and plans. | test_intents passed with conversational negatives, implementation and diagnosis. | Review genuine request-to-criterion coverage and approved oracles. |
| P3-02 | PENDING_LIVE_VALIDATION | Empty criteria led to a silent pause. objective_supervisor bounds clarification and universal_stop_miner separates internal and emitted decisions. | test_one_clarification_is_not_completion and continuation guards passed. | Check actual continuation and user-visible response. |
| P3-03 | PENDING_LIVE_VALIDATION | Two 2.1.0 environments and split registries. The global interpreter lacked PostToolUse. deploy pins interpreter and state across files. | verify-wheel.py ingested one synthetic call through four installed hooks. | Confirm all effective scopes, payloads and actual executions after activation. |
| P3-04 | VERIFIED_OFFLINE | Schema omitted PostToolUse and aliases. host_events, hook_telemetry, agy_eval schema and CLI now agree. | test_roundtrip and test_legacy_and_ambiguous_results passed. | Compare native payload variations. |
| P3-05 | VERIFIED_OFFLINE | Preflight was misrepresented as inference. discover reports unavailable before any provider call. | test_model_unavailable_and_format_parity passed. | Research quality remains deferred. |
| P3-06 | VERIFIED_OFFLINE | A single pending slot and exclusive producer selection lost events. discover and universal_stop_miner use a locked queue and acknowledge after local processing. | test_discovery_queue passed concurrent retries and interrupted staging. | Observe multiple real producers. Processing is not remedy resolution. |
| P3-07 | DEFERRED | Verified reuse and applicability have no end-to-end evidence. | No replay of a live remedy. | Pilot with positive and near-miss cases. |
| P3-08 | DEFERRED | Cached external advisories do not enter the supervisor decision. | No new advisory integration. | Validate relevance without substituting external reports for proof. |
| P3-09 | PENDING_LIVE_VALIDATION | Fixed mandatory text and ambiguous scan failures in universal_session_start and miner_core. | test_empty_and_failed and private/pending checks passed. | Measure unrelated interruptions and actual scan failures. |
| P3-10 | PENDING_LIVE_VALIDATION | Persisted contracts lacked a bounded delivery marker. continuity validates scope, revision, watched metadata and freshness at resume. | test_checkpoint and test_resumption_boundary passed including duplicate, concurrent, corrupt and stale cases. | Verify interruption, same-thread resume and native checkpoint semantics. |
| P3-11 | PENDING_LIVE_VALIDATION | Hook counters conflated prompts with outcomes. host_events and agy_eval CLI measure observed calls, turns and latency. | Installed stats, test_conflicting_stats and serializer tests passed. Missing observations remain unknown. | Measure a fresh cohort, repeats and re-explanations separately. |
| P3-12 | PENDING_LIVE_VALIDATION | Explicit bucket selection skipped weekly constraints. quota_guard requires both reports for one provider and rejects disabled or sentinel values. | test_provider_limits and test_quota_guard passed. Old sentinel-only allowance was replaced with a denial and a two-report positive control. | Verify provider field shapes after refresh. |
| P3-13 | VERIFIED_OFFLINE | Missing evaluator package and three-hook smoke. pyproject, manifest, examples, deploy and wheel tests cover both packages and all hooks. | Three packaging tests and external deployment rehearsal passed. | Verify downloaded prerelease again. |
| P3-14 | DEFERRED | Bounded sources lack upstream issue and release feeds. | No source expansion. | Review approved sources and version boundaries. |
| P3-15 | DEFERRED | Static skill order and lint heuristic do not rank relevance. | No ranking changes. | Evaluate negative tasks. |
| P3-16 | DEFERRED | Proposal review lacks a verified remedy lifecycle. | Human approval retained. | Follow one proposal through retirement. |
| P3-17 | DEFERRED | Active callers do not establish full version-trigger coverage. | No new automatic discovery. | Trace version change and invalidation. |
| P3-18 | VERIFIED_OFFLINE | Criteria upsert retained verified state. outcome_store now invalidates proof and clears references on edits or changed plans. | test_criteria_and_plan_invalidation passed for descriptions, paths, oracle and plan. | Recheck imported history before use. |
| P3-19 | VERIFIED_OFFLINE | Equality checks missed nested roots. SessionStart, miner, corpus, promotion and quality paths use canonical containment. | test_private_descendants_and_alias and existing quarantine tests passed. | Verify local aliases and private config. |
| P3-20 | VERIFIED_OFFLINE | Free-form correction reasons leaked. objective_supervisor, Stop, hook_telemetry and discover use coded reasons and opaque references. | test_sensitive_reasons passed. | Inspect redacted live field coverage only. |
| P3-21 | VERIFIED_OFFLINE | State-only keys conflated recurrence and replay. Stop now keys the ledger transition by predecessor and suppresses identical snapshots. | test_aba passed with three transitions in A/B/A/A. | Check on fresh edits. |
| P3-22 | VERIFIED_OFFLINE | Generic empty raw-text keys collapsed proposals. miner_core and discover use content-specific keys. | test_distinct_proposals retained two and added zero on retry. | Monitor staging. |
| P3-23 | VERIFIED_OFFLINE | Absence of an error implied success. host_events, post_tool_use and Stop require explicit success. | test_terminal_outcomes, test_cancelled_native_transcript and conflicting-result cases passed. | Confirm native terminal spellings. |
| P3-24 | PENDING_LIVE_VALIDATION | Session-wide evidence crossed tasks. PreToolUse pins call identity and argument digest and PostToolUse and Stop check objective and criteria epoch. | test_delayed_delivery_and_revision, test_mismatched_and_denied_calls and concurrent identity cases passed. | Confirm call IDs and dispatch coverage per tool. |
| P3-25 | VERIFIED_OFFLINE | Reverse scan ignored successful matching retries. env_platform_intel and objective_supervisor scope recovery to verified matching commands. | test_recovery passed for matching and unrelated success. | Observe environmental retries with complete command identity. |
| P3-26 | VERIFIED_OFFLINE | Inherited defaults, flat discovery and temporary path caching escaped isolation. tests/_isolation, conftest, test imports, wheel fixtures and demo now isolate state. | test_sentinels, external runner sentinels and wheel checks passed. | Keep CI restricted to synthetic state. |
| P3-27 | DEFERRED | Incident lookup compares ranges literally. | No range engine added. | Test boundaries before enabling advisory use. |
| P3-28 | DEFERRED | Retirement can leave procedure promotion state active. | No lifecycle migration. | Verify retirement and later retrieval. |
| P3-29 | VERIFIED_OFFLINE | JSON formatting bypassed the blocked exit. discover returns 2 on either format. | test_model_unavailable_and_format_parity passed both denial and success. | None for the offline CLI. |
