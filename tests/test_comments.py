"""Every function and class must explain itself in plain English, so beginners can follow the code."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY_FILES = sorted((ROOT / "autobot").rglob("*.py")) + [ROOT / "scripts" / "deps_ok.py"]


def test_every_python_function_and_class_has_a_comment():
    missing = []
    for f in PY_FILES:
        tree = ast.parse(f.read_text(encoding="utf-8"))
        if not ast.get_docstring(tree):
            missing.append(f"{f.relative_to(ROOT)} (file header)")
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and not ast.get_docstring(node):
                missing.append(f"{f.relative_to(ROOT)}:{node.lineno} {node.name}")
    assert not missing, "Add a short plain-English docstring to:\n" + "\n".join(missing)


def test_every_dashboard_function_has_a_comment():
    lines = (ROOT / "autobot" / "dashboard" / "static" / "index.html").read_text(encoding="utf-8").splitlines()
    starts = re.compile(r"^\s*((async\s+)?function\s+\w+|const\s+[\w$]+\s*=\s*(async\s*)?\([^)]*\)\s*=>)")
    missing = [
        f"line {i + 1}: {line.strip()[:60]}"
        for i, line in enumerate(lines)
        if starts.match(line) and not lines[i - 1].strip().startswith("//")
    ]
    assert not missing, "Add a // comment above:\n" + "\n".join(missing)
