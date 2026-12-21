# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Egg Relay desktop client (Windows x64).

Build layout (``--onedir``, GUI / ``console=False``):

    dist/EggRelay/
        EggRelay.exe
        _internal/
            aistudio_api/static/index.html
            defaults/config.yaml
            extension/edge-cookie-sync/
            resources/icon.ico
            resources/bin/waa-signer.exe       (prepared by build.ps1 / CI)
            resources/bin/cloudflared.exe      (prepared by build.ps1 / CI)

``resources/bin/waa-signer.exe`` and ``resources/bin/cloudflared.exe`` are
NOT committed to Git. ``desktop/build.ps1`` (and the GitHub Actions release
workflow) prepare them before invoking PyInstaller; the spec only bundles
them when present so a source-only build still produces a usable app.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_all,
    collect_submodules,
)

DESKTOP_DIR = Path(SPECPATH).resolve()
REPO_ROOT = DESKTOP_DIR.parent

# ---------------------------------------------------------------------------
# Pathex: source trees imported at runtime by the frozen workers.
# ---------------------------------------------------------------------------
PATHEX = [
    str(DESKTOP_DIR / "src"),
    str(REPO_ROOT / "aistudio-api" / "src"),
    str(REPO_ROOT / "gateway"),
]
for _entry in PATHEX:
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

# ---------------------------------------------------------------------------
# Data assets: must mirror egg_relay_desktop.paths and aistudio_api.api.app.
# ---------------------------------------------------------------------------
REQUIRED_DATAS = [
    (
        REPO_ROOT / "aistudio-api" / "src" / "aistudio_api" / "static",
        "aistudio_api/static",
    ),
    (REPO_ROOT / "aistudio-api" / "defaults" / "config.yaml", "defaults"),
    (REPO_ROOT / "extension" / "edge-cookie-sync", "extension/edge-cookie-sync"),
    (DESKTOP_DIR / "resources" / "icon.png", "resources"),
    (DESKTOP_DIR / "resources" / "icon.ico", "resources"),
]

datas = []
for _source, _dest in REQUIRED_DATAS:
    if not _source.exists():
        raise SystemExit(
            f"[EggRelay.spec] required data asset is missing: {_source}"
        )
    datas.append((str(_source), _dest))

# ---------------------------------------------------------------------------
# Native helper binaries. Prepared by build.ps1 / CI before PyInstaller runs.
# ---------------------------------------------------------------------------
binaries = []
for _exe_name in ("waa-signer.exe", "cloudflared.exe"):
    _candidate = DESKTOP_DIR / "resources" / "bin" / _exe_name
    if _candidate.is_file():
        binaries.append((str(_candidate), "resources/bin"))
    else:
        print(
            "[EggRelay.spec] WARNING: missing optional bundled binary "
            f"{_candidate} (run desktop/build.ps1 to prepare it)"
        )

# ---------------------------------------------------------------------------
# Hidden imports / package data / native libraries.
# ---------------------------------------------------------------------------
hiddenimports = []

# Packages whose complete module tree is needed (dynamic imports, routers,
# plugins, uvicorn protocol/lifespan implementations, Pillow codecs, ...).
SUBMODULE_PACKAGES = [
    "egg_relay_desktop",
    "aistudio_api",
    "pystray",
    "PIL",
    "uvicorn",
    "fastapi",
    "starlette",
    "pydantic",
    "pydantic_core",
    "httpx",
    "httpcore",
    "h2",
    "hpack",
    "hyperframe",
    "socksio",
    "yaml",
    "dotenv",
    "multipart",
    "python_multipart",
    "websockets",
    "bottle",
    "proxy_tools",
]
for _package in SUBMODULE_PACKAGES:
    try:
        hiddenimports.extend(collect_submodules(_package))
    except Exception as _exc:  # noqa: BLE001 - optional helper packages
        print(
            f"[EggRelay.spec] WARNING: collect_submodules({_package!r}) failed: {_exc}"
        )

# Packages carrying native DLLs and non-Python data files. collect_all gathers
# package data, dynamic libraries and all submodules, which preserves:
#   * webview/lib/WebView2Loader.dll + WebView2 managed assemblies (pythonnet)
#   * pythonnet/runtime/Python.Runtime.dll
#   * clr_loader/ffi/dlls/*/ClrLoader.dll
for _native_package in ("webview", "pythonnet", "clr_loader"):
    try:
        _pkg_datas, _pkg_binaries, _pkg_hidden = collect_all(_native_package)
    except Exception as _exc:  # noqa: BLE001 - platform-specific packages
        print(
            f"[EggRelay.spec] WARNING: collect_all({_native_package!r}) failed: {_exc}"
        )
        continue
    datas.extend(_pkg_datas)
    binaries.extend(_pkg_binaries)
    hiddenimports.extend(_pkg_hidden)

# Top-level modules living in the flat ``gateway/`` directory (no __init__.py,
# imported via sys.path entry "gateway").
hiddenimports.extend(
    [
        "gateway",
        "admin_ui",
        "cache_store",
        "log_store",
        "quota_store",
        "repo_updater",
        "token_store",
        # pytray / webview backend modules are imported lazily at runtime.
        "pystray._win32",
        "pystray._base",
        "webview.platforms.winforms",
        "webview.platforms.edgechromium",
        "webview.platforms.win32",
        # uvicorn optional protocol / lifespan implementations.
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.loops.asyncio",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.http.h11_impl",
        "uvicorn.protocols.http.httptools_impl",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.protocols.websockets.websockets_impl",
        "uvicorn.lifespan.on",
        # HTTP / proxy / multipart helpers imported lazily by httpx & fastapi.
        "httpx",
        "h2",
        "socksio",
        "yaml",
        "dotenv",
        "multipart",
        "python_multipart",
    ]
)

# De-duplicate while preserving order.
def _dedupe(items):
    seen = set()
    result = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


hiddenimports = _dedupe(hiddenimports)

# ---------------------------------------------------------------------------
# Analysis / EXE / COLLECT
# ---------------------------------------------------------------------------
a = Analysis(
    [str(DESKTOP_DIR / "launcher.py")],
    pathex=PATHEX,
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "pytest", "_pytest"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="EggRelay",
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
    icon=str(DESKTOP_DIR / "resources" / "icon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="EggRelay",
)
