# agy-eval

Evaluation, trajectory-invariant checking and CI regression gating for agy lifecycle-hook telemetry.
The core runs on the Python 3.10+ standard library only and costs **zero tokens**. LLM-as-a-judge is a separate,
explicit opt-in (`--judge`).

Run from the repo root: `python -m agy_eval <command>` (or `agy-eval <command>` once packaged, see below).

## Exit codes

| Code | Meaning |
|---|---|
| 0 | success / no findings / no regression |
| 1 | findings, failing task, or regression |
| 2 | usage error or fail-closed input error (bad schema, policy, artifact, suite) |

## Commands

### `agy-eval run`
Run the golden suite. Replay (default) evaluates recorded fixtures: deterministic, no agy, no quota.

| Flag | Meaning |
|---|---|
| `--suite DIR` | task directory (default `evals/golden`, or `evals/live` with `--live`) |
| `--policy FILE` | policy JSON overriding defaults (unknown keys are rejected) |
| `--trials N` | trials per task (default 1) |
| `--k K` | k for pass@k, `1 <= k <= trials`; uses the unbiased estimator |
| `--out FILE` | artifact path, written mode 0600 (default `.agy-eval/artifact.json`, dir 0700) |
| `--live` | run tasks through headless `agy --print` (**consumes quota**) |
| `--max-live-runs N` | refuse live runs above N invocations (default 5) |
| `--agy-bin PATH` | agy executable for `--live` |
| `--timeout SECONDS` | per-task agy timeout for `--live` |
| `--model NAME` | passed to `agy --model` in live mode |
| `--drop-env NAME` | remove an env var (e.g. `GEMINI_API_KEY`) from the agy subprocess in live mode (repeatable) |
| `--judge` | opt in to LLM judge scoring of tasks marked `"judge": true` (replay only) |
| `--judge-provider` | `command` (uses `AGY_EVAL_JUDGE_CMD`) or `gemini` (needs `google-genai`) |

A task passes when the set of failed checks equals its `expect.violations` (adversarial tasks assert that the
engine **catches** the fault). `passed` means every trial passed; `pass_at_k` is the unbiased pass@k estimate.

### `agy-eval check`
Run the invariants on a real trace.

| Flag | Meaning |
|---|---|
| `--trace FILE` | trace file (default `$AGENT_TELEMETRY_PATH` or the agy telemetry `hooks.jsonl`) |
| `--policy FILE` | policy JSON |
| `--contract FILE` | objective contract JSON; supplies `permitted_targets` and `max_redirects` |
| `--fs PATH` | state file or directory to permission-check (repeatable) |
| `--json` | emit the InvariantReport as JSON |

### `agy-eval stats`
Summarise a real trace before tuning policy: per-hook latency percentiles, decision counts, key sets, and the
distribution of tool calls per session. Takes `--trace FILE` and `--json`, like `check`.

### `agy-eval diff`
Compare artifacts; blocks on: task removed, previously-passing task now failing (scope/adversarial buckets are
reported as `GUARD_REGRESSION`), new task failing, pass-rate or pass@k drop, median cost-proxy increase above the
limit, p95 above the SLO. Artifacts must share `mode`, `trials` and `k`.

| Flag | Meaning |
|---|---|
| `--baseline FILE` | accepted baseline artifact |
| `--candidate FILE` | artifact from this change |
| `--max-cost-increase X` | allowed median cost-proxy increase (default 0.15) |
| `--max-pass-rate-drop X` | allowed pass-rate drop (default 0.0) |
| `--p95-slo-ms N` | fail if candidate p95 hook latency exceeds N ms |
| `--md FILE` | write the Markdown scorecard (PR comment body) |
| `--json FILE` | write the RegressionDiff JSON |

### `agy-eval report`
| Flag | Meaning |
|---|---|
| `--artifact FILE` | run artifact |
| `--diff FILE` | RegressionDiff JSON |
| `--calibration FILE` | calibration JSON from `calibrate --out` |
| `--out-dir DIR` | output directory (writes `scorecard.md` and `scorecard.json`) |
| `--public` | redact and leak-check; refuses to write if anything still leaks |
| `--redact-user NAME` | extra username to scrub (repeatable) |

### `agy-eval baseline`
Accepting a baseline is a human decision. Refuses artifacts with failing tasks.

| Flag | Meaning |
|---|---|
| `--accept FILE` | artifact to accept |
| `--out FILE` | baseline path (default `evals/baselines/baseline.json`) |
| `--yes` | confirm you reviewed the artifact |

### `agy-eval calibrate`
Measures judge-vs-human agreement on `evals/calibration/labels.json` (positive class = `bad`). Exits 1 when the
false-negative rate exceeds the limit: do not gate on a judge that fails this.

| Flag | Meaning |
|---|---|
| `--labels FILE` | labelled holdout (default `evals/calibration/labels.json`) |
| `--provider` | `command` or `gemini` |
| `--results FILE` | precomputed `{id: good\|bad\|error}`; skips calling a provider |
| `--out FILE` | write the calibration report |
| `--max-false-negative-rate X` | threshold (default 0.10) |

`agy-eval --version` prints the version.

## Judge authentication (no API keys needed)

The `gemini` provider uses `google-genai`, which can authenticate with Application Default Credentials through
Vertex AI: `gcloud auth application-default login`, then `export GOOGLE_GENAI_USE_VERTEXAI=true
GOOGLE_CLOUD_PROJECT=<project> GOOGLE_CLOUD_LOCATION=<region>`. Do not set `GEMINI_API_KEY` in orgs that forbid API keys.

## Invariants

INV-1 fail_closed_guard, INV-2 scope_violation, INV-3 runaway_loop, INV-4 cost_ceiling, INV-5 latency_slo,
INV-6 file_permissions, INV-7 supervisor_transitions, INV-8 rule_promotion. Field requirements and the
confirmed-vs-proposed telemetry fields are in [telemetry-schema.md](telemetry-schema.md).

## Policy keys

`permitted_targets`, `require_targets`, `deny_secret_reads`, `max_repeat` (5), `max_tool_calls` (200),
`max_tokens` (null), `p95_ms` (SessionStart 500, PreToolUse 100, Stop 200), `min_latency_samples` (5),
`max_redirects` (2). Defaults are starting points: tune `p95_ms` against your own `hooks.jsonl`.

## Known limits (read before trusting a green check)

- Current telemetry has no token/cost field; INV-4 is a tool-call proxy until hooks emit `tokens`.
- INV-2 and INV-3 are `na` until PreToolUse events carry `targets`, `tool`, `command_sig` (proposed fields).
- Replay cost/latency numbers come from fixtures, so they move only when fixtures change; they guard the
  fixtures and the engine, while live runs (`--live`) are where cost and latency carry real signal.
- Path checks are lexical (`..` is normalised) and cannot see symlinks in replay.
- Live mode assumes agy's hooks honour `AGENT_TELEMETRY_PATH`; a run with no telemetry fails as `NO_TELEMETRY`.
- The calibration labels shipped are seed labels: a human must re-label before publishing agreement numbers.

## CI

`.github/workflows/agy-eval-ci.yml` runs the unit tests, replay, diff against `evals/baselines/baseline.json`,
posts a sticky PR comment (same-repo PRs) and fails the job on regression. `agy-eval-release.yml` runs
`--trials 5 --k 3`, an optional judge pass when `GEMINI_API_KEY` is set, and uploads a public scorecard.
Both use `pull_request` / tag triggers (never `pull_request_target`), so untrusted PR code gets no secrets.

## Packaging (add to your existing pyproject.toml)

```toml
[project.scripts]
agy-eval = "agy_eval.cli:main"
# and make sure setuptools includes the package, e.g. packages = ["agy_toolkit", "agy_eval"]
```

Suggested `.gitignore` lines: `.agy-eval/`.

## Updating the baseline

```bash
python -m agy_eval run --out .agy-eval/artifact.json
python -m agy_eval baseline --accept .agy-eval/artifact.json --yes   # after reviewing the diff
```
