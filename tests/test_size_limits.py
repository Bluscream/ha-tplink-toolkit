"""Keep source files and functions within the repository's size limits."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILE_LIMIT = 1000
FUNCTION_LIMIT = 200
# Vendored code is checked in python-kasa.
SOURCES = sorted(
    path
    for folder in ("custom_components", "tests", "scripts")
    for path in (ROOT / folder).rglob("*.py")
    if "kasa_ble" not in path.parts
)


def test_sources_found() -> None:
    """Guard the guard: an empty glob would make every limit pass."""
    assert len(SOURCES) >= 5


def test_file_length() -> None:
    """No source file exceeds the line limit."""
    over = [
        f"{path.relative_to(ROOT)}: {lines} lines"
        for path in SOURCES
        if (lines := len(path.read_text(encoding="utf-8").splitlines())) > FILE_LIMIT
    ]
    assert not over, f"files over {FILE_LIMIT} lines:\n" + "\n".join(over)


def test_function_length() -> None:
    """No function exceeds the line limit."""
    over = []
    for path in SOURCES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                length = (node.end_lineno or node.lineno) - node.lineno + 1
                if length > FUNCTION_LIMIT:
                    over.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name}: {length}")
    assert not over, f"functions over {FUNCTION_LIMIT} lines:\n" + "\n".join(over)
