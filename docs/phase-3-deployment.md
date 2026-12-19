# Phase 3 WSL deployment and recovery

## Candidate evidence

The read-only inventory found two Python environments carrying the same 2.1.0 metadata. The global command and evidence hooks used the environment missing PostToolUse. User SessionStart and Stop used another interpreter and an explicit state override. The default supervisor directory also contained historical state. No production database was opened for migration. Treat the global, user and every applicable workspace registry as one deployment. Check host precedence and workspace overrides manually before proceeding.

## Offline verification

1. Start from a reviewed, clean main commit after merge and required CI checks. Confirm the tag is unused and the distribution and runtime versions match. Build with Python 3.11 or 3.12 and the project build requirements. Use a fresh output directory.
2. Run the isolated suites, deterministic replay, baseline comparison and public report. Use the CI manifest, exact commit and independent trusted digest to identify the wheel. Keep temporary and production state out of release assets.
3. Run `python3 scripts/verify-wheel.py "$WHEEL" "$EXPECTED_SHA256"`. This creates an isolated venv, installs without indexes and runs synthetic split-registry migration, four hooks, evaluation, health and rollback. The same check is required on freshly downloaded GitHub assets after authorized publication.

## Production procedure requiring separate authorization

Stop all host sessions and background writers. Preserve both prior environments, all original state roots and every applicable registration file. Use an empty, private directory outside all workspaces for the release and a new sibling bundle for backups. Never point the new venv at an existing runtime. Supply the actual verified paths locally. Keep shell tracing disabled. The commands below assume two registries and two roots. Repeat the flags for other active registries or additional roots.

```bash
set -euo pipefail
umask 077
test ! -e "$VENV"
test ! -e "$BUNDLE"
printf '%s  %s\n' "$EXPECTED_SHA256" "$WHEEL" | sha256sum -c -
python3 -m venv "$VENV"
"$VENV/bin/python" -I -m pip install --no-deps --no-index "$WHEEL"
python_bin="$VENV/bin/python"
registries=(--config "$GLOBAL_HOOKS" --config "$USER_HOOKS" --bundle "$BUNDLE")
artifact=(--wheel "$WHEEL" --sha256 "$EXPECTED_SHA256")
"$python_bin" -I -m agy_toolkit.deploy prepare "${registries[@]}" "${artifact[@]}" --source "$DEFAULT_STATE" --source "$EXPLICIT_STATE"
```

Preparation takes SQLite online backups and copies other durable files into separate private snapshots. It checks integrity and foreign keys, compares logical SQLite dumps and requires exact agreement for overlapping workspace trees. Disjoint workspaces can coexist. The deployment accepts supervisor schema 3 with the required columns. Older databases require a separately reviewed upgrade on copies. Missing files, symlinks, inconsistent schemas, different rows, ambiguous duplicate handlers or changes after preparation stop the switch. Preserve a conflicting bundle for diagnosis. Resolve conflicts by reviewing provenance on offline copies with the owner. Never select a winner by row count. Start a fresh preparation with reviewed sources. No automatic row merge or destructive legacy rollback is included.

Review each original and activated configuration locally, including matcher coverage. The sample PreToolUse matcher covers run_command. Other native events depend on host registration. Do not widen auto-approval. Keep the host stopped across the following operations. Run activation only after explicit authorization.

```bash
"$python_bin" -I -m agy_toolkit.deploy activate "${registries[@]}" "${artifact[@]}"
"$python_bin" -I -m agy_toolkit.deploy health "${registries[@]}" "${artifact[@]}"
```

The switch locks all registries in order and atomically replaces each file. Multiple files are not a single filesystem transaction. Failed writes or a failed post-switch health check trigger restoration. After a crash keep writers stopped and run rollback. Health checks compare the wheel digest, installed module contents and package version, the planned interpreter, all four commands and the state tree. Export `AGY_SUPERVISOR_STATE_DIR="$BUNDLE/state"` for separately launched maintenance commands in the activated environment. Check evaluation and approved commands using the exact release interpreter. Do not assume older status scripts or shell PATH select this release.

## Rollback

Quiesce writers again. Retain the activated state and all snapshots with restrictive permissions. If a registry changed unexpectedly, stop and compare it with the prepared originals before proceeding.

```bash
"$python_bin" -I -m agy_toolkit.deploy rollback "${registries[@]}"
```

Verify original registrations and previous state settings, including any shell overrides. The new state remains in the bundle. Reconcile subsequent records offline before any later retry. Rollback restores the previous routing, including its known limitations. No state is discarded or replayed into an older schema.

## Live acceptance after quota recovery

Observe actual host payloads and decisions in a separate smoke window. Verify matched calls, write outcomes, permission prompts and denial, continuation limits, user-confirmed criteria, a genuine recovery and explicit same-thread resume. Keep native compaction detection disabled pending observed semantics. Measure a separate fresh workload window with unique objectives, user turns, matched permission outcomes and startup p50/p95 with sample counts. Classify repeats and re-explanations only where observed. Record unknowns. Compare like versions and cohorts. No background model, judge, external research or automatic promotion is required.
