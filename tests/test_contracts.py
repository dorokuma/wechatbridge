"""Offline AST and build-entry contract guard tests."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "wechatbridge"


def _iter_calls_with_enclosing_func(tree: ast.AST):
    """Yield (enclosing_func_name | None, ast.Call) pairs by AST scope."""
    stack: list[str] = []

    def _visit(node: ast.AST):
        is_func = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if is_func:
            stack.append(node.name)
        if isinstance(node, ast.Call):
            yield (stack[-1] if stack else None), node
        for child in ast.iter_child_nodes(node):
            yield from _visit(child)
        if is_func:
            stack.pop()

    yield from _visit(tree)


def _call_target_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


class TestArchitectureContracts(unittest.TestCase):
    def test_single_serial_entry_process_message_ast(self):
        """process_message() is only called in main._safe_process_message, which is only called in _serial_worker."""
        py_files = sorted(PKG_DIR.glob("*.py"))
        self.assertTrue(py_files, "expected package python files")

        process_message_callers: list[tuple[str, str | None, int]] = []
        safe_wrapper_callers: list[tuple[str, str | None, int]] = []

        for path in py_files:
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for enclosing, call in _iter_calls_with_enclosing_func(tree):
                target = _call_target_name(call.func)
                if target == "process_message":
                    process_message_callers.append((rel, enclosing, call.lineno))
                elif target == "_safe_process_message":
                    safe_wrapper_callers.append((rel, enclosing, call.lineno))

        self.assertTrue(process_message_callers, "expected at least one call to process_message")
        for rel, enclosing, lineno in process_message_callers:
            self.assertEqual(
                (rel, enclosing),
                ("wechatbridge/main.py", "_safe_process_message"),
                f"unexpected process_message() call at {rel}:{lineno} inside {enclosing}",
            )

        self.assertTrue(safe_wrapper_callers, "expected at least one call to _safe_process_message")
        for rel, enclosing, lineno in safe_wrapper_callers:
            self.assertEqual(
                (rel, enclosing),
                ("wechatbridge/main.py", "_serial_worker"),
                f"unexpected _safe_process_message() call at {rel}:{lineno} inside {enclosing}",
            )

    def test_outbox_unified_exit_ast(self):
        """message_flow.py and slash_meta.py must not bypass outbox via direct client.send_message/send_media."""
        targets = [
            PKG_DIR / "message_flow.py",
            PKG_DIR / "slash_meta.py",
        ]
        violations: list[str] = []
        for path in targets:
            self.assertTrue(path.is_file(), f"missing {path}")
            rel = path.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if node.func.attr in ("send_message", "send_media"):
                        violations.append(f"{rel}:{node.lineno} -> {ast.unparse(node.func)}")
        self.assertEqual(violations, [], f"direct client send bypasses outbox: {violations}")

    def test_memory_modules_isolation_ast(self):
        """wechatbridge/memory*.py must not import ILinkClient or reference _serialize_lock/msg_tasks."""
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
        """Makefile and CI workflow must agree on unittest discover -s tests."""
        expected = "unittest discover -s tests"
        makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        workflow = (REPO_ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
        self.assertIn(expected, makefile)
        self.assertIn(expected, workflow)


if __name__ == "__main__":
    unittest.main()
