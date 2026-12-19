# Prepare 2.2.0rc1 for Phase 3 deployment review

Target `main` from `fix/phase3-corrective-rc`. Base at the start of review was `d884286d5b4fac5260419e883552e31bef073094`. This change does not switch installed hooks or publish a release.

## Scope

- P3-26 isolates both runners and subprocesses before runtime imports.
- P3-03 and P3-13 include the installed evaluator and all four hooks. The [deployment guide](phase-3-deployment.md) covers backup, explicit state reconciliation, health checks and rollback.
- P3-09, P3-19 and P3-20 protect private trees and correction text and remove mandatory startup interruptions.
- P3-04, P3-11, P3-23 and P3-24 correlate host events, track missing outcomes and distinguish prompt policy from execution.
- P3-18, P3-21 and P3-25 invalidate obsolete proof, retain repeated transitions and scope recovery to the failing command.
- P3-01, P3-02 and P3-10 classify requests, separate termination from completion and restore bounded context.
- P3-05, P3-06, P3-12, P3-22 and P3-29 preserve independent triggers, require both provider reports and report unavailable research consistently.

The [issue register](phase-3-deployment-tracker.md#corrective-implementation-evidence--220rc1) records regression names and remaining acceptance work. P3-07, P3-08, P3-14–17, P3-27 and P3-28 remain deferred. No automatic rule promotion, provider switching, live research or compaction detection.

## Evidence for reviewers

Run the isolated suites on Python 3.11 and 3.12 and compare the unchanged baseline to deterministic golden replay. See the [handoff](phase-3-corrective-handoff.md) for local results. Review terminal status conflicts, concurrent migration, legacy input, untrusted paths and trigger retries. Check that the CI artifact contains both distributions, release notes, scorecards, commit and checksums. The Gemini judge requires separate manual opt-in on main.

## Delivery conditions

Recheck the base, permissions, tag availability, protection rules and checks on the exact PR head. Obtain required reviews and merge authorization. Verify main CI and build from the verified merge commit. Publish a GitHub prerelease only after separate authorization. Download and check each asset and repeat the installed rehearsal. Keep WSL unchanged pending separate approval, conflict resolution and a verified backup. After quota recovery, distinguish pilot sessions from real work and mark unknown observations explicitly.
