"""Path resolution for read-only resources and user-writable desktop data.

Read-only resources live either in the source checkout (development) or in a
PyInstaller bundle (``sys._MEIPASS`` / the executable directory). User data
always lives under :func:`resolve_user_data_dir`, never inside the repository
unless the user explicitly points ``EGG_RELAY_DATA_DIR`` there.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .constants import (
    AISTUDIO_CONFIG_FILE_NAME,
    DESKTOP_SETTINGS_FILE_NAME,
    EGG_RELAY_DATA_DIR_ENV,
    LINUX_DATA_DIR_NAME,
    MACOS_DATA_DIR_NAME,
    PORTABLE_DATA_DIR_NAME,
    PORTABLE_FLAG_NAME,
    WINDOWS_DATA_DIR_NAME,
)


def is_frozen() -> bool:
    """Return True when running from a PyInstaller-style frozen bundle."""
    return bool(getattr(sys, "frozen", False))


def _source_repo_root() -> Path:
    """Return the repository root when running from ``desktop/src``."""
    # desktop/src/egg_relay_desktop/paths.py -> repo root is parents[3]
    return Path(__file__).resolve().parents[3]


def _executable_dir() -> Path:
    """Return the directory containing the running executable/interpreter."""
    try:
        return Path(sys.executable).resolve().parent
    except OSError:
        return Path.cwd()


def resource_roots() -> list[Path]:
    """Return read-only resource roots in lookup order."""
    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen():
        if meipass:
            roots.append(Path(meipass))
        roots.append(_executable_dir())
        return roots
    roots.extend([_source_repo_root(), _executable_dir()])
    # Preserve order while removing duplicates.
    deduped: list[Path] = []
    for root in roots:
        if root not in deduped:
            deduped.append(root)
    return deduped


def _first_existing(candidates: Iterable[Path]) -> Path | None:
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _first_existing_dir(candidates: Iterable[Path]) -> Path | None:
    for candidate in candidates:
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return None


def find_waa_signer() -> Path | None:
    """Locate ``waa-signer(.exe)`` in source and bundled layouts.

    Lookup order: ``aistudio-api/waa-signer/bin/`` first (canonical source
    build used by development/tests), then ``desktop/resources/bin/`` (staging
    copy prepared by ``build.ps1``), then ``_MEIPASS/resources/bin/`` /
    executable-side ``resources/bin`` for the PyInstaller bundle.
    """
    exe_name = "waa-signer.exe" if sys.platform.startswith("win") else "waa-signer"
    candidates: list[Path] = []
    for root in resource_roots():
        candidates.append(root / "aistudio-api" / "waa-signer" / "bin" / exe_name)
        candidates.append(root / "desktop" / "resources" / "bin" / exe_name)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "resources" / "bin" / exe_name)
    candidates.append(_executable_dir() / "resources" / "bin" / exe_name)
    return _first_existing(candidates)


def find_cloudflared() -> Path | None:
    """Locate the ``cloudflared`` executable or return None if unavailable."""
    exe_name = "cloudflared.exe" if sys.platform.startswith("win") else "cloudflared"
    candidates: list[Path] = []
    for root in resource_roots():
        candidates.append(root / "desktop" / "resources" / "bin" / exe_name)
        candidates.append(root / "resources" / "bin" / exe_name)
        candidates.append(root / "cloudflared" / exe_name)
    found = _first_existing(candidates)
    if found is not None:
        return found
    which = shutil.which("cloudflared")
    return Path(which) if which else None


def find_aistudio_default_config() -> Path | None:
    """Locate the read-only ``aistudio-api/defaults/config.yaml`` template."""
    candidates: list[Path] = []
    for root in resource_roots():
        candidates.append(root / "aistudio-api" / "defaults" / AISTUDIO_CONFIG_FILE_NAME)
        candidates.append(root / "defaults" / AISTUDIO_CONFIG_FILE_NAME)
        candidates.append(
            root / "resources" / "aistudio-api" / "defaults" / AISTUDIO_CONFIG_FILE_NAME
        )
    return _first_existing(candidates)


def find_extension_dir() -> Path | None:
    """Locate the bundled/source ``extension/edge-cookie-sync`` directory."""
    candidates: list[Path] = []
    for root in resource_roots():
        candidates.append(root / "extension" / "edge-cookie-sync")
        candidates.append(root / "resources" / "extension" / "edge-cookie-sync")
    return _first_existing_dir(candidates)


def _find_icon(file_name: str) -> Path | None:
    candidates: list[Path] = []
    for root in resource_roots():
        candidates.append(root / "desktop" / "resources" / file_name)
        candidates.append(root / "resources" / file_name)
    return _first_existing(candidates)


def find_icon_png() -> Path | None:
    """Locate ``desktop/resources/icon.png``."""
    return _find_icon("icon.png")


def find_icon_ico() -> Path | None:
    """Locate ``desktop/resources/icon.ico``."""
    return _find_icon("icon.ico")


def find_gateway_source_dir() -> Path | None:
    """Locate the directory that contains ``gateway.py``."""
    candidates: list[Path] = []
    for root in resource_roots():
        candidates.append(root / "gateway")
        candidates.append(root / "resources" / "gateway")
    for candidate in candidates:
        try:
            if (candidate / "gateway.py").is_file():
                return candidate
        except OSError:
            continue
    return None


def find_aistudio_src_dir() -> Path | None:
    """Locate the ``aistudio-api/src`` import root."""
    candidates: list[Path] = []
    for root in resource_roots():
        candidates.append(root / "aistudio-api" / "src")
        candidates.append(root / "src")
    for candidate in candidates:
        try:
            if (candidate / "aistudio_api").is_dir():
                return candidate
        except OSError:
            continue
    return None


def _platform_data_dir() -> Path:
    """Return the standard per-user application data directory."""
    if sys.platform.startswith("win"):
        local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
        base = (
            Path(local_app_data)
            if local_app_data
            else Path.home() / "AppData" / "Local"
        )
        return base / WINDOWS_DATA_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / MACOS_DATA_DIR_NAME
    xdg_data_home = (os.environ.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg_data_home) if xdg_data_home else Path.home() / ".local" / "share"
    return base / LINUX_DATA_DIR_NAME


def resolve_user_data_dir(executable_dir: Path | None = None) -> Path:
    """Resolve the user-writable desktop data root directory.

    Priority:
        1. ``EGG_RELAY_DATA_DIR`` environment variable.
        2. ``EggRelayData`` next to the executable when ``portable.flag`` exists.
        3. Standard per-platform application data directory.
    """
    override = (os.environ.get(EGG_RELAY_DATA_DIR_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    base_dir = Path(executable_dir) if executable_dir is not None else _executable_dir()
    try:
        if (base_dir / PORTABLE_FLAG_NAME).is_file():
            return base_dir / PORTABLE_DATA_DIR_NAME
    except OSError:
        pass
    return _platform_data_dir()


@dataclass(frozen=True)
class AppPaths:
    """Resolved read-only resource paths and user-writable data paths."""

    # User-writable data tree
    user_data_dir: Path
    data_dir: Path
    accounts_dir: Path
    dumps_dir: Path
    tmp_dir: Path
    gateway_dir: Path
    cloudflared_dir: Path
    secrets_dir: Path
    logs_dir: Path
    browser_profiles_dir: Path

    # Read-only resources (None when not shipped in this layout)
    repo_root: Path
    waa_signer_exe: Path | None
    cloudflared_exe: Path | None
    aistudio_default_config: Path | None
    extension_dir: Path | None
    icon_png: Path | None
    icon_ico: Path | None
    gateway_source_dir: Path | None = None
    aistudio_src_dir: Path | None = None

    @property
    def aistudio_config_file(self) -> Path:
        """Writable aistudio-api ``config.yaml`` under the data directory."""
        return self.data_dir / AISTUDIO_CONFIG_FILE_NAME

    @property
    def desktop_settings_file(self) -> Path:
        """Path of ``desktop_settings.json``."""
        return self.user_data_dir / DESKTOP_SETTINGS_FILE_NAME

    def writable_dirs(self) -> tuple[Path, ...]:
        """All user-writable directories managed by the desktop app."""
        return (
            self.user_data_dir,
            self.data_dir,
            self.accounts_dir,
            self.dumps_dir,
            self.tmp_dir,
            self.gateway_dir,
            self.cloudflared_dir,
            self.secrets_dir,
            self.logs_dir,
            self.browser_profiles_dir,
        )

    def ensure_user_dirs(self) -> None:
        """Create every user-writable directory (idempotent)."""
        for directory in self.writable_dirs():
            directory.mkdir(parents=True, exist_ok=True)

    def __fspath__(self) -> str:
        """Allow passing AppPaths where a filesystem path is expected."""
        return str(self.user_data_dir)


def resolve_app_paths(user_data_dir: Path | None = None) -> AppPaths:
    """Build the complete :class:`AppPaths` snapshot."""
    root = Path(user_data_dir) if user_data_dir is not None else resolve_user_data_dir()
    return AppPaths(
        user_data_dir=root,
        data_dir=root / "data",
        accounts_dir=root / "accounts",
        dumps_dir=root / "dumps",
        tmp_dir=root / "tmp",
        gateway_dir=root / "gateway",
        cloudflared_dir=root / "cloudflared",
        secrets_dir=root / "secrets",
        logs_dir=root / "logs",
        browser_profiles_dir=root / "browser-profiles",
        repo_root=_source_repo_root(),
        waa_signer_exe=find_waa_signer(),
        cloudflared_exe=find_cloudflared(),
        aistudio_default_config=find_aistudio_default_config(),
        extension_dir=find_extension_dir(),
        icon_png=find_icon_png(),
        icon_ico=find_icon_ico(),
        gateway_source_dir=find_gateway_source_dir(),
        aistudio_src_dir=find_aistudio_src_dir(),
    )


# Convenience alias used by UI code.
resolve_paths = resolve_app_paths
