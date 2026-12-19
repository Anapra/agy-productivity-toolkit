# Phase 4 proposal — Codex integration

**Proposed only · 19 December 2026**. Proceed with the [Phase 3 corrective work](phase-3-corrective-handoff.md) offline. Limit shared foundations to what the corrections require. Keep live provider integration deferred.

## Decision after the knowledge pilot

Keep Codex integration optional. Use the [29-issue tracker](phase-3-deployment-tracker.md) to prepare the corrected candidate now. Evaluate it against real engineering work after the weekly reset. Prioritize objective activation, evidence capture and telemetry quality before attributing changes in user effort to the supervisor. Keep deliberate pilot sessions out of production metrics.

## Pilot results · 19 December 2026

The separate WSL pilot contains an index and two paired Markdown and JSON records. The pilot used explicit prompts. It tests file-based knowledge reuse relevant to P3-07 and P3-16. Neither tracker item is closed.

| Question | Evidence | Conclusion |
|---|---|---|
| Can the knowledge survive a session? | Both records parsed, index references resolved and metadata matched. Four WSL and 19 quota source URLs were represented in both formats. | Storage and structural consistency passed. Source accuracy needs separate assessment. |
| Can another Codex session find a remedy? | A reported fresh session matched paraphrased sandbox symptoms to WSL-CODEX-001 and returned the scoped-project workaround without new external research. | Prompted retrieval demonstrated once. No measured savings or model comparison. |
| Can the record change as evidence improves? | Independent reproduction preceded authorized removal of an unused WSL link. The Windows target was preserved. Workspace-write checks passed from home and the pilot directory. The same ID now records resolved_locally, two revisions, the earlier workaround and reopening conditions. Both quota file hashes were unchanged during validation. | Local lifecycle update passed. No upstream fix established. Keep required links intact. |
| Can a finding remain unresolved? | AGY-QUOTA-001 distinguishes reports about 1.5.17 from limited observations on 1.6.0. Disabled efficiency reminders and possible safety-review overhead are separate hypotheses. | Record remains active. No confirmed local cause, verified remedy or quota savings. |

## Remaining verification

1. **Cross-agent retrieval after refresh.** Start a new AGY conversation in the pilot root. Supply symptoms only, with no IDs or prior answers. Require both matching records, file evidence, local status, limits and a safe next action. Reject an expired AWS token as unrelated. Flag stale versions for revalidation. Record misses and any external lookup. A read-only prompt cannot establish automatic retrieval.
2. **Phase 3 production evidence.** Observe real post-reset objectives, eligible tool outcomes, explicit prompts, interruptions, startup latency and recovery events. Separate eligible opportunities from successful reuse. Keep quota attribution unknown if comparable counters are unavailable.
3. **Discovery lifecycle.** Demonstrate automatic detection, distinct trigger retention, relevant research, review, later retrieval and retirement after a version change. Check that a near match from another workspace cannot expose private context.
4. **Integration feasibility.** Verify host events, compaction, duplicate suppression, cross-host handoff and provider failures in isolated tests only after the Phase 3 review. Compare time, calls and user effort with and without retrieval on comparable tasks.

Stop the pilot after the manual AGY check. Base the implementation decision on gaps supported by the Phase 3 review. Keep speculative enhancements separate from release defects.

## Integration options after review

- **Research** — isolate a read-only Codex worker from the process that validates and stores findings. Check local knowledge first. Limit external queries to public, sanitized terms. Budget calls and suppress recursive discovery.
- **Evaluation** — assess the existing command judge in agy_eval/judge.py with synthetic traces. Separate final structured responses from execution events. Keep judgments advisory.
- **Host support** — verify installed hook payloads before mapping prompts, permissions, tool results, compaction and stops. Preserve host, workspace, session and objective identity. Never transfer approvals between hosts.
- **Continuity** — hand off bounded objective state and evidence references. Recheck repository state before resuming. Never replay actions blindly after a partial failure.

Proceed only if retrieval beats repeated investigation, stale and unrelated matches are rejected, and no sensitive content crosses scopes. Manual retrieval demonstrates feasibility only. Automatic retrieval, provider switching and live hook compatibility remain untested.
