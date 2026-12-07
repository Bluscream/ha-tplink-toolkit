"""Render the brand PNGs from the SVG sources in docs/.

Home Assistant serves custom integration brand images from the integration's
``brand`` folder: icon 256 px (512 px for @2x), logo 128 px high (256 px for @2x).
Needs ``resvg`` on PATH.

Usage: python scripts/render_brand.py
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = ROOT / "docs"
BRAND = ROOT / "custom_components" / "tplink_toolkit" / "brand"

# (source svg, output path, resvg size flag, size)
RENDERS = (
    ("brand/icon.svg", BRAND / "icon.png", "-w", 256),
    ("brand/icon.svg", BRAND / "icon@2x.png", "-w", 512),
    ("brand/logo.svg", BRAND / "logo.png", "-h", 128),
    ("brand/logo.svg", BRAND / "logo@2x.png", "-h", 256),
    ("brand/dark_logo.svg", BRAND / "dark_logo.png", "-h", 128),
    ("brand/dark_logo.svg", BRAND / "dark_logo@2x.png", "-h", 256),
    ("banner.svg", SOURCES / "banner.png", "-w", 1280),
)


def main() -> None:
    """Render every brand image."""
    resvg = shutil.which("resvg")
    if resvg is None:
        msg = "resvg not found on PATH"
        raise SystemExit(msg)
    BRAND.mkdir(exist_ok=True)
    for source, target, flag, size in RENDERS:
        svg = SOURCES / source
        subprocess.run(  # noqa: S603 - fixed argv built from repository paths
            [resvg, "--resources-dir", str(svg.parent), flag, str(size), str(svg), str(target)],
            check=True,
        )
        print(f"{target.relative_to(ROOT)}")  # noqa: T201 - CLI output


if __name__ == "__main__":
    main()
