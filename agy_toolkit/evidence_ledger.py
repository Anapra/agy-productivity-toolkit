"""Verification Evidence Ledger, Change-Set Fingerprinting & Provenance Engine (Stage 2, stdlib-only)."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import subprocess
import time
import uuid
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any

from agy_toolkit.outcome_store import CriterionState, OutcomeStore, OutcomeStoreError, RevisionConflictError
from agy_toolkit.evidence_envelope import (
    EvidenceEnvelope,
    EvidenceProvenance,
    fingerprint_workspace,
    new_evidence_id,
    stable_fingerprint,
)


class VerificationLevel(IntEnum):
    COMMAND_EXECUTED = 1
    COMMAND_EXITED_ZERO = 2
    TEST_EXECUTED = 3
    TARGET_EXERCISED = 4
    BEHAVIOUR_CHECKED = 5
    DEFECT_DISCRIMINATED = 6

    # Backwards-compatible aliases preserving strict monotonic hierarchy
    TESTS_EXECUTED = TEST_EXECUTED
    BEHAVIOUR_EXERCISED = TARGET_EXERCISED
    CRITERION_VERIFIED = BEHAVIOUR_CHECKED


class EvidenceStatus(str, Enum):
    VALID = "VALID"
    STALE = "STALE"
    DISPUTED = "DISPUTED"
    DISPROVEN = "DISPROVEN"
    INADEQUATE = "INADEQUATE"
    SUPERSEDED = "SUPERSEDED"


class TestProvenance(str, Enum):
    __test__ = False
    EXISTING_PROJECT_TEST = "EXISTING_PROJECT_TEST"
    USER_PROVIDED_TEST = "USER_PROVIDED_TEST"
    AGENT_CREATED_TEST = "AGENT_CREATED_TEST"
    HOST_TRANSCRIPT = "HOST_TRANSCRIPT"
    POST_TOOL_USE = "POST_TOOL_USE"
    USER_VERIFICATION = "USER_VERIFICATION"


class VerificationMethodKind(str, Enum):
    COMMAND_EXECUTION = "command_execution"
    UNIT_TESTS = "unit_tests"
    PROJECT_ACCEPTANCE_TESTS = "project_acceptance_tests"
    REGRESSION_TESTS = "regression_tests"
    STATIC_ANALYSIS = "static_analysis"
    INTEGRATION_TESTS = "integration_tests"
    E2E_TESTS = "e2e_tests"
    DATA_RECONCILIATION = "data_reconciliation"
    SECURITY_CHECKS = "security_checks"
    USER_VERIFICATION = "user_verification"


_PYTEST_COUNTS_RE = re.compile(
    r"(?:(?P<passed>\d+)\s+passed)?[,;\s]*(?:(?P<failed>\d+)\s+failed)?[,;\s]*(?:(?P<skipped>\d+)\s+skipped)?",
    re.I,
)
_UNITTEST_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?", re.I)
_DRY_RUN_RE = re.compile(r"(?:--dry-run\b|\bdry[_-]?run\s*[=:]\s*true\b|\bDRY_RUN=1\b)", re.I)
_SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv", ".agy"})


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return "unreadable"


def _is_test_path(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    base = os.path.basename(norm)
    return (
        norm.startswith("tests/")
        or "/tests/" in norm
        or base.startswith("test_")
        or base.endswith("_test.py")
        or ".test." in base
        or ".spec." in base
    )


_INTERNAL_GIT_IGNORE_PREFIXES = (
    ".agy/",
    ".agents/staging/",
    ".agents/telemetry/",
    ".antigravitycli/",
)


def _git_modified_files(ws_real: str) -> tuple[bool, dict[str, str]]:
    """Return `(is_git_repo, {rel_path: status_code})` for tracked/untracked changes."""
    if not os.path.exists(os.path.join(ws_real, ".git")):
        return False, {}
    try:
        proc = subprocess.run(
            ["git", "-C", ws_real, "status", "--porcelain=v1", "-uall"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if proc.returncode != 0:
            return False, {}
        changes: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if len(line) < 4:
                continue
            status = line[:2].strip() or "M"
            rel = line[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            rel = rel.strip('"')
            norm_rel = rel.replace("\\", "/")
            if not rel or norm_rel.startswith(_INTERNAL_GIT_IGNORE_PREFIXES):
                continue
            changes[rel] = status
        return True, changes
    except Exception:
        return False, {}


def _walk_workspace_files(ws_real: str, *, max_files: int = 1000) -> list[str]:
    out: list[str] = []
    for root, dirs, files in os.walk(ws_real):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for fname in sorted(files):
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, ws_real)
            out.append(rel)
            if len(out) >= max_files:
                return out
    return out


def compute_change_set(
    workspace_dir: str,
    *,
    watched_paths: list[str] | None = None,
    observed_writes: list[str] | None = None,
    require_write_observation: bool = False,
) -> dict[str, Any]:
    """Compute a deterministic change-set snapshot with impl/test fingerprints and capture completeness."""
    ws_real = os.path.realpath(workspace_dir)
    is_git, git_changes = _git_modified_files(ws_real)

    files_map: dict[str, dict[str, Any]] = {}
    if watched_paths:
        rel_candidates = []
        for wp in watched_paths:
            p = os.path.expanduser(wp)
            if not os.path.isabs(p):
                p = os.path.join(ws_real, p)
            p_real = os.path.realpath(p)
            if os.path.isdir(p_real):
                for sub in _walk_workspace_files(p_real):
                    rel_candidates.append(os.path.relpath(os.path.join(p_real, sub), ws_real))
            elif os.path.exists(p_real):
                rel_candidates.append(os.path.relpath(p_real, ws_real))
            else:
                rel_candidates.append(os.path.relpath(p_real, ws_real))
        for rel in sorted(set(rel_candidates)):
            full = os.path.join(ws_real, rel)
            digest = _sha256_file(full) if os.path.isfile(full) else "missing"
            files_map[rel] = {"sha256": digest, "status": git_changes.get(rel, "watched"), "is_test": _is_test_path(rel)}
    elif is_git:
        for rel, st in sorted(git_changes.items()):
            full = os.path.join(ws_real, rel)
            digest = _sha256_file(full) if os.path.isfile(full) else "deleted"
            files_map[rel] = {"sha256": digest, "status": st, "is_test": _is_test_path(rel)}
    else:
        for rel in _walk_workspace_files(ws_real):
            full = os.path.join(ws_real, rel)
            files_map[rel] = {"sha256": _sha256_file(full), "status": "present", "is_test": _is_test_path(rel)}

    impl_items = [(k, v["sha256"]) for k, v in sorted(files_map.items()) if not v["is_test"]]
    test_items = [(k, v["sha256"]) for k, v in sorted(files_map.items()) if v["is_test"]]
    all_items = [(k, v["sha256"], v["status"]) for k, v in sorted(files_map.items())]

    impl_fp = hashlib.sha256(json.dumps(impl_items).encode("utf-8")).hexdigest()[:24]
    test_fp = hashlib.sha256(json.dumps(test_items).encode("utf-8")).hexdigest()[:24]
    overall_fp = hashlib.sha256(json.dumps(all_items).encode("utf-8")).hexdigest()[:24]

    missing_sources: list[str] = []
    obs_norm = {os.path.realpath(p if os.path.isabs(p) else os.path.join(ws_real, p)) for p in (observed_writes or [])}
    modified_paths = [
        os.path.realpath(os.path.join(ws_real, rel))
        for rel, meta in files_map.items()
        if meta["status"] not in ("present", "watched") or not is_git
    ]
    if require_write_observation and is_git and git_changes and not obs_norm:
        missing_sources.append("native_write_evidence_missing")
    elif require_write_observation and obs_norm:
        unobserved = [
            rel for rel in sorted(git_changes)
            if os.path.realpath(os.path.join(ws_real, rel)) not in obs_norm
        ]
        if unobserved:
            missing_sources.append(f"unobserved_changed_files:{','.join(unobserved[:5])}")

    completeness = "complete" if not missing_sources else "incomplete"
    return {
        "workspace": ws_real,
        "is_git": is_git,
        "files": files_map,
        "impl_fingerprint": impl_fp,
        "test_fingerprint": test_fp,
        "fingerprint": overall_fp,
        "capture_completeness": completeness,
        "missing_sources": missing_sources,
    }


def parse_test_counts(output: str) -> tuple[int, int, int, int]:
    """Parse `(tests_executed, passed, failed, skipped)` from command output."""
    text = output or ""
    passed = failed = skipped = 0
    found_pytest = False
    for m in re.finditer(r"(\d+)\s+passed", text, re.I):
        passed += int(m.group(1))
        found_pytest = True
    for m in re.finditer(r"(\d+)\s+(?:failed|errors?)", text, re.I):
        failed += int(m.group(1))
        found_pytest = True
    for m in re.finditer(r"(\d+)\s+skipped", text, re.I):
        skipped += int(m.group(1))
        found_pytest = True
    if found_pytest:
        return passed + failed + skipped, passed, failed, skipped

    m_unit = _UNITTEST_RAN_RE.search(text)
    if m_unit:
        total = int(m_unit.group(1))
        if re.search(r"\bOK\b", text):
            return total, total, 0, 0
        m_fail = re.search(r"FAILED\s*\((?:failures=(\d+))?(?:,\s*)?(?:errors=(\d+))?(?:,\s*)?(?:skipped=(\d+))?", text)
        f = int(m_fail.group(1) or 0) + int(m_fail.group(2) or 0) if m_fail else (1 if total > 0 else 0)
        sk = int(m_fail.group(3) or 0) if m_fail else 0
        return total, max(0, total - f - sk), f, sk

    if re.search(r"no\s+tests\s+ran|collected\s+0\s+items|Ran\s+0\s+tests", text, re.I):
        return 0, 0, 0, 0
    return 0, 0, 0, 0


_GENERIC_CRIT_WORDS = frozenset({
    "and", "the", "for", "with", "that", "this", "from", "into", "when", "where",
    "unit", "test", "tests", "suite", "regression", "affected", "existing", "pass",
    "passes", "passing", "verify", "verified", "requested", "expected", "behaviour",
    "behavior", "defect", "bug", "fix", "add", "check", "file", "code", "target",
    "targeted", "run", "current", "final", "edit", "relevant", "feature", "acceptance",
    "cover", "covering", "minimal", "without", "breaking", "assert", "assertions",
    "manifest", "execution", "execute", "command", "after", "only", "using", "smoke",
    "basic", "other", "project", "user", "spec", "criteria", "criterion", "mandatory",
    "real", "live", "e2e", "integration", "via", "against", "before", "all",
})


def extract_test_manifest_from_command(command: str) -> list[str]:
    """Extract explicit test files/nodes or unittest targets mentioned in a command string."""
    cmd = (command or "").strip()
    if not cmd:
        return []
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        tokens = cmd.split()

    targets: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-k" and i + 1 < len(tokens):
            i += 2
            continue
        base_tok = tok.split("::", 1)[0]
        if base_tok.endswith((".py", ".js", ".ts", ".go", ".rs")) and not tok.startswith("-"):
            clean = tok.lstrip("./")
            if clean not in targets:
                targets.append(clean)
        elif i >= 2 and tokens[i - 2] == "-m" and tokens[i - 1] == "unittest" and not tok.startswith("-") and tok != "discover":
            mod_path = tok.replace(".", "/") + ".py"
            if mod_path not in targets:
                targets.append(mod_path)
        i += 1
    return targets


def _extract_k_expr(command: str) -> str:
    try:
        tokens = shlex.split(command or "", posix=True)
    except ValueError:
        tokens = (command or "").split()
    for i, tok in enumerate(tokens[:-1]):
        if tok == "-k":
            return tokens[i + 1].strip()
    return ""


def _parse_python_test_file(
    full_path: str,
    rel_path: str,
    *,
    node_filter: str = "",
    k_expr: str = "",
    impl_stems: set[str] | None = None,
) -> dict[str, Any]:
    """Inspect a Python test file with AST for functions, genuine assertions, imports, and target-bypass mocks."""
    try:
        src = Path(full_path).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel_path)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {"manifest": [], "assertions": 0, "imports": set(), "mock_targets": [], "bypasses_target": False}

    imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0].lower())
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.add(node.module.split(".")[0].lower())
            imports.add(node.module.lower())

    manifest: list[str] = []
    total_assertions = 0
    mock_targets: list[str] = []
    wanted_parts = [p for p in node_filter.split("::") if p] if node_filter else []
    k_low = k_expr.lower().strip()

    def _matches_filter(func_name: str, cls_name: str = "") -> bool:
        if wanted_parts:
            if len(wanted_parts) == 1 and func_name != wanted_parts[0] and cls_name != wanted_parts[0]:
                return False
            if len(wanted_parts) >= 2 and not (cls_name == wanted_parts[0] and func_name == wanted_parts[1]):
                return False
        if k_low and k_low not in func_name.lower() and k_low not in cls_name.lower():
            return False
        return True

    def _analyze_func(fnode: ast.FunctionDef | ast.AsyncFunctionDef, qual: str) -> None:
        nonlocal total_assertions
        manifest.append(f"{rel_path}::{qual}")
        for sub in ast.walk(fnode):
            if isinstance(sub, ast.Assert):
                if not isinstance(sub.test, ast.Constant):
                    total_assertions += 1
            elif isinstance(sub, ast.Call):
                fn = sub.func
                attr_name = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                if attr_name.startswith("assert") or attr_name in {"raises", "warns", "fail"}:
                    total_assertions += 1
                if attr_name in {"patch", "setattr"} and sub.args:
                    arg0 = sub.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        mock_targets.append(arg0.value)
        for dec in fnode.decorator_list:
            if isinstance(dec, ast.Call):
                dfn = dec.func
                dattr = dfn.attr if isinstance(dfn, ast.Attribute) else (dfn.id if isinstance(dfn, ast.Name) else "")
                if dattr in {"patch", "object"} and dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                    mock_targets.append(dec.args[0].value)

    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name.startswith("test"):
            if _matches_filter(top.name):
                _analyze_func(top, top.name)
        elif isinstance(top, ast.ClassDef) and ("Test" in top.name or _is_test_path(rel_path)):
            for item in top.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                    if _matches_filter(item.name, top.name):
                        _analyze_func(item, f"{top.name}.{item.name}")

    stems = impl_stems or set()
    bypasses_target = False
    if stems and mock_targets:
        for mt in mock_targets:
            root_mod = mt.split(".", 1)[0].lower()
            if root_mod in stems:
                bypasses_target = True
                break

    return {
        "manifest": manifest,
        "assertions": total_assertions,
        "imports": imports,
        "mock_targets": mock_targets,
        "bypasses_target": bypasses_target,
    }


def _evaluate_criterion_correlation(
    *,
    command: str,
    test_manifest: list[str],
    criterion: dict[str, Any] | None = None,
    observed_changed_files: list[str] | None = None,
    imported_modules: set[str] | None = None,
    explicit_targets_only: bool = False,
) -> tuple[bool, str]:
    """Determine whether the executed command/manifest demonstrably correlates with the criterion."""
    crit = criterion or {}
    spec = crit.get("spec") if isinstance(crit.get("spec"), dict) else crit
    ctype = str(crit.get("criterion_type") or spec.get("type") or "").strip()
    cscope = str(spec.get("criterion_scope") or "").strip()
    desc = str(crit.get("description") or "") + " " + str(spec.get("expected_behaviour") or "")
    cid = str(crit.get("criterion_id") or "")

    eff_manifest = list(test_manifest or []) or extract_test_manifest_from_command(command)
    if not eff_manifest:
        # Non-test shell command criteria can match explicit command_pattern without a test manifest
        if ctype == "command_exit_code" and not re.search(r"\b(?:pytest|py\.test|unittest)\b", command or "", re.I):
            return True, "non_test_command_criterion"
        return False, "empty_test_manifest"

    manifest_files = [m.split("::", 1)[0].lstrip("./") for m in eff_manifest]
    relevant_entries = [
        m for m in eff_manifest
        if "unrelated" not in os.path.basename(m.split("::", 1)[0]).lower()
    ]
    relevant_manifest_files = [m.split("::", 1)[0].lstrip("./") for m in relevant_entries]
    if not relevant_manifest_files:
        return False, "explicitly_unrelated_test_target"
    manifest_text = " ".join(relevant_entries).lower()

    impl_paths = [
        p for p in list(spec.get("relevant_impl_paths") or []) + list(spec.get("watched_paths") or []) + list(observed_changed_files or [])
        if isinstance(p, str) and p.strip() and not _is_test_path(p)
    ]
    test_paths = [
        p.lstrip("./") for p in list(spec.get("relevant_test_paths") or [])
        if isinstance(p, str) and p.strip()
    ]
    impl_stems = {os.path.splitext(os.path.basename(p))[0].lower() for p in impl_paths if p}
    imports_l = {m.lower() for m in (imported_modules or set())}

    # 1. Explicit test path anchor match
    if test_paths:
        tp_stems = {os.path.splitext(os.path.basename(p))[0].lower() for p in test_paths}
        for mf in relevant_manifest_files:
            mf_l = mf.lower()
            mf_stem = os.path.splitext(os.path.basename(mf))[0].lower()
            if mf in test_paths or mf_stem in tp_stems:
                return True, "matched_relevant_test_path"

    # 2. Implementation path / AST import correlation
    if impl_stems:
        if imports_l & impl_stems:
            return True, "test_imports_relevant_impl"
        for mf in relevant_manifest_files:
            mf_stem = os.path.splitext(os.path.basename(mf))[0].lower()
            for ist in impl_stems:
                if ist in mf_stem or mf_stem in (f"test_{ist}", f"{ist}_test"):
                    return True, "test_filename_matches_impl"
        if cscope == "defect_regression" and any(k in manifest_text for k in ("repro", "regress", "bug", "defect")):
            # Regression file must still overlap impl or criterion if impl stems exist
            if imports_l & impl_stems:
                return True, "regression_test_imports_impl"

    # 3. Domain keyword correlation against criterion description / id
    kw_tokens = {
        w for w in re.findall(r"[a-z0-9_]{3,}", f"{desc} {cid}".lower())
        if w not in _GENERIC_CRIT_WORDS
    }
    if kw_tokens:
        for kw in kw_tokens:
            if kw in manifest_text or any(kw in imp for imp in imports_l):
                return True, f"matched_criterion_keyword:{kw}"

    # Defect regression / feature acceptance without positive path or keyword evidence fails closed
    if cscope in ("defect_regression", "feature_acceptance") or ctype in ("regression_tests",):
        return False, "no_defect_or_feature_correlation"

    # If impl/test anchors were specified and none matched, reject correlation
    if impl_stems or test_paths:
        return False, "manifest_does_not_cover_relevant_paths"

    # Unscoped synthetic call where explicit_targets_only is False and non-unrelated test file was passed
    if not explicit_targets_only and relevant_manifest_files:
        return True, "explicit_criterion_test_file"
    return False, "insufficient_criterion_correlation"


def inspect_test_execution(
    workspace_dir: str,
    command: str,
    *,
    output: str = "",
    exit_status: int | None = 0,
    criterion: dict[str, Any] | None = None,
    observed_changed_files: list[str] | None = None,
    prior_verifications: list[dict[str, Any]] | None = None,
    current_impl_fp: str = "",
    current_test_fp: str = "",
    objective_id: str = "",
    run_runtime_probes: bool = False,
    runtime_evidence: dict[str, Any] | None = None,
    runtime_session_id: str = "",
    runtime_source_event_id: str = "",
    objective_revision: int = 0,
) -> dict[str, Any]:
    """Inspect test files and original-run results for criterion-linked behavioural evidence."""
    from agy_toolkit.behavioural_verifier import (
        analyze_python_test_file_behaviour,
        criterion_identity_fingerprint,
        evaluate_behavioural_evidence,
        extract_target_symbols,
    )

    ws_real = os.path.realpath(workspace_dir) if workspace_dir else ""
    cmd_targets = extract_test_manifest_from_command(command)
    k_expr = _extract_k_expr(command)

    crit = criterion or {}
    spec = crit.get("spec") if isinstance(crit.get("spec"), dict) else crit
    impl_paths = [
        p for p in list(spec.get("relevant_impl_paths") or []) + list(spec.get("watched_paths") or []) + list(observed_changed_files or [])
        if isinstance(p, str) and p.strip() and not _is_test_path(p)
    ]
    impl_stems = {os.path.splitext(os.path.basename(p))[0].lower() for p in impl_paths if p}
    target_symbols = extract_target_symbols(workspace_dir, impl_paths, crit)
    observed_tests_executed, observed_passed_count, observed_failed_count, observed_skipped_count = parse_test_counts(output)

    is_broad_suite = not cmd_targets and bool(re.search(r"\b(?:pytest|py\.test|unittest)\b", command or "", re.I))
    candidate_targets: list[tuple[str, str]] = []  # (rel_path, node_filter)
    for t in cmd_targets:
        parts = t.split("::", 1)
        candidate_targets.append((parts[0], parts[1] if len(parts) > 1 else ""))

    if is_broad_suite and ws_real and os.path.isdir(ws_real):
        found_tests: list[str] = []
        tests_sub = os.path.join(ws_real, "tests")
        if os.path.isdir(tests_sub):
            for rel in _walk_workspace_files(tests_sub, max_files=30):
                if rel.endswith(".py") and _is_test_path(f"tests/{rel}"):
                    found_tests.append(f"tests/{rel}")
        for name in sorted(os.listdir(ws_real)):
            if name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")):
                if os.path.isfile(os.path.join(ws_real, name)):
                    found_tests.append(name)
        for ft in found_tests[:30]:
            candidate_targets.append((ft, ""))

    all_manifest: list[str] = []
    all_imports: set[str] = set()
    all_mock_targets: list[str] = []
    executed_files: list[str] = []
    file_analyses: list[dict[str, Any]] = []
    inspected_assertions = 0
    inspected_file_count = 0
    bypasses_target = False

    for rel_path, nfilter in candidate_targets:
        full_p = os.path.realpath(os.path.join(ws_real, rel_path)) if ws_real else ""
        if ws_real and full_p.startswith(ws_real + os.sep) and os.path.isfile(full_p):
            inspected_file_count += 1
            if rel_path not in executed_files:
                executed_files.append(rel_path)
            parsed = analyze_python_test_file_behaviour(
                full_p,
                rel_path,
                impl_paths=impl_paths,
                impl_stems=impl_stems,
                target_symbols=target_symbols,
                expected_behavior_spec=spec.get("expected_behavior_spec") if isinstance(spec.get("expected_behavior_spec"), dict) else None,
                node_filter=nfilter,
                k_expr=k_expr,
            )
            file_analyses.append(parsed)
            all_manifest.extend(parsed["manifest"])
            inspected_assertions += int(parsed["assertions"])
            all_imports |= set(parsed["imports"])
            all_mock_targets.extend(parsed["mock_targets"])
            if parsed["bypasses_target"]:
                bypasses_target = True
        else:
            all_manifest.append(f"{rel_path}::{nfilter}" if nfilter else rel_path)
            if rel_path not in executed_files:
                executed_files.append(rel_path)

    rel_assertions: int | None = inspected_assertions if inspected_file_count > 0 else None
    mock_info = (
        {"has_mocks": bool(all_mock_targets), "bypasses_target": bypasses_target, "mocked_targets": sorted(set(all_mock_targets))[:10]}
        if all_mock_targets
        else None
    )

    correlated, corr_reason = _evaluate_criterion_correlation(
        command=command,
        test_manifest=all_manifest,
        criterion=crit,
        observed_changed_files=observed_changed_files,
        imported_modules=all_imports,
        explicit_targets_only=(inspected_file_count == 0),
    )

    behavioural_evidence: dict[str, Any] = {}
    if inspected_file_count > 0:
        behavioural_evidence = evaluate_behavioural_evidence(
            workspace_dir=ws_real,
            command=command,
            exit_status=exit_status,
            test_files=executed_files,
            test_manifest=all_manifest,
            criterion=crit,
            observed_changed_files=observed_changed_files,
            file_analyses=file_analyses,
            bypasses_target=bypasses_target,
            prior_verifications=prior_verifications,
            current_impl_fp=current_impl_fp,
            current_test_fp=current_test_fp,
            objective_id=objective_id,
            k_expr=k_expr,
            observed_tests_executed=observed_tests_executed,
            observed_passed_count=observed_passed_count,
            observed_failed_count=observed_failed_count,
            observed_skipped_count=observed_skipped_count,
            run_runtime_probes=run_runtime_probes,
            runtime_evidence=runtime_evidence,
            runtime_session_id=runtime_session_id,
            runtime_source_event_id=runtime_source_event_id,
        )
        if not behavioural_evidence.get("target_exercised") and correlated:
            corr_reason = "target_not_exercised"
        elif not behavioural_evidence.get("behaviour_checked") and correlated:
            corr_reason = "behaviour_not_asserted"
    else:
        behavioural_evidence = {
            "test_identified": bool(all_manifest),
            "test_executed": bool(all_manifest and exit_status == 0),
            "target_exercised": None,
            "behaviour_checked": None,
            "static_call_present": False,
            "runtime_execution_observed": False,
            "assertion_observed": False,
            "behavior_linked": False,
            "expected_behavior_verified": False,
            "evidence_states": ["INCOMPLETE"],
            "defect_discriminated": None,
            "target_symbols": target_symbols,
            "exercised_symbols": [],
            "checked_expressions": [],
            "baseline_failure_observed": False,
            "corrected_pass_observed": exit_status == 0,
            "baseline_source": "none",
            "proof_method": "no_inspected_test_file",
            "analysis_status": "INADEQUATE",
            "notes": ["No inspectable workspace test files matched the executed command."],
        }

    evidence_envelope: EvidenceEnvelope | None = None
    if (
        inspected_file_count > 0
        and behavioural_evidence.get("runtime_evidence_status") == "COMPLETE"
        and behavioural_evidence.get("ambiguous_requires_review") is False
        and isinstance(runtime_evidence, dict)
        and objective_id
        and objective_revision > 0
        and runtime_session_id
        and runtime_source_event_id
    ):
        criterion_revision = int(crit.get("revision") or 0)
        if criterion_revision > 0:
            evidence_envelope = EvidenceEnvelope._issue_from_runtime_pipeline(
                evidence_id=new_evidence_id(),
                schema_version=1,
                source_type="TEST_RUNNER_EVENT",
                source_event_id=runtime_source_event_id,
                invocation_id=str(runtime_evidence.get("invocation_id") or ""),
                session_id=runtime_session_id,
                workspace_fingerprint=fingerprint_workspace(ws_real),
                objective_id=objective_id,
                objective_revision=objective_revision,
                criterion_id=str(crit.get("criterion_id") or ""),
                criterion_revision=criterion_revision,
                criterion_spec_fingerprint=criterion_identity_fingerprint(crit),
                oracle_id=str(behavioural_evidence.get("expected_behavior_oracle_id") or ""),
                oracle_revision=criterion_revision if behavioural_evidence.get("expected_behavior_oracle_id") else 0,
                test_identity=tuple(runtime_evidence.get("collected_test_ids") or []),
                test_fingerprint=stable_fingerprint(runtime_evidence.get("test_fingerprints") or {}),
                implementation_fingerprint=stable_fingerprint(
                    runtime_evidence.get("implementation_fingerprints") or {}
                ),
                test_file_fingerprints={
                    str(path): str(fingerprint)
                    for path, fingerprint in runtime_evidence.get("test_fingerprints", {}).items()
                },
                implementation_file_fingerprints={
                    str(path): str(fingerprint)
                    for path, fingerprint in runtime_evidence.get("implementation_fingerprints", {}).items()
                },
                execution_sequence=int(float(runtime_evidence.get("host_observed_at") or 0.0) * 1_000_000),
                observed_events=tuple(
                    dict(event) for event in runtime_evidence.get("events", [])
                    if isinstance(event, dict)
                ),
                provenance=EvidenceProvenance.TEST_RUNNER_EVENT,
                observation_completeness="COMPLETE",
                trust_boundary=str(runtime_evidence.get("trust_boundary") or ""),
                derived_attributes={
                    key: behavioural_evidence.get(key)
                    for key in (
                        "runtime_execution_observed",
                        "assertion_observed",
                        "behavior_linked",
                        "expected_behavior_verified",
                        "defect_discriminated",
                        "ambiguous_requires_review",
                    )
                },
            )

    return {
        "test_manifest": all_manifest,
        "executed_test_files": executed_files,
        "relevant_assertions": rel_assertions,
        "mock_info": mock_info,
        "imported_modules": sorted(all_imports),
        "criterion_correlated": correlated,
        "correlation_reason": corr_reason,
        "inspected_file_count": inspected_file_count,
        "behavioural_evidence": behavioural_evidence,
        "evidence_envelope": evidence_envelope,
    }


def _policy_requires_defect_discrimination(criterion: dict[str, Any] | None, method_kind: str) -> bool:
    crit = criterion or {}
    spec = crit.get("spec") if isinstance(crit.get("spec"), dict) else crit
    cscope = str(spec.get("criterion_scope") or "")
    if "require_defect_discrimination" in spec:
        return bool(spec.get("require_defect_discrimination"))
    if spec.get("required_level") is not None:
        try:
            if int(spec["required_level"]) >= int(VerificationLevel.DEFECT_DISCRIMINATED):
                return True
        except (TypeError, ValueError):
            pass
    if cscope == "defect_regression":
        return True
    return method_kind == VerificationMethodKind.REGRESSION_TESTS.value and cscope not in ("regression_suite", "existing_suite")


def assess_verification_adequacy(
    *,
    method_kind: str,
    exit_status: int | None,
    command: str = "",
    output: str = "",
    test_manifest: list[str] | None = None,
    tests_executed: int | None = None,
    passed_count: int | None = None,
    failed_count: int | None = None,
    relevant_assertions: int | None = None,
    criterion_correlated: bool | None = None,
    mock_info: dict[str, Any] | None = None,
    behavioural_evidence: dict[str, Any] | None = None,
    require_defect_discrimination: bool = False,
    required_level: int | None = None,
    provenance: str = TestProvenance.HOST_TRANSCRIPT.value,
    is_dry_run: bool = False,
    require_live_e2e: bool = False,
    expect_output: bool = False,
) -> tuple[VerificationLevel, EvidenceStatus, str]:
    """Compute bounded VerificationLevel and initial EvidenceStatus (never over-claims)."""
    if exit_status is None:
        return VerificationLevel.COMMAND_EXECUTED, EvidenceStatus.INADEQUATE, "Missing command exit status"

    if expect_output and not (output or "").strip():
        return VerificationLevel.COMMAND_EXECUTED, EvidenceStatus.INADEQUATE, "Missing output with zero process exit code"

    dry = is_dry_run or bool(_DRY_RUN_RE.search(command or ""))
    if require_live_e2e and dry:
        return VerificationLevel.COMMAND_EXITED_ZERO, EvidenceStatus.INADEQUATE, "Dry run cannot satisfy live E2E requirement"

    if exit_status != 0:
        return VerificationLevel.COMMAND_EXECUTED, EvidenceStatus.INADEQUATE, f"Non-zero exit status ({exit_status})"

    mock_d = mock_info or {}
    if mock_d.get("bypasses_target") or mock_d.get("bypasses_behaviour"):
        return VerificationLevel.TEST_EXECUTED, EvidenceStatus.INADEQUATE, "Mock bypasses the target behaviour under verification"

    is_test_method = method_kind in {
        VerificationMethodKind.UNIT_TESTS.value,
        VerificationMethodKind.PROJECT_ACCEPTANCE_TESTS.value,
        VerificationMethodKind.REGRESSION_TESTS.value,
        VerificationMethodKind.INTEGRATION_TESTS.value,
        VerificationMethodKind.E2E_TESTS.value,
        VerificationMethodKind.DATA_RECONCILIATION.value,
        VerificationMethodKind.SECURITY_CHECKS.value,
    }

    parsed_exec, parsed_pass, parsed_fail, _ = parse_test_counts(output)
    t_exec = tests_executed if tests_executed is not None else parsed_exec
    t_pass = passed_count if passed_count is not None else parsed_pass
    t_fail = failed_count if failed_count is not None else parsed_fail
    eff_manifest = list(test_manifest) if test_manifest is not None else extract_test_manifest_from_command(command)

    if is_test_method:
        if t_exec <= 0:
            return VerificationLevel.COMMAND_EXITED_ZERO, EvidenceStatus.INADEQUATE, "Test command exited 0 with zero tests executed"
        if t_fail > 0 or t_pass <= 0:
            return VerificationLevel.TEST_EXECUTED, EvidenceStatus.INADEQUATE, f"Tests did not pass cleanly (passed={t_pass}, failed={t_fail})"
        if relevant_assertions is not None and relevant_assertions <= 0:
            if isinstance(behavioural_evidence, dict) and behavioural_evidence.get("target_exercised") is True:
                return (
                    VerificationLevel.TARGET_EXERCISED,
                    EvidenceStatus.INADEQUATE,
                    "Target implementation executed, but assertions did not verify its returned value or observable side effects",
                )
            return VerificationLevel.TEST_EXECUTED, EvidenceStatus.INADEQUATE, "Test run executed zero non-trivial behaviour assertions"
        if criterion_correlated is False:
            return (
                VerificationLevel.TEST_EXECUTED,
                EvidenceStatus.INADEQUATE,
                "Executed tests do not demonstrably exercise the target criterion or relevant paths",
            )
        if relevant_assertions is None and (not eff_manifest or criterion_correlated is not True):
            return (
                VerificationLevel.TEST_EXECUTED,
                EvidenceStatus.INADEQUATE,
                "Missing test manifest, assertion evidence, and criterion correlation; cannot certify verification",
            )

        be = behavioural_evidence or {}
        runtime_execution_observed = be.get("runtime_execution_observed")
        expected_behavior_verified = be.get("expected_behavior_verified")
        defect_discriminated = be.get("defect_discriminated")
        disc_needed = (
            require_defect_discrimination
            or bool(be.get("require_defect_discrimination"))
            or (required_level is not None and int(required_level) >= int(VerificationLevel.DEFECT_DISCRIMINATED))
        )

        # Fail closed unless target execution & assertion on target output/side-effect are established
        if runtime_execution_observed is not True:
            return (
                VerificationLevel.TEST_EXECUTED,
                EvidenceStatus.INADEQUATE,
                "Original test result does not establish target execution; static call presence is insufficient",
            )
        if (
            be.get("ambiguous_indirect")
            or be.get("ambiguous_requires_review") is True
            or be.get("analysis_status") in ("NEEDS_REVIEW", "AMBIGUOUS_REQUIRES_REVIEW")
            or "AMBIGUOUS_REQUIRES_REVIEW" in (be.get("evidence_states") or [])
        ):
            return (
                VerificationLevel.TARGET_EXERCISED,
                EvidenceStatus.INADEQUATE,
                "Indirect helper/callback behavioural check is ambiguous and requires review",
            )
        if expected_behavior_verified is not True:
            return (
                VerificationLevel.TARGET_EXERCISED,
                EvidenceStatus.INADEQUATE,
                "Evidence is not linked to a supported criterion-specific expected behavior assertion",
            )
        if provenance == TestProvenance.AGENT_CREATED_TEST.value and method_kind == VerificationMethodKind.PROJECT_ACCEPTANCE_TESTS.value:
            return VerificationLevel.TARGET_EXERCISED, EvidenceStatus.INADEQUATE, "Agent-created test alone cannot substitute for project/user acceptance oracle"
        if disc_needed:
            if defect_discriminated is not True:
                msg = (
                    "Test passed even on pre-fix/defective baseline; cannot verify bug fix"
                    if defect_discriminated is False
                    else "Missing defect-discriminating failure on pre-fix/known-bad implementation"
                )
                return VerificationLevel.BEHAVIOUR_CHECKED, EvidenceStatus.INADEQUATE, msg
            return VerificationLevel.DEFECT_DISCRIMINATED, EvidenceStatus.VALID, "Relevant target behaviour exercised, checked, and discriminated from defective baseline"
        if method_kind in (VerificationMethodKind.E2E_TESTS.value, VerificationMethodKind.PROJECT_ACCEPTANCE_TESTS.value, VerificationMethodKind.REGRESSION_TESTS.value):
            return VerificationLevel.BEHAVIOUR_CHECKED, EvidenceStatus.VALID, "Relevant verification behaviour exercised and checked"
        return VerificationLevel.BEHAVIOUR_CHECKED, EvidenceStatus.VALID, "Targeted tests exercised implementation and checked expected behaviour"

    if method_kind == VerificationMethodKind.USER_VERIFICATION.value:
        return VerificationLevel.BEHAVIOUR_CHECKED, EvidenceStatus.VALID, "Structured user verification recorded"

    return VerificationLevel.COMMAND_EXITED_ZERO, EvidenceStatus.VALID, "Command exited 0"


class EvidenceLedger:
    """Durable Evidence Ledger backed by OutcomeStore SQLite tables."""

    def __init__(self, store: OutcomeStore):
        self.store = store

    def record_change_set(
        self,
        objective_id: str,
        change_set: dict[str, Any],
        *,
        session_id: str = "",
        source: str = "workspace_snapshot",
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Persist a change-set snapshot and invalidate stale verification evidence for affected criteria."""
        now = time.time()
        cs_id = f"cs_{uuid.uuid4().hex[:12]}"
        fp = str(change_set.get("fingerprint") or "")
        impl_fp = str(change_set.get("impl_fingerprint") or "")
        test_fp = str(change_set.get("test_fingerprint") or "")
        completeness = str(change_set.get("capture_completeness") or "unknown")
        missing = list(change_set.get("missing_sources") or [])
        files_map = change_set.get("files") or {}

        with self.store._tx(write=True) as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT change_set_id FROM change_sets WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    return {"change_set_id": str(dup["change_set_id"]), "stale_verifications": [], "stale_criteria": []}

            obj = self.store._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")

            conn.execute(
                """
                INSERT INTO change_sets (
                    change_set_id, idempotency_key, objective_id, session_id,
                    fingerprint, changed_files_json, capture_completeness,
                    missing_sources_json, source, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cs_id,
                    idempotency_key,
                    objective_id,
                    session_id,
                    fp,
                    json.dumps(files_map, sort_keys=True),
                    completeness,
                    json.dumps(missing),
                    source,
                    now,
                ),
            )

            stale_verifs: list[str] = []
            stale_criteria: list[str] = []
            changed_rel_paths = set(files_map.keys())
            prev_cs_row = conn.execute(
                "SELECT changed_files_json FROM change_sets "
                "WHERE objective_id = ? AND change_set_id != ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (objective_id, cs_id),
            ).fetchone()
            prev_cs_files = json.loads(prev_cs_row["changed_files_json"] or "{}") if prev_cs_row else {}
            changed_test_files = {
                rel.lstrip("./")
                for rel, meta in files_map.items()
                if meta.get("is_test")
                and (not prev_cs_files or prev_cs_files.get(rel, {}).get("sha256") != meta.get("sha256"))
            }

            # Check existing VALID verification records against new fingerprints / criterion boundaries
            vrows = conn.execute(
                "SELECT * FROM verification_records WHERE objective_id = ? AND evidence_status = 'VALID'",
                (objective_id,),
            ).fetchall()
            crit_map = {c["criterion_id"]: c for c in obj["criteria"]}

            for vr in vrows:
                cid = str(vr["criterion_id"])
                crit = crit_map.get(cid, {})
                spec = crit.get("spec") or {}
                watched = spec.get("watched_paths") or []
                if watched and changed_rel_paths:
                    # Scoped invalidation: unrelated file changes outside watched boundary do not stale
                    watched_norm = {os.path.normpath(w).lstrip("./") for w in watched}
                    intersects = any(
                        any(rel == w or rel.startswith(w.rstrip("/") + "/") for w in watched_norm)
                        for rel in changed_rel_paths
                    )
                    if not intersects:
                        continue

                old_impl = str(vr["impl_fingerprint"] or "")
                old_test = str(vr["test_fingerprint"] or "")
                vr_manifest_files = {
                    m.split("::", 1)[0].lstrip("./")
                    for m in json.loads(vr["test_manifest_json"] or "[]")
                    if isinstance(m, str) and m.strip()
                }
                crit_test_boundary = {
                    os.path.normpath(p).lstrip("./")
                    for p in list(watched) + list(spec.get("relevant_test_paths") or [])
                    if isinstance(p, str) and p.strip()
                } | vr_manifest_files
                test_changed_relevant = bool(
                    test_fp
                    and old_test
                    and test_fp != old_test
                    and (
                        not crit_test_boundary
                        or not changed_test_files
                        or bool(changed_test_files & crit_test_boundary)
                    )
                )
                if (impl_fp and old_impl and impl_fp != old_impl) or test_changed_relevant or (
                    not old_impl and fp
                ):
                    vid = str(vr["verification_id"])
                    conn.execute(
                        "UPDATE verification_records SET evidence_status = 'STALE', revision = revision + 1 WHERE verification_id = ?",
                        (vid,),
                    )
                    stale_verifs.append(vid)
                    if cid in crit_map and crit_map[cid]["state"] == CriterionState.VERIFIED.value:
                        conn.execute(
                            "UPDATE criteria SET state = 'STALE', revision = revision + 1, updated_at = ? "
                            "WHERE objective_id = ? AND criterion_id = ?",
                            (now, objective_id, cid),
                        )
                        stale_criteria.append(cid)

            new_rev = int(obj["revision"]) + 1
            conn.execute(
                """
                UPDATE objectives
                SET current_change_fingerprint = ?, capture_completeness = ?, revision = ?, updated_at = ?
                WHERE objective_id = ? AND revision = ?
                """,
                (fp, completeness, new_rev, now, objective_id, obj["revision"]),
            )
            self.store._append_event(
                conn,
                objective_id=objective_id,
                objective_revision=new_rev,
                event_type="CHANGE_SET_RECORDED",
                session_id=session_id,
                payload={
                    "change_set_id": cs_id,
                    "fingerprint": fp,
                    "impl_fingerprint": impl_fp,
                    "capture_completeness": completeness,
                    "stale_verifications": stale_verifs,
                    "stale_criteria": stale_criteria,
                },
                created_at=now,
            )
        return {
            "change_set_id": cs_id,
            "fingerprint": fp,
            "impl_fingerprint": impl_fp,
            "test_fingerprint": test_fp,
            "capture_completeness": completeness,
            "stale_verifications": stale_verifs,
            "stale_criteria": stale_criteria,
        }

    def record_verification(
        self,
        *,
        objective_id: str,
        criterion_id: str,
        method_id: str,
        method_kind: str,
        evidence_ref: str,
        exit_status: int | None,
        command: str = "",
        output: str = "",
        test_manifest: list[str] | None = None,
        tests_executed: int | None = None,
        passed_count: int | None = None,
        failed_count: int | None = None,
        skipped_count: int = 0,
        relevant_assertions: int | None = None,
        criterion_correlated: bool | None = None,
        result_summary: str = "",
        input_expected: dict[str, Any] | None = None,
        mock_info: dict[str, Any] | None = None,
        behavioural_evidence: dict[str, Any] | None = None,
        evidence_envelope: EvidenceEnvelope | None = None,
        impl_fingerprint: str = "",
        test_fingerprint: str = "",
        verification_scope: str = "",
        provenance: str = TestProvenance.HOST_TRANSCRIPT.value,
        is_dry_run: bool = False,
        expect_output: bool = False,
        session_id: str = "",
        expected_objective_revision: int | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Record a typed verification run and update criterion state only if evidence is fresh & adequate."""
        now = time.time()
        ver_id = f"ver_{uuid.uuid4().hex[:12]}"

        with self.store._tx(write=True) as conn:
            if idempotency_key:
                dup = conn.execute(
                    "SELECT * FROM verification_records WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if dup:
                    return self._row_to_verif(dup)

            obj = self.store._load_objective_conn(conn, objective_id)
            if obj is None:
                raise OutcomeStoreError(f"Unknown objective_id: {objective_id}")
            cur_rev = int(obj["revision"])
            if expected_objective_revision is not None and cur_rev != expected_objective_revision:
                raise RevisionConflictError(
                    f"Verification rejected: objective {objective_id} revision {cur_rev} != expected {expected_objective_revision}"
                )

            crow = conn.execute(
                "SELECT * FROM criteria WHERE objective_id = ? AND criterion_id = ?",
                (objective_id, criterion_id),
            ).fetchone()
            if not crow:
                raise OutcomeStoreError(f"Unknown criterion_id {criterion_id} on {objective_id}")

            # Check discredited methods for this objective+criterion
            discredited = conn.execute(
                "SELECT status, material_improvement_note FROM discredited_methods "
                "WHERE objective_id = ? AND criterion_id = ? AND method_id = ? "
                "AND status IN ('CHALLENGED_BY_USER', 'DEMONSTRATED_INADEQUATE', 'DISQUALIFIED_FOR_DEFECT')",
                (objective_id, criterion_id, method_id),
            ).fetchall()

            # Check staleness against latest change set
            latest_cs = conn.execute(
                "SELECT fingerprint, capture_completeness FROM change_sets "
                "WHERE objective_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (objective_id,),
            ).fetchone()

            crit_spec = json.loads(crow["spec_json"] or "{}")
            crit_meta = {
                "criterion_id": str(crow["criterion_id"]),
                "description": str(crow["description"]),
                "criterion_type": str(crow["criterion_type"]),
                "provenance": str(crow["provenance"]),
                "spec": crit_spec,
            }
            eff_manifest = list(test_manifest) if test_manifest is not None else extract_test_manifest_from_command(command)
            eff_corr = criterion_correlated
            if eff_corr is None:
                eff_corr, _ = _evaluate_criterion_correlation(
                    command=command,
                    test_manifest=eff_manifest,
                    criterion=crit_meta,
                    explicit_targets_only=False,
                )

            evidence_payload = dict(behavioural_evidence or {})
            if evidence_payload:
                from agy_toolkit.behavioural_verifier import criterion_identity_fingerprint

                observed_exec, observed_pass, observed_fail, observed_skip = parse_test_counts(output)
                failure_nodes = re.findall(
                    r"(?:FAILED|FAIL:)\s+([^\s]+::[^\s]+)",
                    output or "",
                    re.I,
                )
                assertion_failure = bool(
                    observed_fail > 0
                    and re.search(
                        r"\bAssertionError\b|\bE\s+assert\b|\bFAILED\s+\S+::\S+\s+-\s+assert\b",
                        output or "",
                        re.I,
                    )
                )
                evidence_payload["objective_id"] = objective_id
                evidence_payload["criterion_id"] = criterion_id
                evidence_payload["criterion_revision"] = int(crow["revision"])
                evidence_payload["criterion_spec_fingerprint"] = criterion_identity_fingerprint(crit_meta)
                evidence_payload["original_run"] = {
                    "runtime_execution_observed": evidence_payload.get("runtime_execution_observed") is True,
                    "criterion_correlated": eff_corr is True,
                    "criterion_revision": int(crow["revision"]),
                    "criterion_spec_fingerprint": criterion_identity_fingerprint(crit_meta),
                    "failure_kind": "assertion_failure" if assertion_failure else "",
                    "failure_node_ids": sorted(set(failure_nodes)),
                    "tests_executed": observed_exec,
                    "passed_count": observed_pass,
                    "failed_count": observed_fail,
                    "skipped_count": observed_skip,
                }

            req_disc = _policy_requires_defect_discrimination(crit_meta, method_kind)
            command_criterion = str(crit_meta.get("criterion_type") or "") in {
                "command_execution",
                "command_exit_code",
            }
            is_cmd_only = command_criterion or method_kind in (
                VerificationMethodKind.COMMAND_EXECUTION.value,
                VerificationMethodKind.STATIC_ANALYSIS.value,
            )
            is_test_method = not command_criterion and method_kind in {
                VerificationMethodKind.UNIT_TESTS.value,
                VerificationMethodKind.PROJECT_ACCEPTANCE_TESTS.value,
                VerificationMethodKind.REGRESSION_TESTS.value,
                VerificationMethodKind.INTEGRATION_TESTS.value,
                VerificationMethodKind.E2E_TESTS.value,
                VerificationMethodKind.DATA_RECONCILIATION.value,
                VerificationMethodKind.SECURITY_CHECKS.value,
            }
            default_req_level = (
                int(VerificationLevel.COMMAND_EXITED_ZERO)
                if is_cmd_only
                else (int(VerificationLevel.DEFECT_DISCRIMINATED) if req_disc else int(VerificationLevel.BEHAVIOUR_CHECKED))
            )
            crit_req_level = int(crit_spec.get("required_level") or default_req_level)
            assessment_method_kind = (
                VerificationMethodKind.COMMAND_EXECUTION.value
                if command_criterion and crit_req_level <= int(VerificationLevel.COMMAND_EXITED_ZERO)
                else method_kind
            )

            level, status, summary_reason = assess_verification_adequacy(
                method_kind=assessment_method_kind,
                exit_status=exit_status,
                command=command,
                output=output,
                test_manifest=eff_manifest,
                tests_executed=tests_executed,
                passed_count=passed_count,
                failed_count=failed_count,
                relevant_assertions=relevant_assertions,
                criterion_correlated=eff_corr,
                mock_info=mock_info,
                behavioural_evidence=behavioural_evidence,
                require_defect_discrimination=req_disc,
                required_level=crit_req_level,
                provenance=provenance,
                is_dry_run=is_dry_run,
                require_live_e2e=bool(obj.get("require_live_e2e")),
                expect_output=expect_output,
            )

            envelope = evidence_envelope
            envelope_is_bound = False
            if envelope is not None:
                from agy_toolkit.behavioural_verifier import criterion_identity_fingerprint

                oracle_id = str(evidence_payload.get("expected_behavior_oracle_id") or "")
                derived = envelope.derived_attributes
                objective_revision_is_current = envelope.objective_revision == cur_rev
                if envelope.objective_revision < cur_rev:
                    intermediate_events = conn.execute(
                        "SELECT objective_revision, event_type, payload_json FROM objective_events "
                        "WHERE objective_id = ? AND objective_revision > ? AND objective_revision <= ? "
                        "ORDER BY objective_revision ASC",
                        (objective_id, envelope.objective_revision, cur_rev),
                    ).fetchall()
                    objective_revision_is_current = len(intermediate_events) == (
                        cur_rev - envelope.objective_revision
                    ) and all(
                        str(event["event_type"]) == "VERIFICATION_RECORDED"
                        and str(json.loads(event["payload_json"] or "{}").get("source_event_id") or "")
                        == envelope.source_event_id
                        for event in intermediate_events
                    )
                envelope_is_bound = bool(
                    envelope.pipeline_issued
                    and envelope.schema_version == 1
                    and envelope.provenance == EvidenceProvenance.TEST_RUNNER_EVENT
                    and envelope.source_type == EvidenceProvenance.TEST_RUNNER_EVENT.value
                    and envelope.observation_completeness == "COMPLETE"
                    and envelope.trust_boundary == "host_dispatched_post_tool_same_user_process"
                    and envelope.source_event_id
                    and envelope.invocation_id
                    and envelope.session_id == session_id
                    and envelope.objective_id == objective_id
                    and objective_revision_is_current
                    and envelope.criterion_id == criterion_id
                    and envelope.criterion_revision == int(crow["revision"])
                    and envelope.criterion_spec_fingerprint == criterion_identity_fingerprint(crit_meta)
                    and envelope.workspace_fingerprint == fingerprint_workspace(os.path.realpath(str(obj.get("workspace") or "")))
                    and bool(envelope.test_fingerprint)
                    and bool(envelope.implementation_fingerprint)
                    and bool(envelope.test_file_fingerprints)
                    and bool(envelope.implementation_file_fingerprints)
                    and envelope.test_fingerprint
                    == stable_fingerprint(envelope.test_file_fingerprints)
                    and envelope.implementation_fingerprint
                    == stable_fingerprint(envelope.implementation_file_fingerprints)
                    and test_fingerprint == envelope.test_fingerprint
                    and impl_fingerprint == envelope.implementation_fingerprint
                    and envelope.oracle_id == oracle_id
                    and envelope.oracle_revision == (int(crow["revision"]) if oracle_id else 0)
                    and derived.get("ambiguous_requires_review") is False
                    and evidence_payload.get("ambiguous_requires_review") is False
                    and bool(envelope.test_identity)
                    and bool(envelope.observed_events)
                    and all(
                        derived.get(key) == evidence_payload.get(key)
                        for key in (
                            "runtime_execution_observed",
                            "assertion_observed",
                            "behavior_linked",
                            "expected_behavior_verified",
                            "defect_discriminated",
                            "ambiguous_requires_review",
                        )
                    )
                )
                if envelope_is_bound:
                    replay = conn.execute(
                        "SELECT verification_id FROM verification_records "
                        "WHERE objective_id = ? AND criterion_id = ? AND source_event_id = ?",
                        (objective_id, criterion_id, envelope.source_event_id),
                    ).fetchone()
                    if replay:
                        raise OutcomeStoreError(
                            f"Verification evidence source event already consumed: {envelope.source_event_id}"
                        )
            if status == EvidenceStatus.VALID and is_test_method:
                oracle_id = str(evidence_payload.get("expected_behavior_oracle_id") or "")
                proof_is_adequate = bool(
                    envelope_is_bound
                    and oracle_id
                    and evidence_payload.get("runtime_execution_observed") is True
                    and evidence_payload.get("assertion_observed") is True
                    and evidence_payload.get("behavior_linked") is True
                    and evidence_payload.get("expected_behavior_verified") is True
                )
                if not proof_is_adequate:
                    status = EvidenceStatus.INADEQUATE
                    summary_reason = "Test verification lacks pipeline-issued, criterion-bound original-run evidence"

            # Check if verification was executed against an outdated implementation fingerprint
            crit_watched = crit_spec.get("watched_paths") or []
            latest_cs_row = conn.execute(
                "SELECT changed_files_json, capture_completeness FROM change_sets "
                "WHERE objective_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (objective_id,),
            ).fetchone()

            def _cs_intersects_criterion(cs_row_obj: Any) -> bool:
                if not cs_row_obj or not crit_watched:
                    return True
                cs_files = set(json.loads(cs_row_obj["changed_files_json"] or "{}").keys())
                if not cs_files:
                    return False
                watched_norm = {os.path.normpath(w).lstrip("./") for w in crit_watched}
                return any(
                    any(rel == w or rel.startswith(w.rstrip("/") + "/") for w in watched_norm)
                    for rel in cs_files
                )

            if latest_cs_row and str(latest_cs_row["capture_completeness"]) == "incomplete" and _cs_intersects_criterion(latest_cs_row):
                if status == EvidenceStatus.VALID:
                    status = EvidenceStatus.INADEQUATE
                    summary_reason = "Change-capture coverage is incomplete; cannot certify evidence"
                elif exit_status == 0 and "incomplete" not in summary_reason.lower():
                    summary_reason = f"Change-capture coverage is incomplete ({summary_reason})"

            if status == EvidenceStatus.VALID and discredited:
                status = EvidenceStatus.INADEQUATE
                summary_reason = f"Verification method '{method_id}' is discredited for this criterion/defect"

            # Check if impl_fingerprint mismatches a relevant newer change_set's impl_fingerprint
            if status == EvidenceStatus.VALID and impl_fingerprint and _cs_intersects_criterion(latest_cs_row):
                newer_cs = conn.execute(
                    "SELECT payload_json FROM objective_events "
                    "WHERE objective_id = ? AND event_type = 'CHANGE_SET_RECORDED' "
                    "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (objective_id,),
                ).fetchone()
                if newer_cs:
                    p_cs = json.loads(newer_cs["payload_json"])
                    cur_impl = str(p_cs.get("impl_fingerprint") or "")
                    if cur_impl and cur_impl != impl_fingerprint:
                        status = EvidenceStatus.STALE
                        summary_reason = "Implementation changed after this verification run"

            seq_row = conn.execute(
                "SELECT COALESCE(MAX(sequence_num), 0) AS m FROM verification_records WHERE objective_id = ?",
                (objective_id,),
            ).fetchone()
            seq_num = int(seq_row["m"]) + 1 if seq_row else 1

            p_exec, p_pass, p_fail, p_skip = parse_test_counts(output)
            f_exec = tests_executed if tests_executed is not None else p_exec
            f_pass = passed_count if passed_count is not None else p_pass
            f_fail = failed_count if failed_count is not None else p_fail
            f_skip = skipped_count or p_skip

            conn.execute(
                """
                INSERT INTO verification_records (
                    verification_id, idempotency_key, objective_id, criterion_id,
                    method_id, method_kind, test_manifest_json, evidence_ref,
                    sequence_num, executed_at, exit_status, tests_executed,
                    passed_count, failed_count, skipped_count, result_summary,
                    input_expected_json, mock_info_json, impl_fingerprint,
                    test_fingerprint, verification_scope, provenance,
                    verification_level, evidence_status, revision, behavioural_evidence_json
                    , evidence_envelope_json, source_event_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    ver_id,
                    idempotency_key,
                    objective_id,
                    criterion_id,
                    method_id,
                    method_kind,
                    json.dumps(list(eff_manifest)),
                    evidence_ref,
                    seq_num,
                    now,
                    exit_status,
                    int(f_exec),
                    int(f_pass),
                    int(f_fail),
                    int(f_skip),
                    (result_summary or summary_reason)[:400],
                    json.dumps(input_expected or {}),
                    json.dumps(mock_info or {}),
                    impl_fingerprint,
                    test_fingerprint,
                    verification_scope,
                    provenance,
                    int(level),
                    status.value,
                    json.dumps(evidence_payload),
                    json.dumps(evidence_envelope.to_dict()) if evidence_envelope else "{}",
                    evidence_envelope.source_event_id if envelope_is_bound and evidence_envelope else "",
                ),
            )

            # Update criterion state if not blocked by unresolved contradiction or DISPROVEN
            cur_cstate = str(crow["state"])
            open_contradictions = conn.execute(
                "SELECT contradiction_id FROM contradictions "
                "WHERE objective_id = ? AND criterion_id = ? AND dispute_status = 'UNRESOLVED'",
                (objective_id, criterion_id),
            ).fetchall()

            refs = json.loads(crow["evidence_refs_json"] or "[]")
            if ver_id not in refs:
                refs.append(ver_id)

            be_status = str((behavioural_evidence or {}).get("analysis_status") or "")
            next_cstate = cur_cstate
            if status == EvidenceStatus.VALID and not open_contradictions and int(level) >= int(crit_req_level):
                # Agent-created test alone on a user/project acceptance criterion needs review or independent check
                if provenance == TestProvenance.AGENT_CREATED_TEST.value and str(crow["provenance"]) == "USER_EXPLICIT":
                    next_cstate = CriterionState.NEEDS_REVIEW.value
                else:
                    next_cstate = CriterionState.VERIFIED.value
            elif status == EvidenceStatus.STALE:
                next_cstate = CriterionState.STALE.value
            elif be_status == "NEEDS_REVIEW" and cur_cstate not in (CriterionState.DISPROVEN.value, CriterionState.BLOCKED.value, CriterionState.VERIFIED.value):
                next_cstate = CriterionState.NEEDS_REVIEW.value
            elif cur_cstate not in (CriterionState.DISPROVEN.value, CriterionState.BLOCKED.value):
                if exit_status not in (0, None):
                    next_cstate = CriterionState.FAILED.value
                elif cur_cstate != CriterionState.VERIFIED.value:
                    next_cstate = CriterionState.IN_PROGRESS.value

            conn.execute(
                """
                UPDATE criteria
                SET state = ?, evidence_refs_json = ?, updated_at = ?
                WHERE objective_id = ? AND criterion_id = ?
                """,
                (next_cstate, json.dumps(refs), now, objective_id, criterion_id),
            )

            new_obj_rev = cur_rev + 1
            conn.execute(
                "UPDATE objectives SET revision = ?, updated_at = ? WHERE objective_id = ? AND revision = ?",
                (new_obj_rev, now, objective_id, cur_rev),
            )
            self.store._append_event(
                conn,
                objective_id=objective_id,
                objective_revision=new_obj_rev,
                event_type="VERIFICATION_RECORDED",
                session_id=session_id,
                from_state=cur_cstate,
                to_state=next_cstate,
                payload={
                    "verification_id": ver_id,
                    "criterion_id": criterion_id,
                    "method_id": method_id,
                    "verification_level": int(level),
                    "evidence_status": status.value,
                    "provenance": provenance,
                    "source_event_id": evidence_envelope.source_event_id if envelope_is_bound and evidence_envelope else "",
                    "reason": summary_reason,
                },
                created_at=now,
            )
            row = conn.execute("SELECT * FROM verification_records WHERE verification_id = ?", (ver_id,)).fetchone()
            return self._row_to_verif(row)  # type: ignore[arg-type]

    def list_verifications(self, objective_id: str, *, criterion_id: str | None = None) -> list[dict[str, Any]]:
        with self.store._tx(write=False) as conn:
            if criterion_id:
                rows = conn.execute(
                    "SELECT * FROM verification_records WHERE objective_id = ? AND criterion_id = ? ORDER BY sequence_num ASC",
                    (objective_id, criterion_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM verification_records WHERE objective_id = ? ORDER BY sequence_num ASC",
                    (objective_id,),
                ).fetchall()
            return [self._row_to_verif(r) for r in rows]

    @staticmethod
    def _row_to_verif(r: Any) -> dict[str, Any]:
        envelope = json.loads(r["evidence_envelope_json"] or "{}") if "evidence_envelope_json" in r.keys() else {}
        return {
            "verification_id": r["verification_id"],
            "objective_id": r["objective_id"],
            "criterion_id": r["criterion_id"],
            "session_id": str(envelope.get("session_id") or ""),
            "method_id": r["method_id"],
            "method_kind": r["method_kind"],
            "test_manifest": json.loads(r["test_manifest_json"] or "[]"),
            "evidence_ref": r["evidence_ref"],
            "sequence_num": int(r["sequence_num"]),
            "executed_at": float(r["executed_at"]),
            "exit_status": r["exit_status"],
            "tests_executed": int(r["tests_executed"]),
            "passed_count": int(r["passed_count"]),
            "failed_count": int(r["failed_count"]),
            "skipped_count": int(r["skipped_count"]),
            "result_summary": r["result_summary"],
            "input_expected": json.loads(r["input_expected_json"] or "{}"),
            "mock_info": json.loads(r["mock_info_json"] or "{}"),
            "impl_fingerprint": r["impl_fingerprint"],
            "test_fingerprint": r["test_fingerprint"],
            "verification_scope": r["verification_scope"],
            "provenance": r["provenance"],
            "verification_level": int(r["verification_level"]),
            "evidence_status": r["evidence_status"],
            "revision": int(r["revision"]),
            "behavioural_evidence": json.loads(r["behavioural_evidence_json"] or "{}") if "behavioural_evidence_json" in r.keys() else {},
            "evidence_envelope": envelope,
            "source_event_id": str(r["source_event_id"] or "") if "source_event_id" in r.keys() else "",
        }
