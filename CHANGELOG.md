# Changelog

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
