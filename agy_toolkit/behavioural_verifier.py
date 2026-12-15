"""Criterion-specific behavioural proof, runtime execution tracing, and defect discrimination (Stage 8.1, stdlib-only)."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from agy_toolkit.evidence_envelope import EvidenceEnvelope, EvidenceProvenance, stable_fingerprint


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


def _scalar_fingerprint(value: Any) -> str:
    if type(value) not in (str, int, float, bool, type(None)):
        return ""
    try:
        encoded = json.dumps(
            [type(value).__name__, value],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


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
    text_names = {name.lower() for name in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]*\b", text_blob)}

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
        mentioned = [s for s in defined if s.split(".")[-1].lower() in text_syms | text_names]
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
    expected_behavior_spec: dict[str, Any] | None = None,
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
            "ambiguous_requires_review": True,
        }

    target_stems = {s.lower() for s in (impl_stems or set()) if s}
    for ip in (impl_paths or []):
        if isinstance(ip, str) and ip.strip():
            target_stems.add(os.path.splitext(os.path.basename(ip))[0].lower())
    # Build import alias resolution
    imports: set[str] = set()
    imported_module_aliases: dict[str, str] = {}   # local_name -> module_stem
    imported_symbol_aliases: dict[str, tuple[str, str]] = {}  # local_name -> (module_stem, symbol_name)
    expected_symbol = str((expected_behavior_spec or {}).get("symbol") or "").split(".")[-1].lower()
    target_symbol_tails = {expected_symbol} if expected_symbol else {
        s.split(".")[-1].lower() for s in (target_symbols or []) if s
    }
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
                if (not target_stems or stem in target_stems) and (
                    not target_symbol_tails or _sym in target_symbol_tails
                ):
                    return True
            return False
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            root_low = expr.value.id.lower()
            if root_low in tainted:
                return True
            if root_low in imported_module_aliases:
                stem = imported_module_aliases[root_low]
                if (not target_stems or stem in target_stems) and (
                    not target_symbol_tails or expr.attr.lower() in target_symbol_tails
                ):
                    return True
            if root_low in imported_symbol_aliases:
                stem, sym = imported_symbol_aliases[root_low]
                if (not target_stems or stem in target_stems) and (
                    not target_symbol_tails or sym in target_symbol_tails
                ):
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
        for arg in fnode.args.args:
            fixture = fixtures.get(arg.arg)
            if fixture is not None:
                local_mocks.extend(_extract_patched_targets(fixture, fixture.decorator_list))
        for sub in ast.walk(fnode):
            if isinstance(sub, ast.Assign):
                for target in sub.targets:
                    if (
                        isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id.lower() in imported_module_aliases
                        and imported_module_aliases[target.value.id.lower()] in target_stems
                    ):
                        local_mocks.append(f"{target.value.id}.{target.attr}")
                    elif isinstance(target, ast.Name) and target.id.lower() in imported_symbol_aliases:
                        stem, symbol = imported_symbol_aliases[target.id.lower()]
                        local_mocks.append(f"{stem}.{symbol}")
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute):
                if sub.func.attr == "setattr" and len(sub.args) >= 3:
                    obj, attr = sub.args[0], sub.args[1]
                    if (
                        isinstance(obj, ast.Name)
                        and isinstance(attr, ast.Constant)
                        and isinstance(attr.value, str)
                        and imported_module_aliases.get(obj.id.lower()) in target_stems
                    ):
                        local_mocks.append(f"{obj.id}.{attr.value}")
        local_mocks = sorted(set(local_mocks))
        bypasses = any(mt.split(".", 1)[0].lower() in target_stems for mt in local_mocks) if target_stems else False

        target_tainted: set[str] = set()
        return_value_origins: dict[str, frozenset[int]] = {}
        target_invocation_lines: dict[int, int] = {}
        target_invocation_nodes: dict[int, ast.Call] = {}
        expected_behavior_target_call_lines: dict[int, set[int]] = {}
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
        behavior_linked = False
        expected_behavior_assertion = False
        assertion_present = False
        ambiguous_indirect = False
        ambiguous_requires_review = False
        non_trivial_assertions = 0
        checked_exprs: list[str] = []
        assertion_lines: set[int] = set()
        behavior_linked_assertion_lines: set[int] = set()
        expected_behavior_assertion_lines: set[int] = set()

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

        def _comparison_parts(expr: ast.AST) -> tuple[ast.AST, ast.cmpop, ast.AST] | None:
            if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
                return expr.left, expr.ops[0], expr.comparators[0]
            return None

        def _is_literal(expr: ast.AST) -> bool:
            try:
                ast.literal_eval(expr)
                return True
            except (ValueError, TypeError):
                return False

        def _is_target_invocation(call: ast.Call) -> bool:
            if not _is_target_symbol_ref(call.func, target_symbol_instances):
                return False
            callee_tail = _call_target_name(call).lower()
            return not any(callee_tail == mt.split(".")[-1].lower() for mt in local_mocks)

        def _is_oracle_target_invocation(call: ast.Call, oracle: dict[str, Any]) -> bool:
            if not _is_target_invocation(call):
                return False
            symbol_parts = str(oracle.get("symbol") or "").strip().lower().split(".")
            symbol_tail = symbol_parts[-1] if symbol_parts else ""
            if not symbol_tail:
                return False
            expected_module = symbol_parts[-2] if len(symbol_parts) > 1 else ""
            if isinstance(call.func, ast.Name):
                imported = imported_symbol_aliases.get(call.func.id.lower())
                if imported is not None:
                    return imported[1] == symbol_tail and (
                        not expected_module or imported[0] == expected_module
                    )
                return not expected_module and call.func.id.lower() == symbol_tail
            if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
                module = imported_module_aliases.get(call.func.value.id.lower())
                return (
                    call.func.attr.lower() == symbol_tail
                    and module is not None
                    and (not expected_module or module == expected_module)
                )
            return False

        def _return_value_origin(expr: ast.AST) -> frozenset[int]:
            if isinstance(expr, ast.Call) and _is_target_invocation(expr):
                target_invocation_lines[id(expr)] = int(expr.lineno)
                target_invocation_nodes[id(expr)] = expr
                return frozenset({id(expr)})
            if isinstance(expr, ast.Name):
                return return_value_origins.get(expr.id, frozenset())
            return frozenset()

        def _oracle_matches_target(oracle: dict[str, Any]) -> bool:
            oracle_symbol = str(oracle.get("symbol") or "").strip().lower()
            if not oracle_symbol:
                return False
            symbol_parts = oracle_symbol.split(".")
            symbol_tail = symbol_parts[-1]
            if symbol_tail not in target_symbol_tails:
                return False
            if len(symbol_parts) > 1 and target_stems and symbol_parts[-2] not in target_stems:
                return False
            explicit = {str(symbol).strip().lower() for symbol in (target_symbols or []) if str(symbol).strip()}
            return not explicit or oracle_symbol in explicit or (
                len(explicit) == 1 and next(iter(explicit)).split(".")[-1] == symbol_tail
            )

        def _matches_expected_behavior(expr: ast.AST) -> bool:
            oracle = expected_behavior_spec or {}
            if (
                oracle.get("provenance") not in {"USER_EXPLICIT", "PROJECT_SPEC", "USER_APPROVED"}
                or oracle.get("approval_status") != "APPROVED"
                or not oracle.get("oracle_id")
                or not oracle.get("source_ref")
                or "value" not in oracle
                or not _oracle_matches_target(oracle)
            ):
                return False
            if str(oracle.get("kind") or "") not in {"return_value", "comparison"}:
                return False
            parts = _comparison_parts(expr)
            if parts is None:
                return False
            left, op, right = parts
            left_origin = _return_value_origin(left)
            right_origin = _return_value_origin(right)
            if bool(left_origin) == bool(right_origin):
                return False
            target_operand, literal_operand = (
                (left, right) if left_origin else (right, left)
            )
            origins = left_origin or right_origin
            if len(origins) != 1 or _return_value_origin(target_operand) != origins:
                return False
            if not all(
                origin in target_invocation_nodes
                and _is_oracle_target_invocation(target_invocation_nodes[origin], oracle)
                for origin in origins
            ):
                return False
            if not _is_literal(literal_operand):
                return False
            operator_names: dict[type[ast.cmpop], str] = {
                ast.Eq: "eq", ast.NotEq: "ne", ast.Lt: "lt", ast.LtE: "le",
                ast.Gt: "gt", ast.GtE: "ge", ast.Is: "is", ast.IsNot: "is_not",
            }
            operator = operator_names.get(type(op))
            if target_operand is right:
                operator = {
                    "lt": "gt", "le": "ge", "gt": "lt", "ge": "le",
                }.get(operator or "", operator)
            if operator != str(oracle.get("operator") or "eq"):
                return False
            try:
                matched = ast.literal_eval(literal_operand) == oracle.get("value")
            except (ValueError, TypeError):
                return False
            if matched:
                expected_behavior_target_call_lines.setdefault(int(expr.lineno), set()).update(
                    target_invocation_lines[origin]
                    for origin in origins
                    if origin in target_invocation_lines
                )
            return matched

        def _assertion_links_behavior(expr: ast.AST) -> bool:
            if _expr_contains_target_call(expr):
                return True
            if _extract_names_and_roots(expr) & target_tainted:
                return True
            return False

        def _simple_attribute_assignment(stmt: ast.stmt) -> tuple[str, str, str] | None:
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Attribute)
                and isinstance(stmt.value.value, ast.Name)
            ):
                return stmt.targets[0].id, stmt.value.value.id, stmt.value.attr
            return None

        def _side_effect_proofs(body: list[ast.stmt]) -> list[dict[str, Any]]:
            oracle = expected_behavior_spec or {}
            if (
                oracle.get("kind") != "side_effect"
                or oracle.get("provenance") not in {"USER_EXPLICIT", "PROJECT_SPEC", "USER_APPROVED"}
                or oracle.get("approval_status") != "APPROVED"
                or not oracle.get("oracle_id")
                or not oracle.get("source_ref")
                or not _oracle_matches_target(oracle)
                or not isinstance(oracle.get("attribute"), str)
                or not oracle.get("attribute")
                or oracle.get("operator", "eq") != "eq"
            ):
                return []

            proofs: list[dict[str, Any]] = []
            for index in range(1, len(body) - 3):
                call_stmt = body[index]
                if not (
                    isinstance(call_stmt, ast.Expr)
                    and isinstance(call_stmt.value, ast.Call)
                    and _is_oracle_target_invocation(call_stmt.value, oracle)
                ):
                    continue
                before = _simple_attribute_assignment(body[index - 1])
                after = _simple_attribute_assignment(body[index + 1])
                if before is None or after is None:
                    continue
                before_name, object_name, attribute = before
                after_name, after_object, after_attribute = after
                if (
                    before_name == after_name
                    or object_name != after_object
                    or attribute != after_attribute
                    or attribute != oracle["attribute"]
                ):
                    continue
                call = call_stmt.value
                object_args = [
                    arg for arg in call.args if isinstance(arg, ast.Name) and arg.id == object_name
                ] + [
                    kw.value for kw in call.keywords
                    if isinstance(kw.value, ast.Name) and kw.value.id == object_name
                ]
                if len(object_args) != 1:
                    continue

                transition_stmt = body[index + 2]
                expected_stmt = body[index + 3]
                transition = (
                    transition_stmt.test
                    if isinstance(transition_stmt, ast.Assert)
                    else None
                )
                expected_expr = (
                    expected_stmt.test
                    if isinstance(expected_stmt, ast.Assert)
                    else None
                )
                transition_parts = _comparison_parts(transition) if transition is not None else None
                expected_parts = _comparison_parts(expected_expr) if expected_expr is not None else None
                if transition_parts is None or expected_parts is None:
                    continue
                before_expr, transition_op, after_expr = transition_parts
                if not (
                    isinstance(before_expr, ast.Name)
                    and before_expr.id == before_name
                    and isinstance(after_expr, ast.Name)
                    and after_expr.id == after_name
                    and isinstance(transition_op, ast.NotEq)
                ):
                    continue
                expected_left, expected_op, expected_right = expected_parts
                expected_value_matches = False
                if (
                    isinstance(expected_left, ast.Name)
                    and expected_left.id == after_name
                    and _is_literal(expected_right)
                    and isinstance(expected_op, ast.Eq)
                ):
                    try:
                        expected_value_matches = ast.literal_eval(expected_right) == oracle.get("value")
                    except (ValueError, TypeError):
                        expected_value_matches = False
                if not expected_value_matches:
                    continue
                proofs.append({
                    "target_call_line": int(call.lineno),
                    "object_name": object_name,
                    "attribute": attribute,
                    "before_name": before_name,
                    "before_line": int(body[index - 1].lineno),
                    "after_name": after_name,
                    "after_line": int(body[index + 1].lineno),
                    "transition_assertion_line": int(transition_stmt.lineno),
                    "expected_assertion_line": int(expected_stmt.lineno),
                })
            return proofs

        def _walk_stmts(stmts: list[ast.stmt]) -> None:
            nonlocal target_called, behavior_linked, expected_behavior_assertion
            nonlocal ambiguous_indirect, ambiguous_requires_review, assertion_present, non_trivial_assertions
            for stmt in stmts:
                if isinstance(stmt, ast.Assign):
                    val_calls_target = _expr_contains_target_call(stmt.value)
                    val_refs_tainted = bool(_extract_names_and_roots(stmt.value) & target_tainted)
                    assigned_names = {
                        name
                        for target in stmt.targets
                        for name in _collect_target_assigned_names(target)
                    }
                    for name in assigned_names:
                        return_value_origins.pop(name, None)
                        target_tainted.discard(name)
                    if val_calls_target:
                        target_called = True
                        for sub in ast.walk(stmt.value):
                            if isinstance(sub, ast.Call) and _is_target_symbol_ref(sub.func):
                                # Constructing a target class taints the instance
                                if isinstance(sub.func, ast.Name):
                                    sym_name = sub.func.id
                                    if sym_name and sym_name[0].isupper():
                                        target_symbol_instances.update(
                                            n.lower() for n in _collect_target_assigned_names(stmt.targets[0])
                                        )
                        for tgt in stmt.targets:
                            target_tainted.update(_collect_target_assigned_names(tgt))
                        if (
                            isinstance(stmt.value, ast.Call)
                            and _is_target_invocation(stmt.value)
                            and len(stmt.targets) == 1
                            and isinstance(stmt.targets[0], ast.Name)
                        ):
                            target_invocation_nodes[id(stmt.value)] = stmt.value
                            target_invocation_lines[id(stmt.value)] = int(stmt.value.lineno)
                            origin = frozenset({id(stmt.value)})
                            return_value_origins[stmt.targets[0].id] = origin
                    elif val_refs_tainted:
                        for tgt in stmt.targets:
                            names = _collect_target_assigned_names(tgt)
                            target_tainted.update(names)
                            if (
                                isinstance(tgt, ast.Name)
                                and isinstance(stmt.value, ast.Name)
                            ):
                                origin = return_value_origins.get(stmt.value.id)
                                if origin:
                                    return_value_origins[tgt.id] = origin
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    assigned_names = _collect_target_assigned_names(stmt.target)
                    for name in assigned_names:
                        return_value_origins.pop(name, None)
                        target_tainted.discard(name)
                    if _expr_contains_target_call(stmt.value) or bool(_extract_names_and_roots(stmt.value) & target_tainted):
                        if _expr_contains_target_call(stmt.value):
                            target_called = True
                        target_tainted.update(_collect_target_assigned_names(stmt.target))
                        if (
                            isinstance(stmt.target, ast.Name)
                            and isinstance(stmt.value, ast.Call)
                            and _is_target_invocation(stmt.value)
                        ):
                            target_invocation_nodes[id(stmt.value)] = stmt.value
                            target_invocation_lines[id(stmt.value)] = int(stmt.value.lineno)
                            origin = frozenset({id(stmt.value)})
                            return_value_origins[stmt.target.id] = origin
                        elif isinstance(stmt.target, ast.Name) and isinstance(stmt.value, ast.Name):
                            origin = return_value_origins.get(stmt.value.id)
                            if origin:
                                return_value_origins[stmt.target.id] = origin
                elif isinstance(stmt, ast.Assert):
                    if not _is_constant_expr(stmt.test):
                        assertion_present = True
                        non_trivial_assertions += 1
                        assertion_lines.add(int(stmt.lineno))
                        if _expr_contains_target_call(stmt.test):
                            target_called = True
                        linked = _assertion_links_behavior(stmt.test)
                        behavior_linked = behavior_linked or linked
                        if linked:
                            behavior_linked_assertion_lines.add(int(stmt.lineno))
                        expected = _matches_expected_behavior(stmt.test)
                        expected_behavior_assertion = expected_behavior_assertion or expected
                        if expected:
                            expected_behavior_assertion_lines.add(int(stmt.lineno))
                        if linked:
                            checked_exprs.append(f"assert {ast.unparse(stmt.test)[:120]}")
                elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                    call = stmt.value
                    if _is_assertion_call(call):
                        if not _is_constant_expr(call):
                            assertion_present = True
                            non_trivial_assertions += 1
                            assertion_lines.add(int(call.lineno))
                            if _expr_contains_target_call(call):
                                target_called = True
                            linked = _assertion_links_behavior(call)
                            behavior_linked = behavior_linked or linked
                            if linked:
                                behavior_linked_assertion_lines.add(int(call.lineno))
                            expected = _matches_expected_behavior(call)
                            expected_behavior_assertion = expected_behavior_assertion or expected
                            if expected:
                                expected_behavior_assertion_lines.add(int(call.lineno))
                            if linked:
                                checked_exprs.append(ast.unparse(call)[:120])
                    elif isinstance(call.func, ast.Name) and call.func.id in local_funcs:
                        hs = _summarize_helper(call.func.id)
                        passed_target_fn = any(_is_target_symbol_ref(a) for a in call.args)
                        if hs["calls_target"] or passed_target_fn:
                            target_called = True
                            if hs["asserts_target"]:
                                behavior_linked = True
                                assertion_lines.add(int(stmt.lineno))
                                behavior_linked_assertion_lines.add(int(stmt.lineno))
                                ambiguous_requires_review = True
                    elif _is_target_symbol_ref(call.func, target_symbol_instances):
                        callee_tail = _call_target_name(call).lower()
                        if not any(callee_tail == mt.split(".")[-1].lower() for mt in local_mocks):
                            target_called = True
                    elif any(_is_target_symbol_ref(a) for a in call.args) or any(
                        _is_target_symbol_ref(kw.value) for kw in call.keywords
                    ):
                        ambiguous_indirect = True
                        ambiguous_requires_review = True
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    raises_contexts = [
                        it.context_expr for it in stmt.items
                        if isinstance(it.context_expr, ast.Call)
                        and (
                            (isinstance(it.context_expr.func, ast.Attribute) and it.context_expr.func.attr == "raises")
                            or (isinstance(it.context_expr.func, ast.Name) and it.context_expr.func.id == "raises")
                        )
                    ]
                    if raises_contexts:
                        before = target_called
                        _walk_stmts(stmt.body)
                        body_has_target = any(_expr_contains_target_call(child) for child in stmt.body)
                        if body_has_target:
                            target_called = True
                            assertion_present = True
                            behavior_linked = True
                            assertion_lines.add(int(stmt.lineno))
                            behavior_linked_assertion_lines.add(int(stmt.lineno))
                            expected_name = ""
                            ctx = raises_contexts[0]
                            if ctx.args and isinstance(ctx.args[0], (ast.Name, ast.Attribute)):
                                expected_name = ast.unparse(ctx.args[0])
                            spec = expected_behavior_spec or {}
                            target_calls = [
                                node
                                for child in stmt.body
                                for node in ast.walk(child)
                                if isinstance(node, ast.Call)
                                and _is_oracle_target_invocation(node, spec)
                            ]
                            if _matches_raises_oracle(spec, expected_name) and len(target_calls) == 1:
                                expected_behavior_assertion = True
                                expected_behavior_assertion_lines.add(int(stmt.lineno))
                                expected_behavior_target_call_lines.setdefault(
                                    int(stmt.lineno), set()
                                ).add(int(target_calls[0].lineno))
                            elif len(target_calls) != 1:
                                ambiguous_requires_review = True
                            checked_exprs.append(f"with raises({expected_name or 'unknown'})")
                        elif not before:
                            ambiguous_requires_review = True
                    else:
                        if any(_expr_contains_target_call(child) for child in stmt.body):
                            ambiguous_requires_review = True
                        _walk_stmts(stmt.body)
                elif isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.Match)):
                    contains_target = any(_expr_contains_target_call(node) for node in ast.walk(stmt))
                    if contains_target:
                        ambiguous_requires_review = True
                    for field_name in ("body", "orelse", "finalbody"):
                        child_stmts = getattr(stmt, field_name, [])
                        if isinstance(child_stmts, list):
                            _walk_stmts(child_stmts)
                    for handler in getattr(stmt, "handlers", []):
                        _walk_stmts(handler.body)

        _walk_stmts(fnode.body)
        side_effect_proofs = _side_effect_proofs(fnode.body)
        if side_effect_proofs:
            behavior_linked = True
            expected_behavior_assertion = True
            for proof in side_effect_proofs:
                expected_behavior_target_call_lines.setdefault(
                    proof["expected_assertion_line"], set()
                ).add(proof["target_call_line"])
                behavior_linked_assertion_lines.add(proof["expected_assertion_line"])
                expected_behavior_assertion_lines.add(proof["expected_assertion_line"])
                assertion_lines.update((
                    proof["transition_assertion_line"],
                    proof["expected_assertion_line"],
                ))
                checked_exprs.append(
                    f"side effect {proof['object_name']}.{proof['attribute']} "
                    f"changed to expected value"
                )

        static_call_present = target_called
        if bypasses:
            target_called = False
            behavior_linked = False
            expected_behavior_assertion = False
            side_effect_proofs = []
        if skipped_static:
            target_called = False
            behavior_linked = False
            expected_behavior_assertion = False
            side_effect_proofs = []

        return {
            "node_id": f"{rel_path}::{qual}",
            "skipped_static": skipped_static,
            "assertions": non_trivial_assertions,
            "target_called_static": target_called,
            "static_call_present": static_call_present,
            "assertion_present": assertion_present,
            "assertion_lines": sorted(assertion_lines),
            "behavior_linked": behavior_linked,
            "behavior_linked_assertion_lines": sorted(behavior_linked_assertion_lines),
            "expected_behavior_assertion": expected_behavior_assertion,
            "expected_behavior_assertion_lines": sorted(expected_behavior_assertion_lines),
            "expected_behavior_target_call_lines": {
                line: sorted(call_lines)
                for line, call_lines in expected_behavior_target_call_lines.items()
            },
            "side_effect_proofs": side_effect_proofs,
            "ambiguous_indirect": ambiguous_indirect,
            "ambiguous_requires_review": ambiguous_requires_review or ambiguous_indirect,
            "target_call_unconditional": not ambiguous_requires_review,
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
    behavior_linked_static = any(t["behavior_linked"] for t in active_tests)
    expected_behavior_static = any(t["expected_behavior_assertion"] for t in active_tests)
    ambiguous_indirect = any(t["ambiguous_indirect"] for t in active_tests) and not behavior_linked_static
    ambiguous_requires_review = any(t["ambiguous_requires_review"] for t in active_tests)

    return {
        "manifest": manifest,
        "assertions": total_assertions,
        "imports": imports,
        "mock_targets": all_mocks,
        "bypasses_target": bypasses_target,
        "target_called_static": target_called_static,
        "static_call_present": any(t["static_call_present"] for t in active_tests),
        "assertion_present": any(t["assertion_present"] for t in active_tests),
        "behavior_linked_static": behavior_linked_static,
        "expected_behavior_static": expected_behavior_static,
        "behaviour_checked_static": behavior_linked_static,
        "ambiguous_indirect": ambiguous_indirect,
        "ambiguous_requires_review": ambiguous_requires_review,
        "all_skipped_static": all_skipped,
        "per_test": per_test,
        "checked_expressions": all_checked_exprs[:15],
    }


def _find_historical_defect_evidence(
    prior_verifications: list[dict[str, Any]],
    *,
    objective_id: str,
    criterion_id: str,
    criterion: dict[str, Any],
    test_manifest: list[str],
    current_impl_fp: str,
    current_test_fp: str,
    current_runtime_evidence: dict[str, Any] | None,
    file_analyses: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Find a provenance-bound failure for the same oracle and unchanged tests."""
    spec_fingerprint = criterion_identity_fingerprint(criterion)
    current_manifest = sorted(set(test_manifest))
    oracle = _authoritative_oracle(criterion)
    if not oracle or not isinstance(current_runtime_evidence, dict) or not file_analyses:
        return {
            "defect_discriminated": None,
            "baseline_failure_observed": False,
            "baseline_source": "none",
        }
    spec = criterion.get("spec") if isinstance(criterion.get("spec"), dict) else criterion
    relevant_impl_paths = {
        str(path).replace("\\", "/").lstrip("./")
        for path in list(spec.get("relevant_impl_paths") or []) + list(spec.get("watched_paths") or [])
        if isinstance(path, str) and path.strip() and not _is_test_path(path)
    }
    current_test_ids = sorted((current_runtime_evidence.get("test_results") or {}).keys())
    current_test_hashes = current_runtime_evidence.get("test_fingerprints")
    current_impl_hashes = current_runtime_evidence.get("implementation_fingerprints")
    if (
        not current_test_ids
        or current_test_ids != current_manifest
        or not isinstance(current_test_hashes, dict)
        or not isinstance(current_impl_hashes, dict)
    ):
        return {
            "defect_discriminated": None,
            "baseline_failure_observed": False,
            "baseline_source": "none",
        }
    current_expected_nodes = _verified_expected_assertion_nodes(
        oracle,
        current_runtime_evidence,
        file_analyses,
        set(current_impl_hashes),
    )
    if not current_expected_nodes:
        return {
            "defect_discriminated": None,
            "baseline_failure_observed": False,
            "baseline_source": "none",
        }
    for verification in reversed(prior_verifications):
        evidence = verification.get("behavioural_evidence")
        envelope = EvidenceEnvelope.from_mapping(verification.get("evidence_envelope"))
        if not isinstance(evidence, dict):
            continue
        outcome = evidence.get("original_run")
        if not isinstance(outcome, dict):
            continue
        if objective_id and verification.get("objective_id") != objective_id:
            continue
        if criterion_id and verification.get("criterion_id") != criterion_id:
            continue
        if verification.get("exit_status") in (None, 0) or int(verification.get("failed_count") or 0) <= 0:
            continue
        if (
            envelope is None
            or envelope.provenance != EvidenceProvenance.TEST_RUNNER_EVENT
            or envelope.source_type != EvidenceProvenance.TEST_RUNNER_EVENT.value
            or envelope.observation_completeness != "COMPLETE"
            or envelope.trust_boundary != "host_dispatched_post_tool_same_user_process"
            or not envelope.source_event_id
            or not envelope.invocation_id
            or envelope.session_id != str(verification.get("session_id") or "")
            or envelope.objective_id != objective_id
            or envelope.criterion_id != criterion_id
            or envelope.criterion_spec_fingerprint != spec_fingerprint
            or envelope.criterion_revision != oracle.get("criterion_revision")
            or envelope.oracle_id != oracle.get("oracle_id")
            or envelope.oracle_revision != oracle.get("criterion_revision")
            or envelope.test_identity != tuple(current_test_ids)
            or envelope.test_file_fingerprints != current_test_hashes
            or set(envelope.implementation_file_fingerprints) != set(current_impl_hashes)
            or envelope.test_fingerprint
            != stable_fingerprint(envelope.test_file_fingerprints)
            or envelope.implementation_fingerprint
            != stable_fingerprint(envelope.implementation_file_fingerprints)
            or envelope.derived_attributes.get("runtime_execution_observed") is not True
            or envelope.derived_attributes.get("assertion_observed") is not True
            or envelope.derived_attributes.get("behavior_linked") is not True
        ):
            continue
        if outcome.get("failure_kind") != "assertion_failure":
            continue
        if outcome.get("criterion_correlated") is not True:
            continue
        if not outcome.get("runtime_execution_observed"):
            continue
        if sorted(set(verification.get("test_manifest") or [])) != current_manifest:
            continue
        prior_impl_hashes = envelope.implementation_file_fingerprints
        relevant_paths = relevant_impl_paths or set(prior_impl_hashes) & set(current_impl_hashes)
        compared_paths = {
            path for path in relevant_paths
            if path in prior_impl_hashes and path in current_impl_hashes
        }
        if not compared_paths or not any(
            prior_impl_hashes[path] != current_impl_hashes[path] for path in compared_paths
        ):
            continue
        prior_events = envelope.observed_events
        expected_assertion_events = current_runtime_evidence.get("expected_assertion_events", set())
        prior_expected_assertion_events = {
            (node_id, line)
            for node_id, line in expected_assertion_events
            if any(
                event.get("kind") == "ASSERTION_EVENT"
                and event.get("node_id") == node_id
                and event.get("line") == line
                for event in prior_events
            )
        }
        prior_nodes = _verified_expected_assertion_nodes(
            oracle,
            {
                "expected_assertion_events": prior_expected_assertion_events,
                "target_events": [
                    event for event in prior_events
                    if event.get("kind") == "RUNTIME_TARGET_EVENT"
                ],
            },
            file_analyses,
            set(prior_impl_hashes),
        )
        failure_nodes = set(outcome.get("failure_node_ids") or [])
        if not (
            current_expected_nodes
            & prior_nodes
            & failure_nodes
        ):
            continue
        if not current_test_fp or str(verification.get("test_fingerprint") or "") != current_test_fp:
            continue
        if not current_impl_fp or not str(verification.get("impl_fingerprint") or ""):
            continue
        if (
            str(verification.get("test_fingerprint") or "") != envelope.test_fingerprint
            or str(verification.get("impl_fingerprint") or "")
            != envelope.implementation_fingerprint
        ):
            continue
        if str(verification.get("impl_fingerprint")) == current_impl_fp:
            continue
        if outcome.get("criterion_spec_fingerprint") != spec_fingerprint:
            continue
        if outcome.get("criterion_revision") != oracle.get("criterion_revision") or not outcome.get("failure_node_ids"):
            continue
        if not (set(outcome["failure_node_ids"]) & set(current_manifest)):
            continue
        return {
            "defect_discriminated": True,
            "baseline_failure_observed": True,
            "baseline_source": "prior_original_test_failure",
            "prior_verification_id": str(verification.get("verification_id") or ""),
            "prior_source_event_id": envelope.source_event_id,
        }
    return {
        "defect_discriminated": None,
        "baseline_failure_observed": False,
        "baseline_source": "none",
    }


def criterion_identity_fingerprint(criterion: dict[str, Any]) -> str:
    """Hash criterion meaning independently of its mutable lifecycle revision."""
    outer = {"criterion_id", "description", "criterion_type", "type", "provenance", "revision", "state"}
    raw_spec = criterion.get("spec") if isinstance(criterion.get("spec"), dict) else criterion
    spec = json.loads(json.dumps(
        {key: value for key, value in raw_spec.items() if key not in outer},
        sort_keys=True,
        default=str,
    ))
    oracle = spec.get("expected_behavior_spec")
    if isinstance(oracle, dict):
        for key in (
            "oracle_id",
            "provenance",
            "approval_status",
            "source_ref",
            "criterion_id",
            "criterion_revision",
            "criterion_spec_fingerprint",
        ):
            oracle.pop(key, None)
    identity = {
        "criterion_id": str(criterion.get("criterion_id") or ""),
        "description": str(criterion.get("description") or ""),
        "criterion_type": str(criterion.get("criterion_type") or spec.get("type") or ""),
        "provenance": str(criterion.get("provenance") or ""),
        "spec": spec,
    }
    return hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _authoritative_oracle(criterion: dict[str, Any] | None) -> dict[str, Any] | None:
    crit = criterion or {}
    spec = crit.get("spec") if isinstance(crit.get("spec"), dict) else crit
    oracle = spec.get("expected_behavior_spec")
    if not isinstance(oracle, dict):
        return None
    if oracle.get("provenance") not in {"USER_EXPLICIT", "PROJECT_SPEC", "USER_APPROVED"}:
        return None
    if oracle.get("approval_status") != "APPROVED":
        return None
    if not all(
        isinstance(oracle.get(field), str) and oracle[field].strip()
        for field in ("oracle_id", "source_ref", "criterion_id", "criterion_spec_fingerprint")
    ):
        return None
    if oracle["criterion_id"] != str(crit.get("criterion_id") or ""):
        return None
    if oracle["criterion_spec_fingerprint"] != criterion_identity_fingerprint(crit):
        return None
    criterion_revision = crit.get("revision")
    oracle_revision = oracle.get("criterion_revision")
    if criterion_revision is not None and oracle_revision != criterion_revision:
        return None
    return oracle


def _matches_raises_oracle(oracle: dict[str, Any], exception_name: str) -> bool:
    return bool(
        exception_name not in {"", "Exception", "BaseException"}
        and oracle.get("kind") == "raises"
        and oracle.get("provenance") in {"USER_EXPLICIT", "PROJECT_SPEC", "USER_APPROVED"}
        and oracle.get("approval_status") == "APPROVED"
        and oracle.get("oracle_id")
        and oracle.get("source_ref")
        and oracle.get("exception_type") == exception_name
    )


def _find_baseline_pytest_or_unittest_cmd(command: str, test_files: list[str], k_expr: str) -> list[str]:
    """Compatibility stub: no baseline test command is constructed."""
    return []


def trace_python_test_targets(
    workspace_dir: str,
    *,
    command: str,
    test_files: list[str],
    impl_paths: list[str],
    k_expr: str = "",
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Compatibility stub: AGY never replays workspace tests without a validated sandbox."""
    return {
        "trace_available": False,
        "reason": "runtime_replay_disabled_no_verified_isolation",
        "exercised_symbols": [],
        "rc": None,
    }


def _git_changed_against_ref(ws_real: str, rel_paths: list[str], ref: str = "HEAD") -> dict[str, bytes | None]:
    """Compatibility stub: historical Git snapshots are never executed as test baselines."""
    return {}


def _build_isolated_workspace_copy(
    ws_real: str,
    tmp_dir: str,
    overrides: dict[str, bytes | None],
) -> None:
    """Removed: a temporary copy is not an execution isolation boundary."""
    raise RuntimeError("Baseline replay is disabled; no verified isolation provider is configured")


def _is_meaningful_test_failure(proc: Any) -> bool:
    """Compatibility stub for the removed replay runner."""
    return False


def probe_defect_discrimination(
    workspace_dir: str,
    *,
    command: str,
    test_files: list[str],
    impl_paths: list[str],
    exercised_symbols: list[str] | None = None,
    prior_verifications: list[dict[str, Any]] | None = None,
    current_impl_fp: str = "",
    current_test_fp: str = "",
    objective_id: str = "",
    criterion: dict[str, Any] | None = None,
    k_expr: str = "",
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Assess historical original-run evidence only; never execute a test or mutate a workspace."""
    if not prior_verifications or not criterion:
        return {
            "defect_discriminated": None,
            "baseline_failure_observed": False,
            "baseline_source": "none",
            "reason": "No provenance-bound prior failure evidence is available",
        }
    result = _find_historical_defect_evidence(
        prior_verifications,
        objective_id=objective_id,
        criterion_id=str(criterion.get("criterion_id") or ""),
        criterion=criterion,
        test_manifest=test_files,
        current_impl_fp=current_impl_fp,
        current_test_fp=current_test_fp,
        current_runtime_evidence=None,
        file_analyses=None,
    )
    result.setdefault("reason", "No matching provenance-bound original test failure was found")
    return result


def _validate_original_runtime_evidence(
    runtime_evidence: dict[str, Any] | None,
    *,
    workspace_dir: str,
    session_id: str,
    source_event_id: str,
    exit_status: int | None,
    test_manifest: list[str],
    impl_paths: list[str],
    target_symbols: list[str],
    file_analyses: list[dict[str, Any]],
) -> dict[str, Any] | None:
    report = runtime_evidence
    if not isinstance(report, dict):
        return None
    if (
        report.get("schema_version") != 1
        or report.get("provenance") != "TEST_RUNNER_EVENT"
        or report.get("observation_completeness") != "COMPLETE"
        or not report.get("invocation_id")
        or not report.get("host_tool_call_id")
        or report.get("session_id") != session_id
        or report.get("source_event_id") != source_event_id
        or source_event_id != f"post_tool:{report.get('host_tool_call_id')}"
        or report.get("process_exit_status") != exit_status
    ):
        return None
    workspace_fingerprint = hashlib.sha256(
        os.path.realpath(workspace_dir).encode("utf-8")
    ).hexdigest()
    if report.get("workspace_fingerprint") != workspace_fingerprint:
        return None

    collected = report.get("collected_test_ids")
    results = report.get("test_results")
    events = report.get("events")
    targets = report.get("targets")
    if (
        not isinstance(collected, list)
        or sorted(set(collected)) != sorted(set(test_manifest))
        or len(collected) != len(set(collected))
        or not isinstance(results, dict)
        or set(results) != set(collected)
        or any(status not in {"PASSED", "FAILED", "SKIPPED"} for status in results.values())
        or not isinstance(events, list)
        or not isinstance(targets, list)
    ):
        return None

    def _current_hash(relative_path: str) -> str:
        candidate = os.path.realpath(os.path.join(workspace_dir, relative_path))
        root = os.path.realpath(workspace_dir)
        if not candidate.startswith(root + os.sep) or not os.path.isfile(candidate):
            return ""
        try:
            return hashlib.sha256(Path(candidate).read_bytes()).hexdigest()
        except OSError:
            return ""

    impl_fingerprints = report.get("implementation_fingerprints")
    test_fingerprints = report.get("test_fingerprints")
    if not isinstance(impl_fingerprints, dict) or not isinstance(test_fingerprints, dict):
        return None
    normalized_impl = {path.lstrip("./") for path in impl_paths}
    if not impl_fingerprints or not test_fingerprints:
        return None
    test_paths = {node.split("::", 1)[0].lstrip("./") for node in test_manifest}
    if set(impl_fingerprints) != normalized_impl or set(test_fingerprints) != test_paths:
        return None
    if any(
        path not in normalized_impl or value != _current_hash(path)
        for path, value in impl_fingerprints.items()
    ):
        return None
    if any(
        path not in test_paths or value != _current_hash(path)
        for path, value in test_fingerprints.items()
    ):
        return None

    allowed_symbols = {symbol.split(".")[-1].lower() for symbol in target_symbols}
    allowed_impl_paths = normalized_impl
    valid_targets: set[tuple[str, str]] = set()
    for target in targets:
        if not isinstance(target, dict):
            return None
        path, symbol = target.get("path"), target.get("symbol")
        if (
            not isinstance(path, str)
            or not isinstance(symbol, str)
            or path not in allowed_impl_paths
            or symbol.lower() not in allowed_symbols
        ):
            return None
        valid_targets.add((path, symbol))
    if not valid_targets:
        return None

    static_tests = {
        test["node_id"]: test
        for analysis in file_analyses
        for test in analysis.get("per_test", [])
    }
    target_nodes: set[str] = set()
    assertion_nodes: set[str] = set()
    expected_assertion_nodes: set[str] = set()
    expected_assertion_events: set[tuple[str, int]] = set()
    assertion_events: list[dict[str, Any]] = []
    target_events: list[dict[str, Any]] = []
    exception_events: list[dict[str, Any]] = []
    observation_events: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            return None
        node_id = event.get("node_id")
        if node_id not in results or node_id not in static_tests:
            return None
        sequence = event.get("sequence")
        if sequence is not None and (
            isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1
        ):
            return None
        if event.get("kind") in {"RUNTIME_TARGET_EVENT", "TARGET_EXCEPTION_EVENT"}:
            path, symbol = event.get("path"), event.get("symbol")
            if (path, symbol) not in valid_targets or not static_tests[node_id].get("static_call_present"):
                return None
            callsite_path = event.get("callsite_path")
            callsite_line = event.get("callsite_line")
            argument_identities = event.get("argument_identities")
            if (
                static_tests[node_id].get("expected_behavior_assertion")
                or callsite_path is not None
                or callsite_line is not None
                or argument_identities is not None
            ):
                if (
                    not isinstance(callsite_path, str)
                    or callsite_path != node_id.split("::", 1)[0].lstrip("./")
                    or isinstance(callsite_line, bool)
                    or not isinstance(callsite_line, int)
                    or callsite_line < 1
                    or event.get("kind") == "RUNTIME_TARGET_EVENT"
                    and not isinstance(argument_identities, dict)
                    or isinstance(argument_identities, dict)
                    and any(
                        not isinstance(name, str)
                        or not name
                        or isinstance(identity, bool)
                        or not isinstance(identity, int)
                        or identity < 1
                        for name, identity in argument_identities.items()
                    )
                ):
                    return None
            if event.get("kind") == "TARGET_EXCEPTION_EVENT":
                exception_type = event.get("exception_type")
                if (
                    not isinstance(exception_type, str)
                    or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", exception_type)
                    or not isinstance(callsite_path, str)
                    or isinstance(callsite_line, bool)
                    or not isinstance(callsite_line, int)
                    or callsite_path != node_id.split("::", 1)[0].lstrip("./")
                ):
                    return None
                exception_events.append(dict(event))
            else:
                target_nodes.add(node_id)
                target_events.append(dict(event))
        elif event.get("kind") == "ASSERTION_EVENT":
            path, line = event.get("path"), event.get("line")
            if isinstance(line, bool) or not isinstance(line, int):
                return None
            test_path = node_id.split("::", 1)[0].lstrip("./")
            if path != test_path or line not in static_tests[node_id].get("assertion_lines", []):
                return None
            assertion_nodes.add(node_id)
            assertion_events.append(dict(event))
            if line in static_tests[node_id].get("expected_behavior_assertion_lines", []):
                expected_assertion_nodes.add(node_id)
                expected_assertion_events.add((node_id, line))
        elif event.get("kind") == "OBSERVATION_EVENT":
            path, line = event.get("path"), event.get("line")
            test_path = node_id.split("::", 1)[0].lstrip("./")
            variable = event.get("variable")
            object_name = event.get("object_name")
            attribute = event.get("attribute")
            object_identity = event.get("object_identity")
            sequence = event.get("sequence")
            value_fingerprint = event.get("value_fingerprint")
            if (
                path != test_path
                or isinstance(line, bool)
                or not isinstance(line, int)
                or isinstance(object_identity, bool)
                or not isinstance(object_identity, int)
                or object_identity < 1
                or isinstance(sequence, bool)
                or not isinstance(sequence, int)
                or sequence < 1
                or not isinstance(event.get("observation_supported"), bool)
                or event.get("observation_supported") is True
                and not isinstance(value_fingerprint, str)
                or (
                    event.get("observation_supported") is True
                    and (
                        not isinstance(value_fingerprint, str)
                        or not re.fullmatch(r"[a-f0-9]{64}", value_fingerprint)
                    )
                )
            ):
                return None
            matching_proof = any(
                (
                    (
                        proof.get("before_name"),
                        proof.get("object_name"),
                        proof.get("attribute"),
                        proof.get("before_line"),
                    )
                    == (variable, object_name, attribute, line)
                    or (
                        proof.get("after_name"),
                        proof.get("object_name"),
                        proof.get("attribute"),
                        proof.get("after_line"),
                    )
                    == (variable, object_name, attribute, line)
                )
                for proof in static_tests[node_id].get("side_effect_proofs", [])
            )
            if not matching_proof:
                return None
            observation_events.append(dict(event))
        else:
            return None

    return {
        "test_results": dict(results),
        "target_nodes": target_nodes,
        "assertion_nodes": assertion_nodes,
        "expected_assertion_nodes": expected_assertion_nodes,
        "expected_assertion_events": expected_assertion_events,
        "target_events": target_events,
        "exception_events": exception_events,
        "assertion_events": assertion_events,
        "observation_events": observation_events,
        "invocation_id": str(report["invocation_id"]),
        "source_event_id": source_event_id,
        "implementation_fingerprints": dict(impl_fingerprints),
        "test_fingerprints": dict(test_fingerprints),
        "events": list(events),
    }


def _expected_oracle_impl_paths(oracle: dict[str, Any], impl_paths: set[str]) -> set[str]:
    symbol_parts = str(oracle.get("symbol") or "").strip().lower().split(".")
    if len(symbol_parts) < 2:
        return set()
    module = symbol_parts[-2]
    return {
        path
        for path in impl_paths
        if Path(path).stem.lower() == module
    }


def _verified_expected_assertion_nodes(
    oracle: dict[str, Any],
    runtime_trace: dict[str, Any],
    file_analyses: list[dict[str, Any]],
    impl_paths: set[str],
) -> set[str]:
    expected_impl_paths = _expected_oracle_impl_paths(oracle, impl_paths)
    if not expected_impl_paths:
        return set()
    static_tests = {
        test["node_id"]: test
        for analysis in file_analyses
        for test in analysis.get("per_test", [])
    }
    observed_calls = {
        (event.get("node_id"), event.get("callsite_path"), event.get("callsite_line"))
        for event in runtime_trace.get("target_events", [])
        if isinstance(event, dict)
    }
    verified_nodes: set[str] = set()
    for node_id, line in runtime_trace.get("expected_assertion_events", set()):
        test = static_tests.get(node_id, {})
        expected_calls = test.get("expected_behavior_target_call_lines", {})
        call_lines = expected_calls.get(line, expected_calls.get(str(line), []))
        test_path = node_id.split("::", 1)[0].lstrip("./")
        if any(
            (node_id, test_path, call_line) in observed_calls
            and any(
                event.get("node_id") == node_id
                and event.get("callsite_path") == test_path
                and event.get("callsite_line") == call_line
                and event.get("path") in expected_impl_paths
                for event in runtime_trace.get("target_events", [])
                if isinstance(event, dict)
            )
            for call_line in call_lines
        ):
            verified_nodes.add(node_id)
    return verified_nodes


def _verified_expected_exception_nodes(
    oracle: dict[str, Any],
    runtime_trace: dict[str, Any],
    file_analyses: list[dict[str, Any]],
    impl_paths: set[str],
) -> set[str]:
    if oracle.get("kind") != "raises":
        return set()
    expected_impl_paths = _expected_oracle_impl_paths(oracle, impl_paths)
    if not expected_impl_paths:
        return set()
    static_tests = {
        test["node_id"]: test
        for analysis in file_analyses
        for test in analysis.get("per_test", [])
    }
    expected_assertions = runtime_trace.get("expected_assertion_events", set())
    assertion_sequences: dict[tuple[Any, Any], int] = {}
    for event in runtime_trace.get("assertion_events", []):
        if not isinstance(event, dict):
            continue
        key = (event.get("node_id"), event.get("line"))
        sequence = event.get("sequence")
        if isinstance(sequence, int) and not isinstance(sequence, bool):
            assertion_sequences[key] = min(assertion_sequences.get(key, sequence), sequence)
    verified_nodes: set[str] = set()
    for event in runtime_trace.get("exception_events", []):
        if not isinstance(event, dict) or event.get("exception_type") != oracle.get("exception_type"):
            continue
        node_id = event.get("node_id")
        test = static_tests.get(node_id, {})
        expected_calls = test.get("expected_behavior_target_call_lines", {})
        for node, assertion_line in expected_assertions:
            if node != node_id:
                continue
            call_lines = expected_calls.get(
                assertion_line, expected_calls.get(str(assertion_line), [])
            )
            test_path = node_id.split("::", 1)[0].lstrip("./")
            assertion_sequence = assertion_sequences.get((node_id, assertion_line))
            exception_sequence = event.get("sequence")
            if (
                event.get("callsite_path") == test_path
                and event.get("callsite_line") in call_lines
                and event.get("path") in expected_impl_paths
                and str(event.get("symbol") or "").lower()
                == str(oracle.get("symbol") or "").split(".")[-1].lower()
                and isinstance(assertion_sequence, int)
                and not isinstance(assertion_sequence, bool)
                and isinstance(exception_sequence, int)
                and not isinstance(exception_sequence, bool)
                and exception_sequence > assertion_sequence
            ):
                verified_nodes.add(node_id)
                break
    return verified_nodes


def _side_effect_runtime_verified(
    oracle: dict[str, Any],
    runtime_trace: dict[str, Any],
    file_analyses: list[dict[str, Any]],
    impl_paths: set[str],
) -> bool:
    expected_fingerprint = _scalar_fingerprint(oracle.get("value"))
    if not expected_fingerprint:
        return False
    test_results = runtime_trace.get("test_results")
    events = runtime_trace.get("events")
    if not isinstance(test_results, dict) or not isinstance(events, list):
        return False
    expected_impl_paths = _expected_oracle_impl_paths(oracle, impl_paths)
    if not expected_impl_paths:
        return False
    static_tests = {
        test["node_id"]: test
        for analysis in file_analyses
        for test in analysis.get("per_test", [])
    }
    for node_id, test in static_tests.items():
        if test_results.get(node_id) != "PASSED":
            continue
        test_path = node_id.split("::", 1)[0].lstrip("./")
        for proof in test.get("side_effect_proofs", []):
            targets = [
                event for event in events
                if isinstance(event, dict)
                and event.get("kind") == "RUNTIME_TARGET_EVENT"
                and event.get("node_id") == node_id
                and event.get("path") in expected_impl_paths
                and event.get("callsite_path") == test_path
                and event.get("callsite_line") == proof.get("target_call_line")
            ]
            before_events = [
                event for event in events
                if isinstance(event, dict)
                and event.get("kind") == "OBSERVATION_EVENT"
                and event.get("node_id") == node_id
                and event.get("line") == proof.get("before_line")
                and event.get("variable") == proof.get("before_name")
                and event.get("object_name") == proof.get("object_name")
                and event.get("attribute") == proof.get("attribute")
                and event.get("observation_supported") is True
            ]
            after_events = [
                event for event in events
                if isinstance(event, dict)
                and event.get("kind") == "OBSERVATION_EVENT"
                and event.get("node_id") == node_id
                and event.get("line") == proof.get("after_line")
                and event.get("variable") == proof.get("after_name")
                and event.get("object_name") == proof.get("object_name")
                and event.get("attribute") == proof.get("attribute")
                and event.get("observation_supported") is True
            ]
            assertion_sequences = {
                int(event["line"]): int(event["sequence"])
                for event in events
                if isinstance(event, dict)
                and event.get("kind") == "ASSERTION_EVENT"
                and event.get("node_id") == node_id
                and isinstance(event.get("line"), int)
                and not isinstance(event.get("line"), bool)
                and isinstance(event.get("sequence"), int)
                and not isinstance(event.get("sequence"), bool)
            }
            if (
                proof.get("transition_assertion_line") not in assertion_sequences
                or proof.get("expected_assertion_line") not in assertion_sequences
            ):
                continue
            for target in targets:
                argument_ids = target.get("argument_identities")
                if not isinstance(argument_ids, dict):
                    continue
                for before in before_events:
                    for after in after_events:
                        identity = before.get("object_identity")
                        if (
                            not isinstance(identity, int)
                            or identity != after.get("object_identity")
                            or argument_ids.get(proof.get("object_name")) != identity
                            or before.get("value_fingerprint") == after.get("value_fingerprint")
                            or after.get("value_fingerprint") != expected_fingerprint
                        ):
                            continue
                        sequence_before = before.get("sequence")
                        sequence_target = target.get("sequence")
                        sequence_after = after.get("sequence")
                        if not all(
                            isinstance(value, int)
                            for value in (sequence_before, sequence_target, sequence_after)
                        ):
                            continue
                        if not sequence_before < sequence_target < sequence_after:
                            continue
                        if not (
                            sequence_after < assertion_sequences[proof["transition_assertion_line"]]
                            < assertion_sequences[proof["expected_assertion_line"]]
                        ):
                            continue
                        return True
    return False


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
    current_test_fp: str = "",
    objective_id: str = "",
    k_expr: str = "",
    observed_tests_executed: int = 0,
    observed_passed_count: int = 0,
    observed_failed_count: int = 0,
    observed_skipped_count: int = 0,
    run_runtime_probes: bool = False,
    runtime_evidence: dict[str, Any] | None = None,
    runtime_session_id: str = "",
    runtime_source_event_id: str = "",
) -> dict[str, Any]:
    """Combine static analysis only with validated events from the original instrumented invocation."""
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
    root = os.path.realpath(workspace_dir)
    normalized_impl_paths: set[str] = set()
    for path in impl_paths:
        candidate = os.path.realpath(path if os.path.isabs(path) else os.path.join(root, path))
        if candidate.startswith(root + os.sep):
            normalized_impl_paths.add(os.path.relpath(candidate, root).replace(os.sep, "/"))
    expected_symbol = str(spec.get("expected_behavior_spec", {}).get("symbol") or "") if isinstance(
        spec.get("expected_behavior_spec"), dict
    ) else ""
    explicit_symbols = spec.get("target_symbols") or crit.get("target_symbols") or []
    target_symbol_ambiguous = bool(
        len({symbol.split(".")[-1].lower() for symbol in target_symbols}) > 1
        and not expected_symbol
        and not explicit_symbols
    )
    active_tests = [
        test
        for analysis in file_analyses
        for test in analysis.get("per_test", [])
        if not test.get("skipped_static")
    ]
    target_tests = [test for test in active_tests if test.get("static_call_present")]
    static_call_present = bool(target_tests)
    assertion_present = any(test.get("assertion_present") for test in active_tests)
    behavior_linked = any(test.get("behavior_linked") for test in target_tests)
    expected_assertion = any(test.get("expected_behavior_assertion") for test in target_tests)
    ambiguous = target_symbol_ambiguous or any(test.get("ambiguous_requires_review") for test in active_tests)
    oracle = _authoritative_oracle(crit)
    runtime_trace = _validate_original_runtime_evidence(
        runtime_evidence,
        workspace_dir=workspace_dir,
        session_id=runtime_session_id,
        source_event_id=runtime_source_event_id,
        exit_status=exit_status,
        test_manifest=test_manifest,
        impl_paths=sorted(normalized_impl_paths),
        target_symbols=target_symbols,
        file_analyses=file_analyses,
    )
    runtime_events = runtime_trace or {}
    target_nodes = set(runtime_events.get("target_nodes") or [])
    assertion_nodes = set(runtime_events.get("assertion_nodes") or [])
    verified_expected_assertion_nodes = (
        _verified_expected_assertion_nodes(
            oracle, runtime_events, file_analyses, normalized_impl_paths
        )
        if runtime_trace is not None
        else set()
    )
    verified_expected_exception_nodes = (
        _verified_expected_exception_nodes(
            oracle, runtime_events, file_analyses, normalized_impl_paths
        )
        if oracle is not None and runtime_trace is not None
        else set()
    )
    runtime_execution_observed = bool(target_nodes) and not bypasses_target
    assertion_observed = bool(assertion_nodes)
    test_executed = runtime_trace is not None
    successful_run_observed = bool(
        test_executed
        and any(status == "PASSED" for status in runtime_events.get("test_results", {}).values())
    )
    if oracle is not None and oracle.get("kind") == "side_effect":
        expected_behavior_verified = bool(
            runtime_trace is not None
            and runtime_execution_observed
            and behavior_linked
            and _side_effect_runtime_verified(
                oracle, runtime_events, file_analyses, normalized_impl_paths
            )
        )
    elif oracle is not None and oracle.get("kind") == "raises":
        expected_behavior_verified = bool(
            runtime_trace is not None
            and (target_nodes & verified_expected_exception_nodes)
            and any(
                runtime_events.get("test_results", {}).get(node_id) == "PASSED"
                for node_id in target_nodes & verified_expected_exception_nodes
            )
            and behavior_linked
        )
    else:
        expected_behavior_verified = bool(
            oracle is not None
            and runtime_trace is not None
            and runtime_execution_observed
            and (target_nodes & verified_expected_assertion_nodes)
            and any(
                runtime_events.get("test_results", {}).get(node_id) == "PASSED"
                for node_id in target_nodes & verified_expected_assertion_nodes
            )
            and behavior_linked
        )

    if ambiguous:
        behavior_linked = False
        expected_behavior_verified = False

    defect_discriminated = None
    baseline_failed = False
    baseline_source = "none"
    if require_discrimination and expected_behavior_verified and prior_verifications:
        historical = _find_historical_defect_evidence(
            prior_verifications,
            objective_id=objective_id or str((criterion or {}).get("objective_id") or ""),
            criterion_id=str((criterion or {}).get("criterion_id") or ""),
            criterion=criterion or {},
            test_manifest=test_manifest,
            current_impl_fp=current_impl_fp,
            current_test_fp=current_test_fp,
            current_runtime_evidence=runtime_events,
            file_analyses=file_analyses,
        )
        defect_discriminated = historical.get("defect_discriminated")
        baseline_failed = bool(historical.get("baseline_failure_observed"))
        baseline_source = str(historical.get("baseline_source") or "none")

    states: list[str] = []
    if static_call_present:
        states.append("STATIC_CALL_PRESENT")
    if runtime_trace is not None:
        states.extend(("ORIGINAL_TEST_RUN_REPORTED", "TEST_IDENTITY_CONFIRMED"))
        states.append("TEST_EXECUTED")
    if runtime_execution_observed:
        states.append("RUNTIME_EXECUTION_OBSERVED")
    if assertion_present:
        states.append("ASSERTION_STATICALLY_IDENTIFIED")
    if assertion_observed:
        states.append("ASSERTION_OBSERVED")
    if behavior_linked:
        states.append("BEHAVIOR_LINKED")
    if expected_behavior_verified:
        states.extend(("ORACLE_VERIFIED_RESULT", "EXPECTED_BEHAVIOR_VERIFIED"))
    elif oracle is None:
        states.append("ORACLE_MISSING")
    if ambiguous:
        states.append("AMBIGUOUS_REQUIRES_REVIEW")
    if not runtime_execution_observed or not expected_behavior_verified or (
        require_discrimination and defect_discriminated is not True
    ):
        states.append("INCOMPLETE")

    if ambiguous:
        analysis_status = "AMBIGUOUS_REQUIRES_REVIEW"
    elif runtime_evidence is None:
        analysis_status = "RUNTIME_EVIDENCE_UNAVAILABLE"
    elif runtime_trace is None:
        analysis_status = "RUNTIME_EVIDENCE_INCOMPLETE"
    elif oracle is None:
        analysis_status = "ORACLE_MISSING"
    elif bypasses_target or not runtime_execution_observed:
        analysis_status = "INADEQUATE"
    elif not expected_behavior_verified:
        analysis_status = "INADEQUATE"
    elif require_discrimination and defect_discriminated is not True:
        analysis_status = "INCOMPLETE"
    else:
        analysis_status = "VERIFIED"

    return {
        "test_identified": bool(test_manifest),
        "test_executed": test_executed,
        "test_identity_confirmed": runtime_trace is not None,
        "static_call_present": static_call_present,
        "runtime_execution_observed": runtime_execution_observed,
        "assertion_observed": assertion_observed,
        "behavior_linked": behavior_linked,
        "expected_behavior_verified": expected_behavior_verified,
        "target_exercised": runtime_execution_observed,
        "behaviour_checked": expected_behavior_verified,
        "defect_discriminated": defect_discriminated,
        "require_defect_discrimination": require_discrimination,
        "target_symbols": target_symbols,
        "target_symbol_ambiguous": target_symbol_ambiguous,
        "expected_behavior_oracle_id": str(oracle.get("oracle_id") or "") if oracle else "",
        "evidence_provenance": "TEST_RUNNER_EVENT" if runtime_trace else "STATIC_ANALYSIS",
        "runtime_evidence_status": "COMPLETE" if runtime_trace else (
            "UNAVAILABLE" if runtime_evidence is None else "INCOMPLETE"
        ),
        "exercised_symbols": sorted({
            f"{event['path']}::{event['symbol']}"
            for event in runtime_events.get("events", [])
            if event.get("kind") == "RUNTIME_TARGET_EVENT"
        }),
        "test_counts": {
            "executed": observed_tests_executed,
            "passed": observed_passed_count,
            "failed": observed_failed_count,
            "skipped": observed_skipped_count,
        },
        "checked_expressions": [
            expression
            for analysis in file_analyses
            for expression in analysis.get("checked_expressions", [])
        ][:15],
        "baseline_failure_observed": baseline_failed,
        "corrected_pass_observed": bool(successful_run_observed and expected_behavior_verified),
        "baseline_source": baseline_source,
        "proof_method": "original_instrumented_pytest_invocation" if runtime_trace else "static_inspection_only",
        "analysis_status": analysis_status,
        "ambiguous_indirect": ambiguous,
        "ambiguous_requires_review": ambiguous,
        "evidence_states": states,
        "notes": (
            ["Runtime evidence is unavailable; aggregate counts and static source do not prove execution."]
            if runtime_evidence is None
            else (
                ["Original invocation runtime evidence is incomplete or does not match the current workspace."]
                if runtime_trace is None
                else (["No authoritative criterion-bound expected-behavior oracle is available."] if oracle is None else [])
            )
        ),
    }
