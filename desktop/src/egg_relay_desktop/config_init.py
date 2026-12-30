"""Desktop settings persistence, aistudio config seeding and worker envs."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

import yaml

from .constants import (
    DEFAULT_HOST,
    GATEWAY_INFERENCE_KEY_NAME,
)
from .paths import AppPaths
from .proxy import normalize_proxy_url
from .secrets_mgr import SecretsBundle, write_private_text

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)
_DIRECT_PROXY_TOKENS = frozenset({"", "direct", "none", "off"})
_VALID_PROXY_MODES = frozenset({"auto", "custom", "direct"})
_VALID_START_PAGES = frozenset({"hub", "admin"})
CLOUDFLARED_PROTOCOLS = ("auto", "quic", "http2")
_VALID_CLOUDFLARED_PROTOCOLS = frozenset(CLOUDFLARED_PROTOCOLS)
CLOUDFLARED_PROXY_MODES = ("direct", "follow")
_VALID_CLOUDFLARED_PROXY_MODES = frozenset(CLOUDFLARED_PROXY_MODES)

WEBVIEW_PROACTIVE_REFRESH_MIN = 10
WEBVIEW_PROACTIVE_REFRESH_MAX = 720
WEBVIEW_PROACTIVE_REFRESH_DEFAULT = 25

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?$")
_VALID_APPEARANCE_MODES = frozenset({"light", "dark"})
_VALID_BG_MODES = frozenset({"default", "solid", "gradient", "image"})

_NO_PROXY_VALUE = "127.0.0.1,localhost,::1"


def normalize_webview_proactive_refresh_minutes(value: Any) -> int:
    """Normalize proactive refresh period into [10, 720] minutes (default 25)."""
    if isinstance(value, bool) or value is None:
        return WEBVIEW_PROACTIVE_REFRESH_DEFAULT
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return WEBVIEW_PROACTIVE_REFRESH_DEFAULT
        try:
            parsed = int(text)
        except ValueError:
            return WEBVIEW_PROACTIVE_REFRESH_DEFAULT
    else:
        return WEBVIEW_PROACTIVE_REFRESH_DEFAULT
    return max(
        WEBVIEW_PROACTIVE_REFRESH_MIN,
        min(WEBVIEW_PROACTIVE_REFRESH_MAX, parsed),
    )


def normalize_cloudflared_protocol(value: Any) -> str:
    """Return a valid cloudflared protocol value, falling back to ``auto``."""
    text = str(value or "").strip().lower()
    if text in _VALID_CLOUDFLARED_PROTOCOLS:
        return text
    return "auto"


def normalize_cloudflared_proxy_mode(value: Any) -> str:
    """Return a valid cloudflared proxy mode, falling back to ``direct``."""
    text = str(value or "").strip().lower()
    if text in ("follow", "proxy", "desktop", "inherit", "system"):
        return "follow"
    if text in _VALID_CLOUDFLARED_PROXY_MODES:
        return text
    return "direct"


def _sanitize_hex_color(value: Any) -> str:
    text = str(value or "").strip()
    return text if _HEX_COLOR_RE.fullmatch(text) else ""


def _sanitize_bg_image(value: Any) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 2_000_000:
        return ""
    if any(ch in text for ch in ("<", ">", '"', "'", "\r", "\n")):
        return ""
    lower = text.lower()
    if lower.startswith(("https://", "http://", "data:image/")):
        return text
    return ""


def normalize_appearance(value: Any) -> dict[str, Any]:
    """Sanitize theme/appearance config shared between Hub and gateway ``/admin``."""
    data: Any = value
    if isinstance(data, str):
        raw = data.strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            return {}
    if not isinstance(data, Mapping) or not data:
        return {}

    cleaned: dict[str, Any] = {}
    mode = str(data.get("mode") or "").strip().lower()
    if mode in _VALID_APPEARANCE_MODES:
        cleaned["mode"] = mode
    brand = _sanitize_hex_color(data.get("brandColor"))
    if brand:
        cleaned["brandColor"] = brand
    bg_mode = str(data.get("bgMode") or "").strip().lower()
    if bg_mode in _VALID_BG_MODES:
        cleaned["bgMode"] = bg_mode
    for color_key in ("bgColor", "bgGradientEnd", "textColor"):
        color_val = _sanitize_hex_color(data.get(color_key))
        if color_val:
            cleaned[color_key] = color_val
    if "bgGradientAngle" in data and data.get("bgGradientAngle") is not None:
        try:
            cleaned["bgGradientAngle"] = max(0, min(360, int(float(data["bgGradientAngle"]))))
        except (TypeError, ValueError):
            pass
    if "bgImage" in data:
        img = _sanitize_bg_image(data.get("bgImage"))
        if img:
            cleaned["bgImage"] = img
    if "bgOverlay" in data and data.get("bgOverlay") is not None:
        try:
            cleaned["bgOverlay"] = round(max(0.0, min(0.85, float(data["bgOverlay"]))), 3)
        except (TypeError, ValueError):
            pass
    if "cardOpacity" in data and data.get("cardOpacity") is not None:
        try:
            cleaned["cardOpacity"] = round(max(0.4, min(1.0, float(data["cardOpacity"]))), 3)
        except (TypeError, ValueError):
            pass
    if "cardBlur" in data and data.get("cardBlur") is not None:
        try:
            cleaned["cardBlur"] = max(0, min(24, int(round(float(data["cardBlur"])))))
        except (TypeError, ValueError):
            pass
    if data.get("pending_admin_sync"):
        cleaned["pending_admin_sync"] = True
    return cleaned


@dataclass
class DesktopSettings:
    """Persisted user settings for ``<user_data>/desktop_settings.json``."""

    proxy_mode: str = "auto"
    proxy_url: str = ""
    wizard_completed: bool = False
    start_page: str = "hub"
    minimize_to_tray: bool = True
    cloudflared_protocol: str = "auto"
    cloudflared_proxy_mode: str = "direct"
    skipped_update_version: str = ""
    appearance: dict[str, Any] = field(default_factory=dict)
    webview_keepalive_enabled: bool = True
    webview_proactive_refresh_minutes: int = WEBVIEW_PROACTIVE_REFRESH_DEFAULT

    def normalized(self) -> DesktopSettings:
        """Return a copy with out-of-range enum values reset to defaults."""
        mode = self.proxy_mode if self.proxy_mode in _VALID_PROXY_MODES else "auto"
        page = self.start_page if self.start_page in _VALID_START_PAGES else "hub"
        protocol = normalize_cloudflared_protocol(self.cloudflared_protocol)
        cf_proxy_mode = normalize_cloudflared_proxy_mode(self.cloudflared_proxy_mode)
        proactive_minutes = normalize_webview_proactive_refresh_minutes(
            self.webview_proactive_refresh_minutes
        )
        return DesktopSettings(
            proxy_mode=mode,
            proxy_url=str(self.proxy_url or "").strip(),
            wizard_completed=bool(self.wizard_completed),
            start_page=page,
            minimize_to_tray=bool(self.minimize_to_tray),
            cloudflared_protocol=protocol,
            cloudflared_proxy_mode=cf_proxy_mode,
            skipped_update_version=str(self.skipped_update_version or "").strip(),
            appearance=normalize_appearance(self.appearance),
            webview_keepalive_enabled=bool(self.webview_keepalive_enabled),
            webview_proactive_refresh_minutes=proactive_minutes,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-friendly mapping."""
        normalized = self.normalized()
        payload: dict[str, Any] = {
            "proxy_mode": normalized.proxy_mode,
            "proxy_url": normalized.proxy_url,
            "wizard_completed": normalized.wizard_completed,
            "start_page": normalized.start_page,
            "minimize_to_tray": normalized.minimize_to_tray,
            "cloudflared_protocol": normalized.cloudflared_protocol,
            "cloudflared_proxy_mode": normalized.cloudflared_proxy_mode,
            "skipped_update_version": normalized.skipped_update_version,
            "webview_keepalive_enabled": normalized.webview_keepalive_enabled,
            "webview_proactive_refresh_minutes": normalized.webview_proactive_refresh_minutes,
        }
        if normalized.appearance:
            payload["appearance"] = dict(normalized.appearance)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> DesktopSettings:
        """Build sanitized settings from a decoded JSON mapping."""
        if not isinstance(data, Mapping):
            return cls()
        defaults = cls()
        raw_keepalive = data.get("webview_keepalive_enabled")
        keepalive_enabled = (
            defaults.webview_keepalive_enabled
            if raw_keepalive is None
            else bool(raw_keepalive)
        )
        return cls(
            proxy_mode=str(data.get("proxy_mode", defaults.proxy_mode)),
            proxy_url=str(data.get("proxy_url", defaults.proxy_url) or ""),
            wizard_completed=bool(
                data.get("wizard_completed", defaults.wizard_completed)
            ),
            start_page=str(data.get("start_page", defaults.start_page)),
            minimize_to_tray=bool(
                data.get("minimize_to_tray", defaults.minimize_to_tray)
            ),
            cloudflared_protocol=normalize_cloudflared_protocol(
                data.get("cloudflared_protocol", defaults.cloudflared_protocol)
            ),
            cloudflared_proxy_mode=normalize_cloudflared_proxy_mode(
                data.get("cloudflared_proxy_mode", defaults.cloudflared_proxy_mode)
            ),
            skipped_update_version=str(
                data.get("skipped_update_version", defaults.skipped_update_version)
                or ""
            ).strip(),
            appearance=normalize_appearance(data.get("appearance")),
            webview_keepalive_enabled=keepalive_enabled,
            webview_proactive_refresh_minutes=normalize_webview_proactive_refresh_minutes(
                data.get(
                    "webview_proactive_refresh_minutes",
                    defaults.webview_proactive_refresh_minutes,
                )
            ),
        ).normalized()


def load_desktop_settings(paths: AppPaths) -> DesktopSettings:
    """Read desktop settings, falling back to defaults when absent/corrupt."""
    settings_path = paths.desktop_settings_file
    try:
        if settings_path.is_file():
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
            return DesktopSettings.from_dict(raw)
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    return DesktopSettings()


def save_desktop_settings(paths: AppPaths, settings: DesktopSettings) -> Path:
    """Atomically persist desktop settings and return the written path."""
    settings_path = paths.desktop_settings_file
    payload = json.dumps(
        settings.normalized().to_dict(), ensure_ascii=False, indent=2
    )
    return write_private_text(settings_path, payload)


def _normalize_api_key_entries(raw_keys: Any) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    if isinstance(raw_keys, list):
        for item in raw_keys:
            if isinstance(item, dict):
                key = str(item.get("key") or "").strip()
                if not key:
                    continue
                entries.append(
                    {
                        "name": str(item.get("name") or "API Key").strip()
                        or "API Key",
                        "key": key,
                        "created_at": str(item.get("created_at") or ""),
                    }
                )
            elif isinstance(item, str) and item.strip():
                entries.append(
                    {"name": "API Key", "key": item.strip(), "created_at": ""}
                )
    elif isinstance(raw_keys, str):
        for line in raw_keys.splitlines():
            for part in line.split(","):
                clean = part.strip()
                if clean:
                    entries.append(
                        {"name": "API Key", "key": clean, "created_at": ""}
                    )
    return entries


def ensure_aistudio_config(
    config_file: Path | str,
    template_file: Path | str | None,
    upstream_api_key: str,
) -> Path:
    """Ensure aistudio-api config exists and carries the gateway inference key.

    Copies ``defaults/config.yaml`` on first run, then idempotently upserts an
    ``api_keys`` entry named ``egg-gateway-desktop`` whose key equals
    ``upstream_api_key``. Writes atomically with private permissions.
    """
    config_path = Path(config_file)
    key_clean = str(upstream_api_key or "").strip()
    if not key_clean:
        raise ValueError("upstream_api_key 不能为空")

    template_path = Path(template_file) if template_file is not None else None
    if config_path.is_file():
        source_text = config_path.read_text(encoding="utf-8")
    elif template_path is not None and template_path.is_file():
        source_text = template_path.read_text(encoding="utf-8")
    else:
        source_text = "api_keys: []\n"

    try:
        parsed = yaml.safe_load(source_text) or {}
    except yaml.YAMLError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}

    entries = _normalize_api_key_entries(parsed.get("api_keys"))
    existing_named = [
        item for item in entries if item.get("name") == GATEWAY_INFERENCE_KEY_NAME
    ]
    created_at = ""
    if existing_named and existing_named[0].get("created_at"):
        created_at = existing_named[0]["created_at"]
    if not created_at:
        created_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")

    kept_entries = [
        item
        for item in entries
        if item.get("name") != GATEWAY_INFERENCE_KEY_NAME
        and item.get("key") != key_clean
    ]
    kept_entries.append(
        {
            "name": GATEWAY_INFERENCE_KEY_NAME,
            "key": key_clean,
            "created_at": created_at,
        }
    )
    parsed["api_keys"] = kept_entries
    serialized = yaml.safe_dump(
        parsed,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=4096,
    )

    previous_text: str | None = None
    if config_path.is_file():
        try:
            previous_text = config_path.read_text(encoding="utf-8")
        except OSError:
            previous_text = None
    if previous_text != serialized:
        write_private_text(config_path, serialized)
    return config_path


def _resolve_proxy_for_aistudio(proxy_url: str | None) -> str:
    """Map a proxy setting to ``AISTUDIO_PROXY`` (URL or ``direct``)."""
    if proxy_url is None:
        return "direct"
    text = str(proxy_url).strip()
    if text.lower() in _DIRECT_PROXY_TOKENS:
        return "direct"
    normalized = normalize_proxy_url(text)
    return normalized or "direct"


def _base_env_dict(base_env: Mapping[str, str] | None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    for key in _PROXY_ENV_KEYS:
        env.pop(key, None)
    return env


def build_worker_base_env() -> dict[str, str]:
    """Copy the current environment without inherited app-specific overrides."""
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("AISTUDIO_") or key.startswith("GATEWAY_"):
            env.pop(key, None)
        elif key == "EGG_RELAY_DATA_DIR":
            env.pop(key, None)
    for key in _PROXY_ENV_KEYS:
        env.pop(key, None)
    return env


def build_aistudio_env(
    paths: AppPaths,
    secrets_bundle: SecretsBundle,
    port: int,
    proxy_url: str | None,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the isolated environment for the ``aistudio-api`` worker.

    All runtime state paths point into ``paths``. Ambient proxy variables are
    always stripped; direct mode explicitly sets ``AISTUDIO_PROXY=direct`` so
    ``discover_proxy_url()`` never probes local ports or system proxy env vars.
    """
    env = _base_env_dict(base_env)
    env.pop("AISTUDIO_PROXY", None)
    proxy_value = _resolve_proxy_for_aistudio(proxy_url)
    env.update(
        {
            "AISTUDIO_HOST": DEFAULT_HOST,
            "AISTUDIO_PORT": str(int(port)),
            "AISTUDIO_DATA_DIR": str(paths.data_dir),
            "AISTUDIO_ACCOUNTS_DIR": str(paths.accounts_dir),
            "AISTUDIO_CONFIG_FILE": str(paths.aistudio_config_file),
            "AISTUDIO_STATS_FILE": str(paths.data_dir / "stats.json"),
            "AISTUDIO_ROTATOR_STATE_FILE": str(
                paths.data_dir / "rotator_state.json"
            ),
            "AISTUDIO_TOOL_SIGNATURES_FILE": str(
                paths.data_dir / "tool_signatures.json"
            ),
            "AISTUDIO_REQUEST_LOG_FILE": str(paths.data_dir / "requests.json"),
            "AISTUDIO_RESPONSE_CACHE_FILE": str(
                paths.data_dir / "response_cache.json"
            ),
            "AISTUDIO_TMP_DIR": str(paths.tmp_dir),
            "AISTUDIO_DUMP_DIR": str(paths.dumps_dir),
            "AISTUDIO_WEB_PASSWORD": secrets_bundle.web_password,
            "AISTUDIO_WAA_SIGNER_BIN": (
                str(paths.waa_signer_exe) if paths.waa_signer_exe is not None else ""
            ),
            "AISTUDIO_PROXY": proxy_value,
            "NO_PROXY": _NO_PROXY_VALUE,
            "EGG_RELAY_DESKTOP": "1",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


def build_gateway_env(
    paths: AppPaths,
    secrets_bundle: SecretsBundle,
    ai_port: int,
    gw_port: int,
    *,
    base_env: Mapping[str, str] | None = None,
    cloudflared_protocol: str = "auto",
    cloudflared_proxy: str = "",
) -> dict[str, str]:
    """Build the isolated environment for the ``gateway`` worker.

    Ambient proxy variables are stripped so the gateway never routes upstream
    requests through a proxy; ``cloudflared`` only uses a proxy when
    ``GATEWAY_CLOUDFLARED_PROXY`` is explicitly enabled.
    """
    env = _base_env_dict(base_env)
    env.pop("AISTUDIO_PROXY", None)
    cloudflared = (
        str(paths.cloudflared_exe)
        if paths.cloudflared_exe is not None
        else "cloudflared"
    )
    env.update(
        {
            "GATEWAY_HOST": DEFAULT_HOST,
            "GATEWAY_PORT": str(int(gw_port)),
            "GATEWAY_UPSTREAM": f"http://127.0.0.1:{int(ai_port)}",
            "GATEWAY_UPSTREAM_API_KEY": secrets_bundle.upstream_api_key,
            "GATEWAY_UPSTREAM_ADMIN_PASSWORD": secrets_bundle.web_password,
            "GATEWAY_ADMIN_PASSWORD": secrets_bundle.admin_password,
            "GATEWAY_ADMIN_SECRET": secrets_bundle.admin_secret,
            "GATEWAY_ADMIN_PORTAL_TOKEN": secrets_bundle.admin_portal_token,
            "GATEWAY_QUICK_ALLOW_ADMIN": "0",
            "GATEWAY_LOGS_DIR": str(paths.logs_dir),
            "GATEWAY_CACHE_FILE": str(paths.gateway_dir / "cache" / "responses.json"),
            "GATEWAY_TOKENS_FILE": str(paths.gateway_dir / "tokens.json"),
            "GATEWAY_QUOTA_FILE": str(paths.gateway_dir / "quotas.json"),
            "GATEWAY_LOG_FILE": str(paths.gateway_dir / "logs.json"),
            "GATEWAY_SLUG_FILE": str(paths.gateway_dir / "current-slug.txt"),
            "GATEWAY_QUICK_URL_FILE": str(paths.cloudflared_dir / "current-url.txt"),
            "GATEWAY_QUICK_LOG_FILE": str(paths.cloudflared_dir / "quick-gw.log"),
            "GATEWAY_NAMED_LOG_FILE": str(paths.cloudflared_dir / "named-gw.log"),
            "GATEWAY_NEWAPI_DB": str(paths.gateway_dir / "new-api.db"),
            "GATEWAY_CLOUDFLARED_EXE": cloudflared,
            "GATEWAY_CLOUDFLARED_PROTOCOL": normalize_cloudflared_protocol(
                cloudflared_protocol
            ),
            "NO_PROXY": _NO_PROXY_VALUE,
            "EGG_RELAY_DESKTOP": "1",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    cf_proxy = str(cloudflared_proxy or "").strip()
    if cf_proxy and cf_proxy.lower() not in _DIRECT_PROXY_TOKENS:
        env["GATEWAY_CLOUDFLARED_PROXY"] = cf_proxy
    return env
