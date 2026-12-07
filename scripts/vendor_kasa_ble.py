"""Copy ``kasa.ble`` from a python-kasa checkout into the integration.

Home Assistant ships a python-kasa release without BLE onboarding, so the
integration carries its own copy until that is released. Imports of the rest
of python-kasa are pointed at the installed ``kasa`` package.

Usage: python scripts/vendor_kasa_ble.py <path to python-kasa checkout>
"""

from __future__ import annotations

import argparse
import re
import subprocess
from pathlib import Path

TARGET = Path(__file__).resolve().parents[1] / "custom_components/tplink_toolkit/kasa_ble"
#: ``from ..module import x`` and ``from ..pkg.module import x``, at any indentation.
PARENT_IMPORT = re.compile(r"^(\s*)from \.\.([\w.]+) import", re.MULTILINE)
#: Anything relative that leaves the package and was not rewritten.
LEFTOVER = re.compile(r"^\s*from \.\.", re.MULTILINE)


def rewrite(text: str) -> str:
    """Point parent-package imports at the installed ``kasa`` package."""
    rewritten = PARENT_IMPORT.sub(r"\1from kasa.\2 import", text)
    if LEFTOVER.search(rewritten):
        msg = "a parent-relative import could not be rewritten"
        raise ValueError(msg)
    return rewritten


def _git(checkout: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 - fixed argv, path from the caller
        ["git", "-C", str(checkout), *args],  # noqa: S607 - git from PATH
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def vendor(checkout: Path) -> str:
    """Copy the package and return the revision it came from."""
    source = checkout / "kasa" / "ble"
    modules = sorted(source.glob("*.py"))
    if not modules:
        msg = f"No modules found in {source}"
        raise SystemExit(msg)
    revision = _git(checkout, "rev-parse", "--short", "HEAD")
    if _git(checkout, "status", "--porcelain", "--", "kasa/ble"):
        revision += "-dirty"

    TARGET.mkdir(exist_ok=True)
    for stale in set(TARGET.glob("*.py")) - {TARGET / m.name for m in modules}:
        stale.unlink()
    for module in modules:
        try:
            text = rewrite(module.read_text(encoding="utf-8"))
        except ValueError as ex:
            msg = f"{module.name}: {ex}"
            raise SystemExit(msg) from ex
        header = f"# Vendored from python-kasa {revision} (kasa/ble/{module.name}); do not edit.\n"
        (TARGET / module.name).write_text(header + text, encoding="utf-8", newline="\n")
    return revision


def main() -> None:
    """Run the vendoring from the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    revision = vendor(parser.parse_args().checkout)
    print(f"Vendored kasa.ble from {revision} into {TARGET}")  # noqa: T201 - CLI output


if __name__ == "__main__":
    main()
