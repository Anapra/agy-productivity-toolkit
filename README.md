# AGY — AI Engineering Productivity & Continuous Improvement Framework

*Observe → Learn → Evaluate → Approve → Improve. A human-governed engineering system that reduces workflow friction, learns from corrections, and verifies outcomes with evidence.*

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-06b6d4?style=flat-square&logo=python&logoColor=white)](#quickstart)
[![Runtime Dependencies](https://img.shields.io/badge/Runtime%20Dependencies-0%20(core)-2dd4bf?style=flat-square)](#quickstart)
[![CI](https://github.com/Anapra/agy-productivity-toolkit/actions/workflows/ci.yml/badge.svg)](https://github.com/Anapra/agy-productivity-toolkit/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-30363d?style=flat-square)](LICENSE)

AGY is a personal engineering productivity and continuous-improvement framework for AI-assisted software work. It is built around the Antigravity/Gemini CLI workflow, but its core ideas are explicit evidence, durable workspace context, governed learning, and human control—not autonomous self-modification.

## The improvement loop

```mermaid
flowchart LR
  O[Observe] --> L[Learn] --> E[Evaluate] --> A[Approve] --> I[Improve] --> O
```

| Stage | What AGY does |
|---|---|
| **Observe** | Loads workspace context and records lifecycle, command-gate, and tool-execution evidence. |
| **Learn** | Detects corrections, recurring friction, contradictions, and reusable environment procedures; drafts candidates with provenance and secret redaction. |
| **Evaluate** | Checks objectives and criteria against runtime evidence, tests, fingerprints, policy invariants, and deterministic evaluation fixtures. |
| **Approve** | Requires explicit human approval before durable rules or expected-behavior oracles become authoritative. |
| **Improve** | Carries approved context and verified procedures into future sessions while preserving an auditable record of what changed and why. |

## Core capabilities

- **Workspace intelligence:** workspace-aware context loading, private-directory boundaries, and rule delivery without mixing unrelated project state.
- **Governed learning:** correction mining, candidate deduplication, contradiction tracking, and explicit promote/reject/retire decisions.
- **Outcome supervision:** durable objectives, criterion readiness, evidence provenance, behavioural verification, and fail-closed handling of ambiguity.
- **Runtime evidence:** lifecycle capture correlates tool invocations, test assertions, supported side effects, exceptions, and implementation/test fingerprints.
- **Engineering evaluation:** `agy_eval` provides deterministic replay, trace statistics, invariants, regression diffs, scorecards, and optional LLM judging.
- **Supporting model intelligence:** model evaluation and routing remain available as supporting capabilities; they are not the framework's governing purpose.

## Outcome verification and trust boundary

A successful command, a passing-test count, or the presence of test source is not by itself proof that a requested change works. Behavioural completion requires an explicitly approved expected-behaviour oracle bound to the relevant criterion, plus runtime evidence connecting the exact target invocation to a passing return-value assertion, supported side effect, or expected exception in the original opt-in instrumented pytest invocation (`agy_toolkit.pytest_evidence_plugin`). `PostToolUse` binds the report to the host tool call and session. The verifier checks complete implementation/test fingerprint sets; the Evidence Ledger and Outcome Store bind aggregate fingerprints to persisted evidence and reject replayed events. Ambiguous or unsupported analyses fail closed.

This is a **cooperative same-user runtime trust model**, not an isolation boundary or cryptographic attestation. Agent- or workspace-authored tests run with the user's OS privileges and are not independent authorities. A malicious same-user process could alter files or local state, forge reports, or access available credentials. Use an independently controlled runner and/or human review when adversarial code is in scope. Runtime behavioural instrumentation currently supports Python pytest workspaces; unsupported or uninstrumented verification remains unresolved and cannot authorize completion.

## Evidence and validation

| Evidence | Result | Interpretation |
|---|---:|---|
| Historical prompt-friction baseline | **47.3% (52/110)** | Pre-intervention `PreToolUse` confirmation friction from the original measured sample. |
| Post-deployment prompt-friction rate | **Not yet measurable** | The available telemetry snapshot ends at `2026-12-15 05:26:08 UTC`, before the candidate deployment commit at `2026-12-15 15:19:28 UTC`. No after-rate is claimed. |
| v2.0.0 test suite | **74 tests** | Earlier baseline suite. |
| Phase 3 validation milestone | **195 tests** | Intermediate Phase 3 suite count. |
| Historical Outcome Supervisor PR | **407 tests passed** | GitHub Actions passed the full suite on Python 3.11 and 3.12, along with wheel, benchmark, demo, and privacy-scan checks. |

The old `47.3%` baseline and the current telemetry aggregate are not directly comparable as a before/after result: the available trace predates the Outcome Supervisor deployment. AGY will publish a post-change rate only after a trace window containing post-deployment `PreToolUse` events is available.

## `agy_eval` — engineering evaluation

Run from the repository root:

```bash
python -m agy_eval --help
python -m agy_eval run --suite evals/golden
python -m agy_eval stats --trace /path/to/hooks.jsonl --json
python -m agy_eval check --trace /path/to/hooks.jsonl --json
```

The commands cover `run`, `check`, `stats`, `diff`, `report`, `baseline`, and `calibrate`. Golden replay is deterministic and zero-token by default. Live runs consume agent quota and must be explicitly selected. LLM-as-a-judge is a separate opt-in; the default evaluation path does not call a model. See [docs/agy-eval.md](docs/agy-eval.md) for command options, invariants, policy fields, and known limits.

## Quickstart

Python 3.11 or newer is required. The core runtime uses the Python standard library. The test suite invokes pytest for its opt-in runtime-evidence tests, so install pytest as a **test-only** dependency before running it:

```bash
git clone https://github.com/Anapra/agy-productivity-toolkit.git
cd agy-productivity-toolkit
python3 -m pip install pytest
python3 -m unittest discover -s tests -v
python3 -m agy_eval run --suite evals/golden
bash examples/run_demo.sh
```

`pytest` is not a runtime dependency of the toolkit. GitHub Actions installs it only in the test environment. The optional Gemini judge provider has its own separate `google-genai` requirement; it is not needed for deterministic replay or the core runtime.

## Public source versus local deployment

**Public in this repository:** Python source, tests, synthetic evaluation fixtures, documentation, workflow templates, and GitHub Actions configuration.

**Local to each deployment and not part of the public source release:** installed wheels and virtual environments, host `hooks.json` registrations, machine-specific paths, environment overrides, `AGY_SUPERVISOR_STATE_DIR`, local databases/checkpoints, real telemetry, transcripts, private workspace contents, and credentials.

The repository describes the software and provides examples; it does not publish or reproduce a user's live installation. The source entrypoint for PostToolUse evidence capture is `python3 -m agy_toolkit.post_tool_use`; register it only where the host exposes the required payload and hook contract. Hook registration is host-specific. Review [docs/outcome-supervisor-stage0.md](docs/outcome-supervisor-stage0.md), [docs/telemetry-schema.md](docs/telemetry-schema.md), and [SECURITY.md](SECURITY.md) before adapting hooks. Preserve existing host configuration and verify each lifecycle hook against the actual host contract. Do not assume that copying a sample `hooks.json` configures a production runtime safely.

## Current limits and next deployment work

- Behavioural verification is currently instrumented for Python pytest projects; other test frameworks remain unresolved rather than being treated as verified.
- `agy_eval` cannot measure token cost from traces that do not contain token/cost fields; its current cost signal is a tool-call proxy. Some invariants remain `na` until the required telemetry fields exist.
- The post-deployment prompt-friction delta is pending a valid post-deployment telemetry window.

## Corrective candidate 2.2.0rc1

The [deployment guide](docs/phase-3-deployment.md) covers the isolated wheel rehearsal, split hook registries, state reconciliation, health checks and rollback. Review the [tracker](docs/phase-3-deployment-tracker.md) for test evidence and remaining live checks. The installed wheel supports `agy-eval` and `python -m agy_eval`. Supply a separate golden suite directory when running outside the checkout.

The four hooks now emit versioned events. Startup gives optional review notices. The supervisor preserves explicit constraints, issues bounded clarification for missing criteria and keeps host termination separate from verification. Same-session recovery hints contain no raw request. Automatic compaction detection is disabled. Discovery remains deterministic. Its model option reports unavailable without starting a provider.

## Repository map

```text
agy-productivity-toolkit/
├── agy_toolkit/      # Runtime hooks, objective supervision, evidence, learning, and verification
├── agy_eval/         # Deterministic evaluation CLI and regression checks
├── evals/            # Baselines, calibration labels, and adversarial golden fixtures
├── docs/             # Evaluation, stage notes, telemetry schema, and security guidance
├── examples/         # Synthetic samples and isolated demo
└── tests/            # Regression suites across runtime, evidence, lifecycle, and evaluation
```

## Release history

- **v2.1.0 — Phase 3:** quota guard hardening, Goal/Workspace intelligence, and live runtime activation. See [CHANGELOG.md](CHANGELOG.md).
- **v2.0.0 — Phases 1–2:** canonical virtual-environment runtime, externalized state, routing reliability, and the zero-LLM environment failure-to-procedure pipeline.

Licensed under the [MIT License](LICENSE).
