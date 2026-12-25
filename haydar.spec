# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller onedir spec for Haydar. Produces one shared folder ``dist/haydar/``:

  * dist/haydar/haydar.exe      -- windowed (no console); the GUI + tray + hotkey.
  * dist/haydar/haydar-cli.exe  -- console; the optional expert CLI (shared libs).
  * dist/haydar/_internal/      -- shared Python/Qt/ChromaDB/PyTorch runtime.

Before building, run ``python scripts/pull-rg.py`` so ``src/haydar/bin/rg.exe``
exists; it is bundled so keyword search works in the packaged app.
"""

import os
from PyInstaller.utils.hooks import collect_all, copy_metadata

# --- Collect data, binaries, and hidden imports for heavy dependencies ---------
datas = [("CHANGELOG.md", ".")]
binaries = []
hiddenimports = [
    "chromadb",
    "chromadb.db.impl",
    "chromadb.db.impl.sqlite",
    "tokenizers",
    "sentence_transformers",
    "onnxruntime",
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtNetwork",
    "PySide6.QtSvg",
    "PySide6.QtWidgets",
    "pynput.keyboard._win32",
    "pynput.mouse._win32",
    "watchdog.observers.read_directory_changes",
    "watchdog.observers.winapi",
]

for pkg in (
    "chromadb",
    "sentence_transformers",
    "tokenizers",
    "onnxruntime",
    "huggingface_hub",
    # transformers imports `kernels` when loading sentence-transformer models,
    # and kernels reads `_internals/python_depends.json` at import time.
    "kernels",
    "tqdm",
    "pytesseract",
    "PIL",
):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        # Package may not expose data/binaries; keep going.
        pass

# Some packages ship importlib metadata that libraries query at runtime.
for pkg in ("sentence_transformers", "chromadb", "tqdm", "pytesseract", "Pillow"):
    try:
        datas += copy_metadata(pkg)
    except Exception:
        pass

# Bundle the ripgrep binary if it has been fetched (scripts/pull-rg.py).
_rg = os.path.join("src", "haydar", "bin", "rg.exe")
if os.path.exists(_rg):
    binaries += [(_rg, os.path.join("haydar", "bin"))]

# --- Analysis (both executables share one MERGE / COLLECT onedir tree) ---------
# Test builds only. Never install the socket audit hook in release packages.
probe_hooks = ["scripts/offline_hook.py"] if os.environ.get("HAYDAR_BUILD_OFFLINE_PROBE") == "1" else []
gui_a = Analysis(
    ["scripts/offline_gui.py" if probe_hooks else "src/haydar/gui_main.py"],
    pathex=["src"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=probe_hooks,
    excludes=[],
    noarchive=False,
)

cli_a = Analysis(
    ["src/haydar/__main__.py"],
    pathex=["src"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=probe_hooks,
    excludes=[],
    noarchive=False,
)

MERGE(
    (gui_a, "haydar", "haydar"),
    (cli_a, "haydar-cli", "haydar-cli"),
)

gui_pyz = PYZ(gui_a.pure, gui_a.zipped_data)
cli_pyz = PYZ(cli_a.pure, cli_a.zipped_data)

# Windowed GUI executable (onedir: exclude_binaries=True).
exe_gui = EXE(
    gui_pyz,
    gui_a.scripts,
    [],
    exclude_binaries=True,
    name="haydar",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

# Console CLI executable co-located in dist/haydar/ (shares _internal/).
exe_cli = EXE(
    cli_pyz,
    cli_a.scripts,
    [],
    exclude_binaries=True,
    name="haydar-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe_gui,
    gui_a.binaries,
    gui_a.datas,
    exe_cli,
    cli_a.binaries,
    cli_a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="haydar",
)
