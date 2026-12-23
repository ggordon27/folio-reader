#!/usr/bin/env python3
"""Packages zotero-plugin/ into zotero-plugin/folio-zotero-bridge.xpi."""

from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT / "zotero-plugin"
XPI_PATH = PLUGIN_DIR / "folio-zotero-bridge.xpi"

FILES = ["manifest.json", "bootstrap.js"]


def build():
    with zipfile.ZipFile(XPI_PATH, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in FILES:
            src = PLUGIN_DIR / name
            if not src.is_file():
                raise FileNotFoundError(f"Missing plugin file: {src}")
            zf.write(src, arcname=name)
    print(f"Built {XPI_PATH} ({XPI_PATH.stat().st_size} bytes)")


if __name__ == "__main__":
    build()
