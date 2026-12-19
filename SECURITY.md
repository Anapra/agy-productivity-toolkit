# Security Architecture & Known Boundaries

This toolkit runs inside agent lifecycle hooks (`SessionStart`, `PreToolUse`, `PostToolUse`, `Stop`) and isolated model benchmark subprocesses. It prioritizes **fail-closed defaults** and **human-supervised governance** rather than unconstrained autonomy.

---

## 1. Command Auto-Approval (`agy_toolkit/auto_approve_command.py`)

`PreToolUse` evaluates `run_command` tool calls via `evaluate_command_with_rule(command, payload)` and defaults to `{"decision": "ask"}` unless every validation layer passes:

1. **Strict Deny-List (`STRICT_DENY_PATTERNS` -> `force_ask`):**
   - Immediately forces human confirmation for destructive or privileged operations (`rm`, `unlink`, `shred`, `truncate`, `drop database`, `mkfs`, `dd`, `chmod`, `chown`, `kill`, `pkill`, `find -delete/-exec`, Python `shutil.rmtree` / `os.remove` / `subprocess.*` / `eval` / `exec`, destructive `git reset/clean/checkout ./restore ./branch -D/push --force`, `terraform apply/destroy`, `gcloud ... delete/destroy`).
2. **Sensitive File & Secret Path Blocking (`force_ask`):**
   - Denies shell inspection of `.env`, `.env.*`, `oauth_creds.json`, `google_accounts.json`, `*credentials*.json`, `*secret*`, `id_rsa`, `id_ed25519`, `.pem`, `.key`, `.p12`, `.pfx`, and `.7z` archives.
3. **Shell Meta-Character, Subshell & Redirect Guard (`ask` / `force_ask`):**
   - Rejects unquoted command chaining (`&&`, `||`, `;`, `&`), command substitutions (`$(...)`, backticks), process substitutions (`<(...)`), multi-line scripts, and unsafe file redirects (`>`, `>>`, `<`), permitting only `2>&1` and `> /dev/null` / `> /tmp/*.log`.
4. **Glob Wildcard Guard (`_check_segment_paths`):**
   - Blocks unquoted shell globbing (`*`, `?`, `[`) on path arguments (e.g., `cat priv*/notes.md` or `cat .env*`) while preserving safe `find` predicate patterns (e.g., `find . -maxdepth 1 -name '*.md'`).
5. **WSL2 Host-Filesystem Guard:**
   - Forces confirmation on any path targeting Windows host mounts (`/mnt` or `/mnt/*`) from WSL2 environments.
6. **Strict `shlex` Allowlist:**
   - Only pre-approved read-only utilities (`ls`, `head`, `tail`, `wc`, bounded `cat`, bounded `find`/`grep`, read-only `git status/diff/log/show/rev-parse`, `terraform plan` / `terraform validate`, `python3 -m unittest`, and explicit read-only flags on bundled toolkit scripts) return `{"decision": "allow"}`.
   - Blanket `python3 *.py`, `python3 -c`, `pytest`, and mutating toolkit flags (`--promote`, `--reject`, `--retire`, `--force`) are **never** auto-approved.

---

## 2. Private Workspace Quarantine (`AGY_PRIVATE_DIR`)

Set `AGY_PRIVATE_DIR` (defaults to `<AGY_WORKSPACE_ROOT>/private-workspace`) to isolate sensitive workspaces across all layers:

- **`PreToolUse`:** Commands launched from outside `AGY_PRIVATE_DIR` cannot auto-read inside it (including `../private-workspace`, `${HOME}/private-workspace`, `~`, or ancestor directory traversals like `find /home -maxdepth 3` or `grep -r`).
- **`SessionStart`:** Staging candidates belonging to `AGY_PRIVATE_DIR` are never surfaced inside root or sibling workspace sessions; only an aggregate count notice is displayed.
- **Corpus Builder & Quality Reporter:** `build_miner_corpus.py` and `learning_quality_report.py` exclude `AGY_PRIVATE_DIR` transcripts and stats unless explicitly invoked inside that directory.

---

## 3. Secret Scrubbing & Zero-PII Telemetry

- **Candidate Staging Scrubbing (`miner_core.py`):** Before writing user corrections or prior agent excerpts into `.agents/staging/candidates.jsonl`, `SECRET_INPUT_PATTERNS` rejects or redacts API keys (`sk-*`, `sk-ant-*`, `AIza*`, `ghp_*`, `apify_api_*`, JWTs, Bearer tokens, and embedded URL credentials `user:pass@host`).
- **Telemetry Whitelist (`hook_telemetry.py`):** Emits strictly allowlisted scalar metrics (`ts`, `hook`, `workspace` opaque in v2, `duration_ms`, `ok`, `decision`, `rule_id`, `staged_count`, `timed_out`) written with `0600` permissions and atomic size rotation (`10 MiB`). Raw prompts, shell commands, transcript content, and file paths are stripped.

---

## 4. Benchmark Isolation & Known Boundaries

- **Benchmark Workspace & Hook Isolation (`AGY_DISABLE_HOOKS=1` + Sanitized Env):** `eval_models.py` runs each `(model, task)` attempt inside a fresh disposable `tempfile.mkdtemp()` directory cleaned up in `finally` (isolating workspace mutations cleanly across fallback retries), strips non-essential host environment variables by default (`_build_sanitized_env()`), and sets `AGY_DISABLE_HOOKS=1` so `SessionStart`, `PreToolUse`, and `Stop` immediately exit cleanly without polluting live state or telemetry.
- **Optional OS-Level Containment (`--isolation agy-sandbox|unshare-net`):** A `mkdtemp()` directory alone isolates files in the working tree rather than host paths outside it. When stronger OS containment is desired, pass `--isolation agy-sandbox` (verified on `agy 1.5.19` under WSL2) or `--isolation unshare-net` (POSIX user/network namespace isolation via `/usr/bin/unshare`, where kernel unprivileged user namespaces are permitted).
- **Unattended Execution Modes:** `--dangerously-skip-permissions` in `eval_models.py` is restricted via `CATEGORY_ALLOWED_MODES` strictly to disposable execution categories (`python_impl`, `terminal_debugging`) inside temporary `mkdtemp()` directories—never for read-only or general workspaces.
- **Known Limitations:**
  - `auto_approve_command.py` governs `run_command` tool calls initiated by the agent; it does not intercept interactive commands typed directly by the user in a shell.
  - File locking relies on POSIX `fcntl.flock` (Linux/WSL2/macOS). Native Windows without WSL2 requires adapting the file-lock wrapper.
  - Pattern-based secret scrubbing is defense-in-depth; always configure `.gitignore` and OS file permissions to prevent secrets from entering tracked files.

## Corrective candidate boundary

Runtime v2 telemetry uses opaque, deterministic identifiers. Treat them as linkable local data. Restrict access to the CLI home and supervisor root. Never share raw traces, checkpoint files, SQLite snapshots or hook configurations. Publish only synthetic replay scorecards after the artifact audit. Session-start candidates are untrusted suggestions. Human approval is required for promotion. A host stop, an allow decision or a successful hook does not prove that a tool executed.

Use the [offline deployment procedure](docs/phase-3-deployment.md) to pin the interpreter and supervisor root across every registry. Keep the prepared bundle and installed environment outside the workspace, owned by the deploying user. Quiesce writers when backing up, activating or rolling back. The release manifest must be obtained through a trusted, independently verified release channel. A locally computed checksum alone cannot establish provenance.
