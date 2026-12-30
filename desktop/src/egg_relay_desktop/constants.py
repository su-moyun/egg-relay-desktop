"""Application-wide constants for the Egg Relay desktop backend.

Keep this module free of personal paths, machine-specific values and
hard-coded local proxy ports (the only port list here is the wizard
suggestion probe list in ``LOCAL_PROXY_PROBE_PORTS``).
"""

from __future__ import annotations

from typing import Final

APP_NAME: Final = "Egg Relay"
APP_SLUG: Final = "egg-relay"
APP_VERSION: Final = "0.11.45.15"

# In-app updater defaults (public GitHub Releases)
UPDATE_REPO: Final = "su-moyun/egg-relay-desktop"
UPDATE_PORTABLE_ASSET: Final = "EggRelay-win-x64-portable.zip"
UPDATE_INSTALLER_ASSET: Final = "EggRelay-Setup-win-x64.exe"
UPDATE_CHECKSUMS_ASSET: Final = "SHA256SUMS.txt"

# Data directory resolution
EGG_RELAY_DATA_DIR_ENV: Final = "EGG_RELAY_DATA_DIR"
PORTABLE_FLAG_NAME: Final = "portable.flag"
PORTABLE_DATA_DIR_NAME: Final = "EggRelayData"
WINDOWS_DATA_DIR_NAME: Final = "EggRelay"
MACOS_DATA_DIR_NAME: Final = "EggRelay"
LINUX_DATA_DIR_NAME: Final = "egg-relay"

# Local service defaults
DEFAULT_HOST: Final = "127.0.0.1"
DEFAULT_AI_PORT: Final = 8080
DEFAULT_GATEWAY_PORT: Final = 3001

# File names used by the desktop package
DESKTOP_SETTINGS_FILE_NAME: Final = "desktop_settings.json"
AISTUDIO_CONFIG_FILE_NAME: Final = "config.yaml"
GATEWAY_INFERENCE_KEY_NAME: Final = "egg-gateway-desktop"
UPSTREAM_API_KEY_PREFIX: Final = "sk-aistudio-"

# Worker names accepted by worker_entry / supervisor
WORKER_AISTUDIO: Final = "aistudio-api"
WORKER_GATEWAY: Final = "gateway"

# Cookie collection targets (mirrored from extension/edge-cookie-sync)
GOOGLE_COOKIE_URLS: Final[tuple[str, ...]] = (
    "https://aistudio.google.com/",
    "https://alkalimakersuite-pa.clients6.google.com/",
    "https://accounts.google.com/",
)

# Cookie filtering sets mirrored from
# extension/edge-cookie-sync/src/shared.js (DISCARDABLE_COOKIE_NAMES,
# ALLOWED_HOST_COOKIES, CORE_SESSION_COOKIES, ROTATING_COOKIE_NAMES,
# shouldKeepCookie). Keep them in sync when shared.js changes.
DISCARDABLE_COOKIE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "_ga",
        "_gid",
        "_gat",
        "_gcl_au",
        "1P_JAR",
        "DV",
        "AEC",
        "NID",
        "OSID",
        "__Secure-OSID",
        "__Host-GAPS",
        "ACCOUNT_CHOOSER",
    }
)

ALLOWED_HOST_COOKIES: Final[frozenset[str]] = frozenset(
    {
        "__Host-1PLSID",
        "__Host-3PLSID",
    }
)

CORE_SESSION_COOKIES: Final[tuple[str, ...]] = (
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "LSID",
    "__Host-1PLSID",
    "__Host-3PLSID",
)

ROTATING_COOKIE_NAMES: Final[tuple[str, ...]] = (
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "SIDCC",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
)

HOST_COOKIE_PREFIX: Final = "__Host-"

# Wizard-only suggestion probe list. These are never enabled by default;
# the desktop proxy module only probes them on explicit user request.
LOCAL_PROXY_PROBE_PORTS: Final[tuple[int, ...]] = (
    7890,
    7897,
    10808,
    10809,
    2080,
)


def should_keep_cookie(
    name: str,
    value: str,
    *,
    from_accounts_host: bool = False,
) -> bool:
    """Return whether a cookie should be kept, mirroring ``shouldKeepCookie``.

    Args:
        name: Cookie name.
        value: Cookie value.
        from_accounts_host: True when the cookie came from accounts.google.com.
    """
    clean_name = str(name or "").strip()
    clean_value = str(value or "").strip()
    if not clean_name or not clean_value:
        return False
    if clean_name in DISCARDABLE_COOKIE_NAMES:
        return False
    if clean_name.startswith("_ga_") or clean_name.startswith("_gcl_"):
        return False
    if clean_name.startswith(HOST_COOKIE_PREFIX) and (
        clean_name not in ALLOWED_HOST_COOKIES
    ):
        return False
    if from_accounts_host:
        return (
            clean_name == "LSID"
            or clean_name in ALLOWED_HOST_COOKIES
            or clean_name in CORE_SESSION_COOKIES
        )
    return True
