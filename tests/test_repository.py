"""Checks on repository files: translations and the vendoring script."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "custom_components" / "tplink_toolkit"


def _load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_english_translation_matches_strings() -> None:
    """translations/en.json is a copy of strings.json."""
    strings = json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8"))
    english = json.loads((INTEGRATION / "translations" / "en.json").read_text(encoding="utf-8"))
    assert english == strings


def test_every_used_key_has_a_string() -> None:
    """Every step, error, abort and progress key used in code is translated."""
    config = json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8"))["config"]
    source = (INTEGRATION / "config_flow.py").read_text(encoding="utf-8")
    source += (INTEGRATION / "provisioning.py").read_text(encoding="utf-8")
    form_steps = set(re.findall(r'async_show_form\(\s*step_id="(\w+)"', source))
    progress = set(re.findall(r"self\._progress\(\"(\w+)\"", source))
    errors = set(re.findall(r'self\._error = "(\w+)"', source))
    errors |= set(re.findall(r'"(password_required)"', source))
    aborts = set(re.findall(r'reason="(\w+)"', source))
    aborts |= set(re.findall(r'return "(\w+)"\n', source))
    aborts |= set(re.findall(r'Handover\.\w+: "(\w+)"', source))
    assert form_steps, "pattern matched nothing"
    assert form_steps <= set(config["step"])
    assert progress <= set(config["progress"])
    assert errors <= set(config["error"])
    assert aborts - {"reason"} <= set(config["abort"])


def test_every_exception_key_has_a_string() -> None:
    """Every translation key raised by the actions is translated."""
    exceptions = json.loads((INTEGRATION / "strings.json").read_text(encoding="utf-8"))[
        "exceptions"
    ]
    source = "".join(
        (INTEGRATION / name).read_text(encoding="utf-8")
        for name in ("services.py", "target.py", "provisioning.py")
    )
    used = set(re.findall(r'_error\(key="(\w+)"', source))
    used |= set(re.findall(r'translation_key="(\w+)"', source))
    assert used, "pattern matched nothing"
    assert used <= set(exceptions), used - set(exceptions)


def test_vendoring_rewrites_parent_imports() -> None:
    """Imports leaving kasa.ble point at the installed kasa package."""
    vendor = _load_script("vendor_kasa_ble")
    source = (
        "from ..exceptions import KasaException\n"
        "from ..device import WifiNetwork\n"
        "    from ..pkg.module import thing\n"
        "from .session import BleLink\n"
    )
    assert vendor.rewrite(source) == (
        "from kasa.exceptions import KasaException\n"
        "from kasa.device import WifiNetwork\n"
        "    from kasa.pkg.module import thing\n"
        "from .session import BleLink\n"
    )


def test_vendoring_refuses_unrewritable_imports() -> None:
    """``from .. import x`` cannot be rewritten and must not slip through."""
    vendor = _load_script("vendor_kasa_ble")
    with pytest.raises(ValueError, match="could not be rewritten"):
        vendor.rewrite("from .. import exceptions\n")


def test_vendored_copy_has_no_parent_imports() -> None:
    """The vendored package only imports itself and the installed kasa."""
    for module in (INTEGRATION / "kasa_ble").glob("*.py"):
        text = module.read_text(encoding="utf-8")
        assert not re.search(r"^\s*from \.\.", text, re.MULTILINE), module.name
        assert text.startswith("# Vendored from python-kasa "), module.name
