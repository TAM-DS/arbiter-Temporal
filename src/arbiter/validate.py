"""Check local model output before it goes back to the host agent.

Validation is static. Arbiter never executes model output: code is parsed, not run.
A failed check sends the subtask back to the host instead of returning bad work.

Checks, by kind:
  * code kinds: the output must parse as Python.
  * unit_tests: must define test functions, and must not redefine the code under test
    (a test of a pasted copy never exercises the real code).
  * docstring, comments, type_hints, format: the change must preserve behavior. The
    output's syntax tree, with docstrings and annotations removed, must equal the
    input's. Adding a docstring passes; dropping or rewriting code fails.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import sys
from dataclasses import dataclass

CODE_KINDS = {
    "unit_tests",
    "rename",
    "format",
    "type_hints",
    "boilerplate",
    "docstring",
    "comments",
    "refactor",
}
PRESERVING_KINDS = {"docstring", "comments", "type_hints", "format"}
JSON_KINDS = {"convert"}
API_KINDS = {"refactor"}
IMPORT_CHECK_KINDS = {"refactor", "boilerplate"}

_FENCE = re.compile(r"```[a-zA-Z0-9_+-]*\n(.*?)```", re.S)


@dataclass
class Validation:
    ok: bool
    check: str
    detail: str
    output: str

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "check": self.check, "detail": self.detail}


def extract_code(text: str) -> str:
    blocks = _FENCE.findall(text)
    return max(blocks, key=len).strip() if blocks else text.strip()


class _Normalize(ast.NodeTransformer):
    """Remove what a behavior-preserving edit is allowed to change."""

    def _strip_docstring(self, node: ast.AST) -> None:
        body = getattr(node, "body", None)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:] or [ast.Pass()]  # type: ignore[attr-defined]

    def visit_Module(self, node: ast.Module) -> ast.AST:
        self._strip_docstring(node)
        return self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        self._strip_docstring(node)
        return self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        self._strip_docstring(node)
        node.returns = None
        return self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        self._strip_docstring(node)
        node.returns = None
        return self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.annotation = None
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST | None:
        if node.value is None:
            return None
        return ast.Assign(targets=[node.target], value=node.value, lineno=node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.AST | None:
        return None if node.module == "typing" else node


def _shape(code: str) -> str:
    tree = _Normalize().visit(ast.parse(code))
    return ast.dump(tree, annotate_fields=False, include_attributes=False)


def _describe(node: ast.stmt) -> str:
    if isinstance(node, ast.ClassDef):
        return f"class {node.name}"
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return f"function {node.name}"
    if isinstance(node, ast.Import | ast.ImportFrom):
        mod = node.module if isinstance(node, ast.ImportFrom) else None
        names = ", ".join(a.name for a in node.names)
        return f"import {mod}.{names}" if mod else f"import {names}"
    text = ast.unparse(node).splitlines()[0]
    return f"statement `{text[:60]}`"


def _shape_diff(code: str, payload: str) -> str:
    """Say *what* a behavior-preserving edit changed, so a repair prompt can be specific.

    Compares the normalized top-level statements of input and output: definitions by
    name, everything else by content.
    """
    norm = _Normalize()
    before = norm.visit(ast.parse(payload)).body
    after = _Normalize().visit(ast.parse(code)).body

    def key(n: ast.stmt) -> str:
        name = getattr(n, "name", None)
        return f"def:{name}" if name else ast.dump(n, annotate_fields=False)

    def body(n: ast.stmt) -> str:
        return ast.dump(n, annotate_fields=False, include_attributes=False)

    b, a = {key(n): n for n in before}, {key(n): n for n in after}
    parts = [f"adds {_describe(a[k])}" for k in a if k not in b]
    parts += [f"removes {_describe(b[k])}" for k in b if k not in a]
    parts += [
        f"changes the code inside {_describe(a[k])}"
        for k in a
        if k in b and k.startswith("def:") and body(a[k]) != body(b[k])
    ]
    if not parts and [key(n) for n in after] != [key(n) for n in before]:
        parts.append("reorders top-level statements")
    return "; ".join(parts[:4]) + ("; ..." if len(parts) > 4 else "")


def _defined_names(tree: ast.AST) -> set[str]:
    return {
        n.name
        for n in getattr(tree, "body", [])
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    }


def _signatures(tree: ast.AST) -> dict[str, tuple[str, ...]]:
    """Top-level public API: name -> parameter names (classes map to ``()``)."""
    out: dict[str, tuple[str, ...]] = {}
    for n in getattr(tree, "body", []):
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef):
            a = n.args
            params = [x.arg for x in a.posonlyargs + a.args + a.kwonlyargs]
            if a.vararg:
                params.append("*" + a.vararg.arg)
            if a.kwarg:
                params.append("**" + a.kwarg.arg)
            out[n.name] = tuple(params)
        elif isinstance(n, ast.ClassDef):
            out[n.name] = ()
    return out


def _top_level_imports(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            names |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
            names.add(n.module.split(".")[0])
    return names


def _resolves(module: str) -> bool:
    if module in sys.stdlib_module_names or module == "__future__":
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _api_problem(code_tree: ast.AST, source_tree: ast.AST) -> str | None:
    before, after = _signatures(source_tree), _signatures(code_tree)
    dropped = sorted(set(before) - set(after))
    if dropped:
        return f"output drops {', '.join(dropped)}, which the input defines"
    changed = sorted(n for n in before if after[n] != before[n])
    if changed:
        n = changed[0]
        return f"output changes the parameters of {n}: {before[n]} -> {after[n]}"
    return None


def validate(kind: str | None, text: str, payload: str = "") -> Validation:
    if not text.strip():
        return Validation(False, "non_empty", "model returned nothing", text)

    if kind in CODE_KINDS:
        code = extract_code(text)
        try:
            tree = ast.parse(code)
        except SyntaxError as exc:
            return Validation(False, "python_syntax", f"line {exc.lineno}: {exc.msg}", code)

        try:
            source_tree = ast.parse(payload) if payload.strip() else None
        except SyntaxError:
            source_tree = None  # input is not Python; skip checks that compare to it

        if kind == "unit_tests":
            tests = [
                n
                for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
                and n.name.startswith("test")
            ]
            if not tests:
                return Validation(False, "has_tests", "no test_ functions found", code)
            if source_tree is not None:
                copied = _defined_names(source_tree) & _defined_names(tree)
                if copied:
                    names = ", ".join(sorted(copied))
                    return Validation(
                        False,
                        "tests_import_code",
                        f"tests redefine {names} instead of importing it",
                        code,
                    )
            return Validation(True, "python_syntax+has_tests", f"{len(tests)} tests", code)

        if kind in IMPORT_CHECK_KINDS:
            known = _top_level_imports(source_tree) if source_tree is not None else set()
            missing = sorted(m for m in _top_level_imports(tree) - known if not _resolves(m))
            if missing:
                return Validation(
                    False,
                    "imports_resolve",
                    f"output imports {', '.join(missing)}, which is not installed or "
                    "does not exist",
                    code,
                )

        if kind in API_KINDS and source_tree is not None:
            problem = _api_problem(tree, source_tree)
            if problem:
                return Validation(False, "api_preserved", problem, code)
            return Validation(True, "python_syntax+api_preserved", "public API intact", code)

        if kind in PRESERVING_KINDS and source_tree is not None:
            if _shape(code) != _shape(payload):
                what = _shape_diff(code, payload)
                return Validation(
                    False,
                    "behavior_preserved",
                    "output changes the code beyond docstrings, comments and annotations"
                    + (f": {what}" if what else ""),
                    code,
                )
            return Validation(True, "python_syntax+behavior_preserved", "unchanged logic", code)
        return Validation(True, "python_syntax", "parses", code)

    if kind in JSON_KINDS:
        body = extract_code(text)
        try:
            json.loads(body)
        except json.JSONDecodeError:
            return Validation(True, "non_empty", "non-JSON conversion target", body)
        return Validation(True, "json_parse", "parses", body)

    return Validation(True, "non_empty", f"{len(text)} characters", text.strip())
