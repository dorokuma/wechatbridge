"""Offline AST and build-entry contract guard tests."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "wechatbridge"


def _iter_nodes_with_enclosing_func(tree: ast.AST):
    """Yield (enclosing_func_name | None, ast.AST) pairs by AST scope, skipping imports."""
    stack: list[str] = []

    def _visit(node: ast.AST):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return
        is_func = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if is_func:
            stack.append(node.name)
        yield (stack[-1] if stack else None), node
        for child in ast.iter_child_nodes(node):
            yield from _visit(child)
        if is_func:
            stack.pop()

    yield from _visit(tree)


def _symbol_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _extract_make_recipe_lines(makefile_text: str, target: str) -> list[str]:
    """Return non-comment TAB-indented recipe lines for a Makefile target."""
    recipe: list[str] = []
    in_target = False
    for line in makefile_text.splitlines():
        if not in_target:
            if not line.startswith(("\t", "#")) and ":" in line:
                lhs, rhs = line.split(":", 1)
                if lhs.strip() == target and not rhs.startswith("="):
                    in_target = True
            continue
        if line.startswith("\t"):
            stripped = line.lstrip("\t").strip()
            if stripped and not stripped.startswith("#"):
                recipe.append(stripped)
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        else:
            break
    return recipe


class TestArchitectureContracts(unittest.TestCase):
    def test_single_serial_entry_process_message_ast(self):
        """process_message is only directly called or value-referenced in _safe_process_message, which is only directly called or value-referenced in _serial_worker."""
        py_files = sorted(PKG_DIR.glob("*.py"))
        self.assertTrue(py_files, "expected package python files")

        allowed = {
            "process_message": ("wechatbridge/main.py", "_safe_process_message"),
            "_safe_process_message": ("wechatbridge/main.py", "_serial_worker"),
        }
        calls: dict[str, list[tuple[str, str | None, int]]] = {k: [] for k in allowed}
        refs: dict[str, list[tuple[str, str | None, int]]] = {k: [] for k in allowed}

        for path in py_files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for enclosing, node in _iter_nodes_with_enclosing_func(tree):
                if isinstance(node, ast.Call):
                    target = _symbol_name(node.func)
                    if target in allowed:
                        calls[target].append((rel, enclosing, node.lineno))
                elif isinstance(node, (ast.Name, ast.Attribute)):
                    target = _symbol_name(node)
                    if target in allowed:
                        refs[target].append((rel, enclosing, node.lineno))

        for symbol, expected_loc in allowed.items():
            self.assertTrue(calls[symbol], f"expected at least one call to {symbol}")
            for rel, enclosing, lineno in calls[symbol]:
                self.assertEqual(
                    (rel, enclosing),
                    expected_loc,
                    f"unexpected {symbol}() call at {rel}:{lineno} inside {enclosing}",
                )
            for rel, enclosing, lineno in refs[symbol]:
                self.assertEqual(
                    (rel, enclosing),
                    expected_loc,
                    f"unexpected {symbol} reference at {rel}:{lineno} inside {enclosing}",
                )

    def test_outbox_unified_exit_ast(self):
        """Modules outside ilink.py/outbox.py must not bypass outbox via direct send_message/send_media/send_media_message."""
        allowed_files = {"ilink.py", "outbox.py"}
        forbidden_methods = {"send_message", "send_media", "send_media_message"}
        targets = [p for p in sorted(PKG_DIR.glob("*.py")) if p.name not in allowed_files]
        self.assertTrue(targets, "expected non-outbox package python files")

        violations: list[str] = []
        for path in targets:
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in forbidden_methods:
                        violations.append(f"{rel}:{node.lineno} -> {ast.unparse(node.func)}")
        self.assertEqual(violations, [], f"direct client send bypasses outbox: {violations}")

    def test_memory_modules_isolation_ast(self):
        """wechatbridge/memory*.py must not directly import ILinkClient or value-reference _serialize_lock/msg_tasks."""
        memory_files = sorted(PKG_DIR.glob("memory*.py"))
        self.assertTrue(memory_files, "expected memory*.py modules")

        forbidden_symbols = {"ILinkClient", "_serialize_lock", "msg_tasks"}
        violations: list[str] = []

        for path in memory_files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        if alias.name == "ILinkClient" or alias.asname == "ILinkClient":
                            violations.append(f"{rel}:{node.lineno} imports {alias.name}")
                elif isinstance(node, ast.Name) and node.id in forbidden_symbols:
                    violations.append(f"{rel}:{node.lineno} references {node.id}")
                elif isinstance(node, ast.Attribute) and node.attr in forbidden_symbols:
                    violations.append(f"{rel}:{node.lineno} accesses .{node.attr}")

        self.assertEqual(violations, [], f"memory module isolation violated: {violations}")

    def test_check_entry_consistency(self):
        """Makefile check recipe and CI 'Run test suite' step must run unittest discover -s tests."""
        expected = "unittest discover -s tests"
        makefile_text = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        recipe_lines = _extract_make_recipe_lines(makefile_text, "check")
        self.assertTrue(recipe_lines, "expected non-empty recipe for Makefile target 'check'")
        self.assertIn(expected, "\n".join(recipe_lines))

        workflow_text = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        workflow = yaml.safe_load(workflow_text)
        jobs = (workflow or {}).get("jobs") or {}
        run_steps = [
            step
            for job in jobs.values()
            if isinstance(job, dict)
            for step in (job.get("steps") or [])
            if isinstance(step, dict) and step.get("name") == "Run test suite"
        ]
        self.assertTrue(run_steps, "expected 'Run test suite' step in .github/workflows/tests.yml")
        for step in run_steps:
            self.assertIn(expected, step.get("run") or "")


if __name__ == "__main__":
    unittest.main()
