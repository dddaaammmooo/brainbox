"""Checks that every module, class, and function is documented."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]  # of the repository
#: Every Python file of the project.
FILES = [path for folder in ("src", "tests", "examples") for path in sorted((ROOT / folder).rglob("*.py"))]


@pytest.mark.parametrize("path", FILES, ids=lambda path: path.relative_to(ROOT).as_posix())
def test_everything_has_a_docstring(path: Path) -> None:
    """Nothing is left out, not even private helpers and tests."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    documentable = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    missing = [
        f"line {getattr(node, 'lineno', 1)}: {getattr(node, 'name', 'module')}"
        for node in ast.walk(tree)
        if isinstance(node, documentable) and not ast.get_docstring(node)
    ]
    assert missing == []
