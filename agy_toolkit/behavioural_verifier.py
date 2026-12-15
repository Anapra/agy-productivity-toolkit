"""Criterion-specific behavioural proof, runtime execution tracing, and defect discrimination (Stage 8.1, stdlib-only)."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


_SKIP_DIRS = frozenset({".git", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv", ".agy"})
_TRIVIAL_SKIP_DECORATORS = {"skip", "skipif", "xfail"}
_MOCK_NAMES = {"patch", "setattr", "mock"}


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


def _is_constant_expr(node: ast.AST) -> bool:
    """Return True when an AST expression evaluates only literal constants."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant_expr(elt) for elt in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is None or _is_constant_expr(k)) and _is_constant_expr(v)
            for k, v in zip(node.keys, node.values)
        )
    if isinstance(node, ast.UnaryOp):
        return _is_constant_expr(node.operand)
    if isinstance(node, ast.BinOp):
        return _is_constant_expr(node.left) and _is_constant_expr(node.right)
    if isinstance(node, ast.BoolOp):
        return all(_is_constant_expr(v) for v in node.values)
    if isinstance(node, ast.Compare):
        return _is_constant_expr(node.left) and all(_is_constant_expr(c) for c in node.comparators)
    if isinstance(node, ast.IfExp):
        return _is_constant_expr(node.test) and _is_constant_expr(node.body) and _is_constant_expr(node.orelse)
    return False


def _extract_names_and_roots(node: ast.AST) -> set[str]:
    """Collect variable and attribute root names referenced inside an expression."""
    out: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            out.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            cur: ast.AST = sub
            while isinstance(cur, ast.Attribute):
                out.add(cur.attr)
                cur = cur.value
            if isinstance(cur, ast.Name):
                out.add(cur.id)
    return out


def _collect_target_assigned_names(target: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(target):
        if isinstance(sub, ast.Name):
            names.add(sub.id)
    return names


def _extract_decorator_name(dec: ast.AST) -> str:
    if isinstance(dec, ast.Call):
        return _extract_decorator_name(dec.func)
    if isinstance(dec, ast.Attribute):
        return dec.attr.lower()
    if isinstance(dec, ast.Name):
        return dec.id.lower()
    return ""


def _is_skip_decorator(dec: ast.AST) -> bool:
    name = _extract_decorator_name(dec)
    if name in ("skip",):
        return True
    if name in ("skipif", "unittest.skipif") and isinstance(dec, ast.Call) and dec.args:
        arg0 = dec.args[0]
        if isinstance(arg0, ast.Constant) and bool(arg0.value):
            return True
    return False


def _has_unconditional_skip_body(body: list[ast.stmt]) -> bool:
    for stmt in body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            fn = stmt.value.func
            attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if attr == "skip":
                return True
        if isinstance(stmt, ast.Raise) and stmt.exc is not None:
            fn = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
            attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if "skiptest" in attr.lower():
                return True
    return False


def extract_target_symbols(
    workspace_dir: str,
    impl_paths: list[str],
    criterion: dict[str, Any] | None = None,
) -> list[str]:
    """Identify candidate implementation symbols from criterion metadata, git diffs, and impl AST."""
    crit = criterion or {}
    spec = crit.get("spec") if isinstance(crit.get("spec"), dict) else crit
    explicit = list(spec.get("target_symbols") or crit.get("target_symbols") or [])
    symbols: list[str] = [str(s).strip() for s in explicit if isinstance(s, str) and str(s).strip()]

    ws_real = os.path.realpath(workspace_dir) if workspace_dir else ""
    text_blob = " ".join(
        str(x or "")
        for x in (
            crit.get("description"),
            spec.get("expected_behaviour"),
            spec.get("title"),
        )
    )
    # Extract explicit func() or dotted references like `calc.add` or `add(a, b)`
    text_syms = set(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", text_blob))

    for rel in impl_paths:
        rel_clean = str(rel or "").lstrip("./")
        if not rel_clean.endswith(".py") or not ws_real:
            continue
        full = os.path.realpath(os.path.join(ws_real, rel_clean))
        if not full.startswith(ws_real + os.sep) or not os.path.isfile(full):
            continue
        stem = os.path.splitext(os.path.basename(rel_clean))[0]
        mod_dotted = os.path.splitext(rel_clean)[0].replace("/", ".")
        try:
            src = Path(full).read_text(encoding="utf-8")
            tree = ast.parse(src, filename=rel_clean)
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue

        defined: list[str] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not node.name.startswith("_") or node.name in text_syms:
                    defined.append(node.name)
                if isinstance(node, ast.ClassDef):
                    for m in node.body:
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and (not m.name.startswith("_") or m.name == "__call__"):
                            defined.append(f"{node.name}.{m.name}")

        # Prefer symbols mentioned in requirements or modified vs HEAD; fall back to defined symbols
        mentioned = [s for s in defined if s.split(".")[-1] in text_syms]
        selected = mentioned or defined
        for sym in selected:
            qual = f"{mod_dotted}.{sym}"
            short_qual = f"{stem}.{sym}"
            for cand in (qual, short_qual):
                if cand not in symbols:
                    break
            else:
                continue
            symbols.append(short_qual)
    return symbols


def analyze_python_test_file_behaviour(
    full_path: str,
    rel_path: str,
    *,
    impl_paths: list[str] | None = None,
    impl_stems: set[str] | None = None,
    target_symbols: list[str] | None = None,
    node_filter: str = "",
    k_expr: str = "",
) -> dict[str, Any]:
    """Perform intra-module call + assertion dataflow/side-effect + skip/mock analysis on a Python test file."""
    try:
        src = Path(full_path).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel_path)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {
            "manifest": [],
            "assertions": 0,
            "imports": set(),
            "mock_targets": [],
            "bypasses_target": False,
            "target_called_static": False,
            "behaviour_checked_static": False,
            "ambiguous_indirect": False,
            "all_skipped_static": False,
            "per_test": [],
            "checked_expressions": [],
        }

    target_stems = {s.lower() for s in (impl_stems or set()) if s}
    for ip in (impl_paths or []):
        if isinstance(ip, str) and ip.strip():
            target_stems.add(os.path.splitext(os.path.basename(ip))[0].lower())
    target_symbol_tails = {s.split(".")[-1].lower() for s in (target_symbols or []) if s}

    # Build import alias resolution
    imports: set[str] = set()
    imported_module_aliases: dict[str, str] = {}   # local_name -> module_stem
    imported_symbol_aliases: dict[str, tuple[str, str]] = {}  # local_name -> (module_stem, symbol_name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0].lower()
                last = alias.name.split(".")[-1].lower()
                imports.add(root)
                imports.add(last)
                local = (alias.asname or alias.name.split(".")[0]).lower()
                imported_module_aliases[local] = last if last in target_stems else root
        elif isinstance(node, ast.ImportFrom) and node.module:
            mod_full = node.module.lower()
            mod_root = mod_full.split(".")[0]
            mod_last = mod_full.split(".")[-1]
            imports.add(mod_root)
            imports.add(mod_full)
            imports.add(mod_last)
            effective_stem = mod_last if mod_last in target_stems else mod_root
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = (alias.asname or alias.name).lower()
                imported_symbol_aliases[local] = (effective_stem, alias.name.lower())

    def _is_target_symbol_ref(expr: ast.AST, extra_tainted: set[str] | None = None) -> bool:
        tainted = extra_tainted or set()
        if isinstance(expr, ast.Name):
            low = expr.id.lower()
            if low in tainted:
                return True
            if low in imported_symbol_aliases:
                stem, _sym = imported_symbol_aliases[low]
                if not target_stems or stem in target_stems:
                    return True
                if target_symbol_tails and _sym in target_symbol_tails:
                    return True
            return False
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            root_low = expr.value.id.lower()
            if root_low in tainted:
                return True
            if root_low in imported_module_aliases:
                stem = imported_module_aliases[root_low]
                if not target_stems or stem in target_stems:
                    return True
            if root_low in imported_symbol_aliases:
                stem, _sym = imported_symbol_aliases[root_low]
                if not target_stems or stem in target_stems:
                    return True
        return False

    # Index same-file helpers and fixtures
    local_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    fixtures: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and not top.name.startswith("test"):
            local_funcs[top.name] = top
            if any("fixture" in _extract_decorator_name(d) for d in top.decorator_list):
                fixtures[top.name] = top

    def _call_target_name(call: ast.Call) -> str:
        fn = call.func
        if isinstance(fn, ast.Name):
            return fn.id
        if isinstance(fn, ast.Attribute):
            return fn.attr
        return ""

    def _extract_patched_targets(fnode: ast.AST, extra_decs: list[ast.expr] | None = None) -> list[str]:
        m_targets: list[str] = []
        for sub in ast.walk(fnode):
            if isinstance(sub, ast.Call):
                fn = sub.func
                attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                if attr in {"patch", "setattr"} and sub.args:
                    a0 = sub.args[0]
                    if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                        m_targets.append(a0.value)
                    elif attr == "setattr" and len(sub.args) >= 2:
                        if isinstance(a0, ast.Name) and isinstance(sub.args[1], ast.Constant) and isinstance(sub.args[1].value, str):
                            stem = imported_module_aliases.get(a0.id.lower(), a0.id.lower())
                            m_targets.append(f"{stem}.{sub.args[1].value}")
                elif attr == "object" and isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id == "patch":
                    if sub.args and isinstance(sub.args[0], ast.Name) and len(sub.args) >= 2 and isinstance(sub.args[1], ast.Constant):
                        stem = imported_module_aliases.get(sub.args[0].id.lower(), sub.args[0].id.lower())
                        m_targets.append(f"{stem}.{sub.args[1].value}")
        for dec in (extra_decs or []):
            if isinstance(dec, ast.Call):
                dfn = dec.func
                dattr = dfn.attr if isinstance(dfn, ast.Attribute) else (dfn.id if isinstance(dfn, ast.Name) else "")
                if dattr in {"patch", "object"} and dec.args:
                    a0 = dec.args[0]
                    if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                        m_targets.append(a0.value)
                    elif dattr == "object" and isinstance(a0, ast.Name) and len(dec.args) >= 2 and isinstance(dec.args[1], ast.Constant):
                        stem = imported_module_aliases.get(a0.id.lower(), a0.id.lower())
                        m_targets.append(f"{stem}.{dec.args[1].value}")
        return m_targets

    def _summarize_helper(fname: str, visited: set[str] | None = None) -> dict[str, Any]:
        """Compute whether a same-file helper calls target, returns target result, or asserts on target."""
        vis = set(visited or set())
        if fname in vis or fname not in local_funcs:
            return {"calls_target": False, "returns_target": False, "asserts_target": False, "ambiguous": False}
        vis.add(fname)
        fn = local_funcs[fname]
        param_names = {a.arg.lower() for a in fn.args.args}
        tainted = set(param_names)  # conservative within helper body, validated by caller args!
        calls_target = False
        returns_target = False
        asserts_target = False
        ambiguous = False

        def _expr_uses_target_or_param(expr: ast.AST, call_tainted: set[str]) -> tuple[bool, bool]:
            """Return `(uses_direct_target, uses_callable_param)`."""
            direct = False
            via_param = False
            for sub in ast.walk(expr):
                if isinstance(sub, ast.Call):
                    if _is_target_symbol_ref(sub.func, call_tainted):
                        direct = True
                    elif isinstance(sub.func, ast.Name) and sub.func.id in local_funcs:
                        sub_sum = _summarize_helper(sub.func.id, vis)
                        if sub_sum["calls_target"] and sub_sum["returns_target"]:
                            direct = True
                        if sub_sum["asserts_target"]:
                            direct = True
                    elif isinstance(sub.func, ast.Name) and sub.func.id.lower() in param_names:
                        via_param = True
                elif isinstance(sub, ast.Name) and sub.id in call_tainted:
                    if sub.id.lower() in param_names:
                        via_param = True
                    else:
                        direct = True
            return direct, via_param

        direct_tainted: set[str] = set()
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Assign):
                d, p = _expr_uses_target_or_param(sub.value, direct_tainted)
                if d:
                    calls_target = True
                    direct_tainted |= _collect_target_assigned_names(sub.targets[0])
                elif p:
                    tainted |= _collect_target_assigned_names(sub.targets[0])
            elif isinstance(sub, ast.Return) and sub.value is not None:
                d, p = _expr_uses_target_or_param(sub.value, direct_tainted)
                if d or p:
                    returns_target = True
                if d:
                    calls_target = True
            elif isinstance(sub, ast.Assert):
                if not _is_constant_expr(sub.test):
                    d, p = _expr_uses_target_or_param(sub.test, direct_tainted)
                    if d:
                        calls_target = True
                        asserts_target = True
                    elif p:
                        asserts_target = True
            elif isinstance(sub, ast.Expr) and isinstance(sub.value, ast.Call):
                if _is_target_symbol_ref(sub.value.func, direct_tainted):
                    calls_target = True
                elif isinstance(sub.value.func, ast.Name) and sub.value.func.id in local_funcs:
                    hs = _summarize_helper(sub.value.func.id, vis)
                    calls_target = calls_target or hs["calls_target"]
                    asserts_target = asserts_target or hs["asserts_target"]
                elif _is_assertion_call(sub.value) and not _is_constant_expr(sub.value):
                    d, p = _expr_uses_target_or_param(sub.value, direct_tainted)
                    if d or p:
                        asserts_target = True
        return {
            "calls_target": calls_target,
            "returns_target": returns_target,
            "asserts_target": asserts_target,
            "ambiguous": ambiguous,
        }

    def _is_assertion_call(call: ast.Call) -> bool:
        fn = call.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
        return attr.startswith("assert") or attr in {"raises", "warns", "fail"}

    def _analyze_test_func(
        fnode: ast.FunctionDef | ast.AsyncFunctionDef,
        qual: str,
        cls_decs: list[ast.expr] | None = None,
    ) -> dict[str, Any]:
        all_decs = list(cls_decs or []) + list(fnode.decorator_list)
        skipped_static = any(_is_skip_decorator(d) for d in all_decs) or _has_unconditional_skip_body(fnode.body)
        local_mocks = _extract_patched_targets(fnode, all_decs)
        bypasses = any(mt.split(".", 1)[0].lower() in target_stems for mt in local_mocks) if target_stems else False

        target_tainted: set[str] = set()
        side_effect_objs: set[str] = set()
        target_module_names = {
            alias for alias, stem in imported_module_aliases.items()
            if not target_stems or stem in target_stems
        }
        target_symbol_instances: set[str] = set()

        # Check fixtures injected as test parameters
        for arg in fnode.args.args:
            if arg.arg in fixtures:
                fix = fixtures[arg.arg]
                for sub in ast.walk(fix):
                    if isinstance(sub, ast.Return) and sub.value is not None:
                        if any(isinstance(c, ast.Call) and _is_target_symbol_ref(c.func) for c in ast.walk(sub.value)):
                            target_tainted.add(arg.arg)

        target_called = False
        behaviour_checked = False
        ambiguous_indirect = False
        non_trivial_assertions = 0
        checked_exprs: list[str] = []

        def _expr_contains_target_call(expr: ast.AST) -> bool:
            for sub in ast.walk(expr):
                if isinstance(sub, ast.Call):
                    if _is_target_symbol_ref(sub.func, target_symbol_instances):
                        # Make sure this call isn't mocked out inside the test
                        callee_tail = _call_target_name(sub).lower()
                        if any(callee_tail == mt.split(".")[-1].lower() for mt in local_mocks):
                            continue
                        return True
                    if isinstance(sub.func, ast.Name) and sub.func.id in local_funcs:
                        hs = _summarize_helper(sub.func.id)
                        if hs["calls_target"] and hs["returns_target"]:
                            return True
                        # Local assertion helper called with a target function/symbol
                        if hs["asserts_target"] and any(_is_target_symbol_ref(a) for a in sub.args):
                            return True
            return False

        def _record_call_side_effects(call: ast.Call) -> None:
            if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
                side_effect_objs.add(call.func.value.id)
            for a in list(call.args) + [kw.value for kw in call.keywords]:
                for nm in _extract_names_and_roots(a):
                    if nm not in {"True", "False", "None"}:
                        side_effect_objs.add(nm)

        def _is_constant_assertion_call(call: ast.Call) -> bool:
            if not call.args and not call.keywords:
                return True
            return all(_is_constant_expr(a) for a in call.args) and all(_is_constant_expr(kw.value) for kw in call.keywords)

        def _expr_depends_on_target(expr: ast.AST) -> bool:
            if _is_constant_expr(expr):
                return False
            if _expr_contains_target_call(expr):
                return True
            names = _extract_names_and_roots(expr)
            if names & target_tainted:
                return True
            if target_called and (names & (side_effect_objs | target_module_names)):
                return True
            return False

        def _walk_stmts(stmts: list[ast.stmt]) -> None:
            nonlocal target_called, behaviour_checked, ambiguous_indirect, non_trivial_assertions
            for stmt in stmts:
                if isinstance(stmt, ast.Assign):
                    val_calls_target = _expr_contains_target_call(stmt.value)
                    val_refs_tainted = bool(_extract_names_and_roots(stmt.value) & target_tainted)
                    if val_calls_target:
                        target_called = True
                        for sub in ast.walk(stmt.value):
                            if isinstance(sub, ast.Call) and _is_target_symbol_ref(sub.func):
                                _record_call_side_effects(sub)
                                # Constructing a target class taints the instance
                                if isinstance(sub.func, ast.Name):
                                    sym_name = sub.func.id
                                    if sym_name and sym_name[0].isupper():
                                        target_symbol_instances.update(
                                            n.lower() for n in _collect_target_assigned_names(stmt.targets[0])
                                        )
                        for tgt in stmt.targets:
                            target_tainted.update(_collect_target_assigned_names(tgt))
                    elif val_refs_tainted:
                        for tgt in stmt.targets:
                            target_tainted.update(_collect_target_assigned_names(tgt))
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    if _expr_contains_target_call(stmt.value) or bool(_extract_names_and_roots(stmt.value) & target_tainted):
                        if _expr_contains_target_call(stmt.value):
                            target_called = True
                        target_tainted.update(_collect_target_assigned_names(stmt.target))
                elif isinstance(stmt, ast.Assert):
                    if not _is_constant_expr(stmt.test):
                        non_trivial_assertions += 1
                        if _expr_contains_target_call(stmt.test):
                            target_called = True
                            behaviour_checked = True
                            checked_exprs.append(f"assert {ast.unparse(stmt.test)[:120]}")
                        elif _expr_depends_on_target(stmt.test):
                            behaviour_checked = True
                            checked_exprs.append(f"assert {ast.unparse(stmt.test)[:120]}")
                elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                    call = stmt.value
                    if _is_assertion_call(call):
                        if not _is_constant_assertion_call(call):
                            non_trivial_assertions += 1
                            if _expr_contains_target_call(call):
                                target_called = True
                                behaviour_checked = True
                                checked_exprs.append(ast.unparse(call)[:120])
                            elif _expr_depends_on_target(call):
                                behaviour_checked = True
                                checked_exprs.append(ast.unparse(call)[:120])
                    elif isinstance(call.func, ast.Name) and call.func.id in local_funcs:
                        hs = _summarize_helper(call.func.id)
                        passed_target_fn = any(_is_target_symbol_ref(a) for a in call.args)
                        if hs["calls_target"] or passed_target_fn:
                            target_called = True
                            if hs["asserts_target"]:
                                behaviour_checked = True
                                checked_exprs.append(ast.unparse(call)[:120])
                    elif _is_target_symbol_ref(call.func, target_symbol_instances):
                        callee_tail = _call_target_name(call).lower()
                        if not any(callee_tail == mt.split(".")[-1].lower() for mt in local_mocks):
                            target_called = True
                            _record_call_side_effects(call)
                    else:
                        # Callback / indirect external runner receiving target symbol without inspectable helper body
                        if any(_is_target_symbol_ref(a) for a in call.args) or any(_is_target_symbol_ref(kw.value) for kw in call.keywords):
                            ambiguous_indirect = True
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    is_raises = any(
                        isinstance(it.context_expr, ast.Call)
                        and (
                            (isinstance(it.context_expr.func, ast.Attribute) and it.context_expr.func.attr in {"raises", "warns"})
                            or (isinstance(it.context_expr.func, ast.Name) and it.context_expr.func.id in {"raises", "warns"})
                        )
                        for it in stmt.items
                    )
                    prev_called = target_called
                    _walk_stmts(stmt.body)
                    if is_raises and any(_expr_contains_target_call(s) for s in stmt.body):
                        non_trivial_assertions += 1
                        target_called = True
                        behaviour_checked = True
                        checked_exprs.append("with raises(...)")
                    elif is_raises and target_called and not prev_called:
                        non_trivial_assertions += 1
                        behaviour_checked = True
                elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While)):
                    _walk_stmts(stmt.body)
                    _walk_stmts(stmt.orelse)
                elif isinstance(stmt, ast.Try):
                    _walk_stmts(stmt.body)
                    for h in stmt.handlers:
                        _walk_stmts(h.body)
                    _walk_stmts(stmt.orelse)
                    _walk_stmts(stmt.finalbody)

        _walk_stmts(fnode.body)

        if bypasses:
            target_called = False
            behaviour_checked = False
        if skipped_static:
            target_called = False
            behaviour_checked = False

        return {
            "node_id": f"{rel_path}::{qual}",
            "skipped_static": skipped_static,
            "assertions": non_trivial_assertions,
            "target_called_static": target_called,
            "behaviour_checked_static": behaviour_checked,
            "ambiguous_indirect": ambiguous_indirect,
            "mock_targets": local_mocks,
            "bypasses_target": bypasses,
            "checked_expressions": checked_exprs[:10],
        }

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

    per_test: list[dict[str, Any]] = []
    manifest: list[str] = []
    all_mocks: list[str] = []
    all_checked_exprs: list[str] = []
    total_assertions = 0

    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name.startswith("test"):
            if _matches_filter(top.name):
                res = _analyze_test_func(top, top.name)
                per_test.append(res)
                manifest.append(res["node_id"])
                total_assertions += res["assertions"]
                all_mocks.extend(res["mock_targets"])
                all_checked_exprs.extend(res["checked_expressions"])
        elif isinstance(top, ast.ClassDef) and ("Test" in top.name or rel_path.endswith(".py")):
            cls_decs = list(top.decorator_list)
            for item in top.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                    if _matches_filter(item.name, top.name):
                        res = _analyze_test_func(item, f"{top.name}.{item.name}", cls_decs=cls_decs)
                        per_test.append(res)
                        manifest.append(res["node_id"])
                        total_assertions += res["assertions"]
                        all_mocks.extend(res["mock_targets"])
                        all_checked_exprs.extend(res["checked_expressions"])

    bypasses_target = any(t["bypasses_target"] for t in per_test)
    active_tests = [t for t in per_test if not t["skipped_static"]]
    all_skipped = bool(per_test) and not active_tests
    target_called_static = any(t["target_called_static"] for t in active_tests)
    behaviour_checked_static = any(t["behaviour_checked_static"] for t in active_tests)
    ambiguous_indirect = any(t["ambiguous_indirect"] for t in active_tests) and not behaviour_checked_static

    return {
        "manifest": manifest,
        "assertions": total_assertions,
        "imports": imports,
        "mock_targets": all_mocks,
        "bypasses_target": bypasses_target,
        "target_called_static": target_called_static,
        "behaviour_checked_static": behaviour_checked_static,
        "ambiguous_indirect": ambiguous_indirect,
        "all_skipped_static": all_skipped,
        "per_test": per_test,
        "checked_expressions": all_checked_exprs[:15],
    }


def _find_baseline_pytest_or_unittest_cmd(command: str, test_files: list[str], k_expr: str) -> list[str]:
    """Build a bounded, safe subprocess command using sys.executable for the specified test files."""
    if not test_files:
        return []
    use_unittest = bool(re.search(r"\bunittest\b", command or "", re.I)) and not re.search(r"\bpytest\b", command or "", re.I)
    if use_unittest:
        mods = [os.path.splitext(f)[0].replace("/", ".") for f in test_files[:15]]
        return [sys.executable, "-m", "unittest"] + mods
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"] + test_files[:20]
    if k_expr:
        cmd.extend(["-k", k_expr])
    return cmd


_TRACE_RUNNER_CODE = r"""
import json, os, sys

cfg = json.loads(sys.stdin.read())
ws_real = os.path.realpath(cfg["ws"])
if ws_real not in sys.path:
    sys.path.insert(0, ws_real)

target_files = {}
for p in cfg["target_files"]:
    rp = os.path.realpath(p)
    ap = os.path.abspath(p)
    rel = os.path.relpath(rp, ws_real)
    target_files[rp] = rel
    target_files[ap] = rel
    target_files[rel] = rel
    target_files[p] = rel
exercised = set()

def _tracer(frame, event, arg):
    if event == "call":
        rel = target_files.get(frame.f_code.co_filename)
        if rel is not None:
            name = frame.f_code.co_name
            if name != "<module>":
                exercised.add(f"{rel}::{name}")
    return None

rc = 1
if cfg["runner"] == "pytest":
    try:
        import pytest
        class _TracePlugin:
            def pytest_runtest_setup(self, item):
                sys.settrace(_tracer)
            def pytest_runtest_call(self, item):
                sys.settrace(_tracer)
            def pytest_runtest_teardown(self, item):
                sys.settrace(None)
        try:
            rc = int(pytest.main(cfg["args"], plugins=[_TracePlugin()]))
        finally:
            sys.settrace(None)
    except Exception as exc:
        print(json.dumps({"trace_ok": False, "error": str(exc), "rc": 1, "exercised": sorted(exercised)}))
        sys.exit(0)
else:
    import unittest
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    for mod in cfg["args"]:
        suite.addTests(loader.loadTestsFromName(mod))
    sys.settrace(_tracer)
    try:
        res = unittest.TextTestRunner(verbosity=0).run(suite)
        rc = 0 if res.wasSuccessful() else 1
    finally:
        sys.settrace(None)

print("AGY_TRACE_JSON:" + json.dumps({"trace_ok": True, "rc": int(rc), "exercised": sorted(exercised)}))
"""


def trace_python_test_targets(
    workspace_dir: str,
    *,
    command: str,
    test_files: list[str],
    impl_paths: list[str],
    k_expr: str = "",
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Execute correlated Python tests under bounded sys.settrace to observe real target execution."""
    ws_real = os.path.realpath(workspace_dir)
    target_real_files = [
        os.path.realpath(os.path.join(ws_real, p))
        for p in impl_paths
        if isinstance(p, str) and p.strip().endswith(".py") and os.path.isfile(os.path.realpath(os.path.join(ws_real, p)))
    ]
    existing_tests = [
        t for t in test_files
        if t.endswith(".py") and os.path.isfile(os.path.realpath(os.path.join(ws_real, t)))
    ]
    if not target_real_files or not existing_tests:
        return {"trace_available": False, "reason": "no_target_or_test_files", "exercised_symbols": [], "rc": None}

    use_unittest = bool(re.search(r"\bunittest\b", command or "", re.I)) and not re.search(r"\bpytest\b", command or "", re.I)
    if use_unittest:
        args = [os.path.splitext(t)[0].replace("/", ".") for t in existing_tests[:15]]
        runner = "unittest"
    else:
        args = ["-q", "-p", "no:cacheprovider"] + existing_tests[:20]
        if k_expr:
            args.extend(["-k", k_expr])
        runner = "pytest"

    payload = json.dumps({"ws": ws_real, "target_files": target_real_files, "runner": runner, "args": args})
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["AGY_DISABLE_HOOKS"] = "1"
    env["PYTHONPATH"] = ws_real + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _TRACE_RUNNER_CODE],
            input=payload,
            cwd=ws_real,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except Exception as exc:
        return {"trace_available": False, "reason": f"trace_exec_error:{exc}", "exercised_symbols": [], "rc": None}

    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("AGY_TRACE_JSON:"):
            try:
                parsed = json.loads(line[len("AGY_TRACE_JSON:"):])
                return {
                    "trace_available": bool(parsed.get("trace_ok")),
                    "exercised_symbols": list(parsed.get("exercised") or []),
                    "rc": parsed.get("rc"),
                    "stdout": proc.stdout[-400:],
                }
            except json.JSONDecodeError:
                break
    return {"trace_available": False, "reason": "trace_output_unparseable", "exercised_symbols": [], "rc": proc.returncode}


def _git_changed_against_ref(ws_real: str, rel_paths: list[str], ref: str = "HEAD") -> dict[str, bytes | None]:
    """Return `{rel_path: old_bytes_or_None_if_untracked}` for files differing from `ref`."""
    if not os.path.exists(os.path.join(ws_real, ".git")):
        return {}
    out: dict[str, bytes | None] = {}
    for raw_rel in rel_paths:
        rel = raw_rel.lstrip("./").replace("\\", "/")
        if not rel:
            continue
        cur_full = os.path.realpath(os.path.join(ws_real, rel))
        if not cur_full.startswith(ws_real + os.sep):
            continue
        cur_bytes = Path(cur_full).read_bytes() if os.path.isfile(cur_full) else None
        proc = subprocess.run(
            ["git", "-C", ws_real, "show", f"{ref}:{rel}"],
            capture_output=True,
            timeout=2.0,
        )
        if proc.returncode == 0:
            if cur_bytes != proc.stdout:
                out[rel] = proc.stdout
        elif cur_bytes is not None:
            # Verify ref exists at all before treating as newly untracked vs no git HEAD
            has_ref = subprocess.run(["git", "-C", ws_real, "rev-parse", "--verify", ref], capture_output=True, timeout=2.0)
            if has_ref.returncode == 0:
                out[rel] = None
    return out


def _build_isolated_workspace_copy(
    ws_real: str,
    tmp_dir: str,
    overrides: dict[str, bytes | None],
) -> None:
    """Materialize a fast non-destructive workspace snapshot with symlinked unchanged dirs."""
    override_roots = {rel.split("/", 1)[0] for rel in overrides}

    def _populate_dir(src_dir: str, dst_dir: str, rel_prefix: str) -> None:
        os.makedirs(dst_dir, exist_ok=True)
        for entry in os.listdir(src_dir):
            if entry in _SKIP_DIRS:
                continue
            src_item = os.path.join(src_dir, entry)
            dst_item = os.path.join(dst_dir, entry)
            rel_path = f"{rel_prefix}/{entry}" if rel_prefix else entry
            if rel_path in overrides:
                old_bytes = overrides[rel_path]
                if old_bytes is not None:
                    Path(dst_item).write_bytes(old_bytes)
                continue
            if os.path.isdir(src_item):
                if (
                    any(r.startswith(rel_path + "/") for r in overrides)
                    or (not rel_prefix and entry in override_roots)
                    or entry in ("tests", "test")
                ):
                    _populate_dir(src_item, dst_item, rel_path)
                else:
                    os.symlink(src_item, dst_item)
            else:
                if entry.endswith(".py") and (rel_prefix in ("tests", "test") or rel_prefix.startswith(("tests/", "test/"))):
                    shutil.copy2(src_item, dst_item)
                else:
                    os.symlink(src_item, dst_item)

    _populate_dir(ws_real, tmp_dir, "")


def _is_meaningful_test_failure(proc: subprocess.CompletedProcess[str]) -> bool:
    """Distinguish genuine test/assertion failures (rc=1 or failed>0) from syntax/import collection errors."""
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode == 0:
        return False
    if re.search(r"(\d+)\s+failed", out, re.I) or "FAILED" in out:
        return True
    if proc.returncode == 1 and not re.search(r"\bSyntaxError\b|\bModuleNotFoundError\b|\bImportError\b", out):
        return True
    return False


class _TargetedDefectMutator(ast.NodeTransformer):
    """Apply a single defect-targeted operator flip inside one exercised function."""

    def __init__(self, target_func_names: set[str]):
        self.target_func_names = target_func_names
        self.in_target = False
        self.mutated = False

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        was_in = self.in_target
        if node.name in self.target_func_names and not self.mutated:
            self.in_target = True
            node = self.generic_visit(node)  # type: ignore[assignment]
            self.in_target = was_in
            return node
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        if self.in_target and not self.mutated:
            flip = {
                ast.Add: ast.Sub,
                ast.Sub: ast.Add,
                ast.Mult: ast.FloorDiv,
            }.get(type(node.op))
            if flip is not None:
                self.mutated = True
                return ast.copy_location(ast.BinOp(left=node.left, op=flip(), right=node.right), node)
        return self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        if self.in_target and not self.mutated and len(node.ops) == 1:
            flip = {
                ast.Gt: ast.Lt,
                ast.GtE: ast.LtE,
                ast.Lt: ast.Gt,
                ast.LtE: ast.GtE,
                ast.Eq: ast.NotEq,
                ast.NotEq: ast.Eq,
            }.get(type(node.ops[0]))
            if flip is not None:
                self.mutated = True
                return ast.copy_location(ast.Compare(left=node.left, ops=[flip()], comparators=node.comparators), node)
        return self.generic_visit(node)


def probe_defect_discrimination(
    workspace_dir: str,
    *,
    command: str,
    test_files: list[str],
    impl_paths: list[str],
    exercised_symbols: list[str] | None = None,
    prior_verifications: list[dict[str, Any]] | None = None,
    current_impl_fp: str = "",
    k_expr: str = "",
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Verify whether the current test distinguishes defective vs fixed behaviour non-destructively."""
    ws_real = os.path.realpath(workspace_dir)
    relevant_tests = [
        t for t in test_files
        if t.endswith(".py")
        and "unrelated" not in os.path.basename(t).lower()
        and os.path.isfile(os.path.realpath(os.path.join(ws_real, t)))
    ]
    if not relevant_tests:
        return {"defect_discriminated": False, "baseline_failure_observed": False, "baseline_source": "none", "reason": "no_relevant_test_files"}

    cmd = _find_baseline_pytest_or_unittest_cmd(command, relevant_tests, k_expr)
    if not cmd:
        return {"defect_discriminated": False, "baseline_failure_observed": False, "baseline_source": "none", "reason": "no_baseline_runner"}

    # 1. Pre-fix git HEAD (or parent HEAD~1 if committed) isolated comparison
    baseline_ref = ""
    overrides = _git_changed_against_ref(ws_real, impl_paths, ref="HEAD")
    if overrides and any(v is not None for v in overrides.values()):
        baseline_ref = "git_head_pre_edit"
    elif impl_paths and os.path.exists(os.path.join(ws_real, ".git")):
        parent_overrides = _git_changed_against_ref(ws_real, impl_paths, ref="HEAD~1")
        if parent_overrides and any(v is not None for v in parent_overrides.values()):
            overrides = parent_overrides
            baseline_ref = "git_parent_pre_edit"

    if baseline_ref and overrides:
        with tempfile.TemporaryDirectory(prefix="agy_baseline_") as tmp_dir:
            _build_isolated_workspace_copy(ws_real, tmp_dir, overrides)
            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            env["AGY_DISABLE_HOOKS"] = "1"
            env["PYTHONPATH"] = tmp_dir
            try:
                proc = subprocess.run(cmd, cwd=tmp_dir, env=env, capture_output=True, text=True, timeout=timeout_seconds)
            except Exception as exc:
                return {"defect_discriminated": False, "baseline_failure_observed": False, "baseline_source": baseline_ref, "reason": f"baseline_exec_error:{exc}"}
            if _is_meaningful_test_failure(proc):
                return {
                    "defect_discriminated": True,
                    "baseline_failure_observed": True,
                    "baseline_source": baseline_ref,
                    "reason": f"Targeted tests failed on pre-fix baseline ({baseline_ref}) and passed on corrected implementation",
                }
            if proc.returncode != 0:
                return {
                    "defect_discriminated": None,
                    "baseline_failure_observed": False,
                    "baseline_source": baseline_ref,
                    "reason": f"Baseline test runner could not execute cleanly (exit_code={proc.returncode})",
                }
            return {
                "defect_discriminated": False,
                "baseline_failure_observed": False,
                "baseline_source": baseline_ref,
                "reason": "Tests passed even on the pre-fix baseline implementation (defect not discriminated)",
            }

    # 2. Prior failing run on earlier impl_fingerprint within the objective
    if prior_verifications:
        rel_set = {t.lstrip("./") for t in relevant_tests}
        for pv in prior_verifications:
            if pv.get("exit_status") not in (None, 0) and int(pv.get("failed_count") or 0) > 0:
                p_fp = str(pv.get("impl_fingerprint") or "")
                p_manifest = {m.split("::", 1)[0].lstrip("./") for m in (pv.get("test_manifest") or [])}
                if (not current_impl_fp or p_fp != current_impl_fp) and (not p_manifest or (p_manifest & rel_set)):
                    return {
                        "defect_discriminated": True,
                        "baseline_failure_observed": True,
                        "baseline_source": "prior_failing_run",
                        "reason": "Prior verification run on pre-fix implementation failed on correlated test(s) and passes now",
                    }

    # 3. Targeted defect mutation on ONLY an actually exercised target symbol (non-git fallback)
    target_fn_names = {s.split("::")[-1].split(".")[-1] for s in (exercised_symbols or []) if s}
    if target_fn_names:
        for ip in impl_paths:
            rel_ip = ip.lstrip("./")
            full_ip = os.path.realpath(os.path.join(ws_real, rel_ip))
            if not rel_ip.endswith(".py") or not os.path.isfile(full_ip):
                continue
            try:
                src = Path(full_ip).read_text(encoding="utf-8")
                tree = ast.parse(src)
            except (OSError, SyntaxError, UnicodeDecodeError):
                continue
            mutator = _TargetedDefectMutator(target_fn_names)
            mut_tree = mutator.visit(tree)
            if not mutator.mutated:
                continue
            ast.fix_missing_locations(mut_tree)
            mut_src = ast.unparse(mut_tree).encode("utf-8")
            with tempfile.TemporaryDirectory(prefix="agy_mutant_") as tmp_dir:
                _build_isolated_workspace_copy(ws_real, tmp_dir, {rel_ip: mut_src})
                env = dict(os.environ)
                env["PYTHONDONTWRITEBYTECODE"] = "1"
                env["AGY_DISABLE_HOOKS"] = "1"
                env["PYTHONPATH"] = tmp_dir
                try:
                    proc = subprocess.run(cmd, cwd=tmp_dir, env=env, capture_output=True, text=True, timeout=timeout_seconds)
                except Exception:
                    continue
                if _is_meaningful_test_failure(proc):
                    return {
                        "defect_discriminated": True,
                        "baseline_failure_observed": True,
                        "baseline_source": "targeted_defect_mutation",
                        "reason": f"Test caught targeted defect mutation in exercised symbol ({','.join(sorted(target_fn_names))})",
                    }
                return {
                    "defect_discriminated": False,
                    "baseline_failure_observed": False,
                    "baseline_source": "targeted_defect_mutation",
                    "reason": "Test still passed under targeted defect mutation of exercised symbol",
                }

    return {
        "defect_discriminated": None,
        "baseline_failure_observed": False,
        "baseline_source": "none",
        "reason": "No pre-fix baseline, prior defect failure, or targeted defect mutant available to prove discrimination",
    }


def evaluate_behavioural_evidence(
    *,
    workspace_dir: str,
    command: str,
    exit_status: int | None,
    test_files: list[str],
    test_manifest: list[str],
    criterion: dict[str, Any] | None,
    observed_changed_files: list[str] | None,
    file_analyses: list[dict[str, Any]],
    bypasses_target: bool = False,
    prior_verifications: list[dict[str, Any]] | None = None,
    current_impl_fp: str = "",
    k_expr: str = "",
    run_runtime_probes: bool = True,
) -> dict[str, Any]:
    """Combine static AST dataflow, runtime sys.settrace, and defect discrimination into behavioural evidence."""
    crit = criterion or {}
    spec = crit.get("spec") if isinstance(crit.get("spec"), dict) else crit
    cscope = str(spec.get("criterion_scope") or "")
    ctype = str(crit.get("criterion_type") or spec.get("type") or "")
    require_discrimination = bool(
        spec.get("require_defect_discrimination")
        or cscope == "defect_regression"
        or ctype == "regression_tests" and cscope != "regression_suite"
    )

    impl_paths = sorted(
        {
            p.lstrip("./")
            for p in list(spec.get("relevant_impl_paths") or []) + list(spec.get("watched_paths") or []) + list(observed_changed_files or [])
            if isinstance(p, str) and p.strip() and not _is_test_path(p)
        }
    )
    target_symbols = extract_target_symbols(workspace_dir, impl_paths, crit)
    checked_expressions: list[str] = []
    for fa in file_analyses:
        checked_expressions.extend(fa.get("checked_expressions") or [])

    target_called_static = any(fa.get("target_called_static") for fa in file_analyses)
    behaviour_checked_static = any(fa.get("behaviour_checked_static") for fa in file_analyses)
    ambiguous_indirect = any(fa.get("ambiguous_indirect") for fa in file_analyses) and not behaviour_checked_static
    all_skipped_static = bool(file_analyses) and all(fa.get("all_skipped_static") for fa in file_analyses)

    exercised_symbols: list[str] = []
    trace_info: dict[str, Any] = {"trace_available": False, "exercised_symbols": []}
    relevant_non_unrelated_tests = [t for t in test_files if "unrelated" not in os.path.basename(t).lower()]
    if run_runtime_probes and exit_status == 0 and relevant_non_unrelated_tests and not bypasses_target and not all_skipped_static:
        trace_info = trace_python_test_targets(
            workspace_dir,
            command=command,
            test_files=relevant_non_unrelated_tests,
            impl_paths=impl_paths,
            k_expr=k_expr,
        )
        exercised_symbols = list(trace_info.get("exercised_symbols") or [])

    # Target exercised requires runtime execution when trace is available, never import-only!
    if bypasses_target or all_skipped_static:
        target_exercised = False
    elif trace_info.get("trace_available"):
        target_exercised = bool(exercised_symbols)
    else:
        target_exercised = bool(target_called_static)

    if not target_exercised:
        behaviour_checked = False
    elif ambiguous_indirect:
        behaviour_checked = False
    else:
        behaviour_checked = bool(behaviour_checked_static)

    notes: list[str] = []
    proof_parts: list[str] = []
    if trace_info.get("trace_available"):
        proof_parts.append("runtime_trace")
    elif target_called_static:
        proof_parts.append("ast_call_graph")
    if behaviour_checked:
        proof_parts.append("assertion_dataflow")

    disc_res: dict[str, Any] = {
        "defect_discriminated": None,
        "baseline_failure_observed": False,
        "baseline_source": "none",
        "reason": "",
    }
    if require_discrimination and run_runtime_probes and exit_status == 0 and target_exercised and behaviour_checked and not bypasses_target:
        disc_res = probe_defect_discrimination(
            workspace_dir,
            command=command,
            test_files=relevant_non_unrelated_tests,
            impl_paths=impl_paths,
            exercised_symbols=exercised_symbols,
            prior_verifications=prior_verifications,
            current_impl_fp=current_impl_fp,
            k_expr=k_expr,
        )
        if disc_res.get("baseline_source") not in (None, "none"):
            proof_parts.append(str(disc_res["baseline_source"]))
        if disc_res.get("reason"):
            notes.append(str(disc_res["reason"]))

    defect_discriminated = disc_res.get("defect_discriminated")
    baseline_failed = bool(disc_res.get("baseline_failure_observed"))
    corrected_passed = (exit_status == 0 and bool(test_manifest))

    if bypasses_target:
        analysis_status = "INADEQUATE"
        notes.append("Mock replaces or bypasses target implementation.")
    elif all_skipped_static or (trace_info.get("trace_available") and not exercised_symbols):
        analysis_status = "INADEQUATE"
        notes.append("Relevant target implementation was never executed during test run.")
    elif ambiguous_indirect:
        analysis_status = "NEEDS_REVIEW"
        notes.append("Indirect helper/callback relationship could not be verified without ambiguity.")
    elif target_exercised and not behaviour_checked:
        analysis_status = "INADEQUATE"
        notes.append("Target implementation executed, but assertions did not inspect its output or side effects.")
    elif require_discrimination and defect_discriminated is not True:
        analysis_status = "INADEQUATE"
        if defect_discriminated is False:
            notes.append("Test passed even on pre-fix/defective baseline; cannot verify bug fix.")
        else:
            notes.append("No defect-discriminating failure on defective baseline could be demonstrated.")
    elif target_exercised and behaviour_checked:
        analysis_status = "VERIFIED"
    else:
        analysis_status = "INADEQUATE"

    return {
        "test_identified": bool(test_manifest),
        "test_executed": bool(test_manifest and exit_status is not None),
        "target_exercised": bool(target_exercised),
        "behaviour_checked": bool(behaviour_checked),
        "defect_discriminated": defect_discriminated,
        "require_defect_discrimination": require_discrimination,
        "target_symbols": target_symbols,
        "exercised_symbols": exercised_symbols,
        "checked_expressions": checked_expressions[:15],
        "baseline_failure_observed": baseline_failed,
        "corrected_pass_observed": corrected_passed,
        "baseline_source": str(disc_res.get("baseline_source") or "none"),
        "proof_method": "+".join(proof_parts) if proof_parts else "static_inspection_only",
        "analysis_status": analysis_status,
        "ambiguous_indirect": ambiguous_indirect,
        "notes": notes,
    }
