"""Unit tests for desktop settings, config seeding and worker environments."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from egg_relay_desktop import config_init, paths
from egg_relay_desktop.config_init import DesktopSettings
from egg_relay_desktop.paths import resolve_app_paths
from egg_relay_desktop.secrets_mgr import SecretsBundle

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_CONFIG = REPO_ROOT / "aistudio-api" / "defaults" / "config.yaml"


def _dummy_secrets() -> SecretsBundle:
    return SecretsBundle(
        web_password="web-secret",
        admin_password="admin-secret",
        upstream_api_key="sk-aistudio-unit-test-key",
        admin_secret="a" * 64,
        admin_portal_token="b" * 16,
    )


def test_desktop_settings_defaults_and_roundtrip(tmp_path):
    app_paths = resolve_app_paths(tmp_path / "root")
    defaults = config_init.load_desktop_settings(app_paths)
    assert defaults == DesktopSettings(
        proxy_mode="auto",
        proxy_url="",
        wizard_completed=False,
        start_page="hub",
        minimize_to_tray=True,
        cloudflared_protocol="auto",
    )

    custom = DesktopSettings(
        proxy_mode="custom",
        proxy_url="http://127.0.0.1:9999",
        wizard_completed=True,
        start_page="admin",
        minimize_to_tray=False,
        cloudflared_protocol="quic",
    )
    saved_path = config_init.save_desktop_settings(app_paths, custom)
    assert saved_path == app_paths.desktop_settings_file
    assert saved_path.is_file()
    loaded = config_init.load_desktop_settings(app_paths)
    assert loaded == custom
    raw = json.loads(saved_path.read_text(encoding="utf-8"))
    assert raw["proxy_mode"] == "custom"
    assert raw["proxy_url"] == "http://127.0.0.1:9999"
    assert raw["wizard_completed"] is True
    assert raw["start_page"] == "admin"
    assert raw["minimize_to_tray"] is False
    assert raw["cloudflared_protocol"] == "quic"
    assert raw["cloudflared_proxy_mode"] == "direct"
    if os.name != "nt":
        assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600


def test_desktop_settings_sanitizes_and_tolerates_corrupt_file(tmp_path):
    app_paths = resolve_app_paths(tmp_path / "root")
    app_paths.user_data_dir.mkdir(parents=True)
    app_paths.desktop_settings_file.write_text(
        json.dumps(
            {
                "proxy_mode": "nonsense",
                "start_page": "weird",
                "proxy_url": "  http://127.0.0.1:7890  ",
                "cloudflared_protocol": "weird",
            }
        ),
        encoding="utf-8",
    )
    loaded = config_init.load_desktop_settings(app_paths)
    assert loaded.proxy_mode == "auto"
    assert loaded.start_page == "hub"
    assert loaded.proxy_url == "http://127.0.0.1:7890"
    assert loaded.wizard_completed is False
    assert loaded.minimize_to_tray is True
    assert loaded.cloudflared_protocol == "auto"

    app_paths.desktop_settings_file.write_text(
        json.dumps({"cloudflared_protocol": " QUIC ", "cloudflared_proxy_mode": "inherit"}),
        encoding="utf-8",
    )
    loaded_norm = config_init.load_desktop_settings(app_paths)
    assert loaded_norm.cloudflared_protocol == "quic"
    assert loaded_norm.cloudflared_proxy_mode == "follow"

    app_paths.desktop_settings_file.write_text(
        json.dumps({"cloudflared_proxy_mode": "bogus"}),
        encoding="utf-8",
    )
    assert config_init.load_desktop_settings(app_paths).cloudflared_proxy_mode == "direct"

    app_paths.desktop_settings_file.write_text("{not-json", encoding="utf-8")
    assert config_init.load_desktop_settings(app_paths).proxy_mode == "auto"


def test_ensure_aistudio_config_first_copy_and_idempotent(tmp_path):
    config_file = tmp_path / "data" / "config.yaml"
    key = "sk-aistudio-test-key-123"

    result = config_init.ensure_aistudio_config(config_file, TEMPLATE_CONFIG, key)
    assert result == config_file
    assert config_file.is_file()
    first_text = config_file.read_text(encoding="utf-8")
    parsed = yaml.safe_load(first_text)
    assert isinstance(parsed, dict)
    # Template sections preserved
    assert "logging" in parsed
    assert "tier_quotas" in parsed
    matches = [
        item
        for item in parsed["api_keys"]
        if item.get("name") == "egg-gateway-desktop"
    ]
    assert len(matches) == 1
    assert matches[0]["key"] == key
    assert matches[0]["created_at"]
    if os.name != "nt":
        assert stat.S_IMODE(config_file.stat().st_mode) == 0o600

    config_init.ensure_aistudio_config(config_file, TEMPLATE_CONFIG, key)
    second_text = config_file.read_text(encoding="utf-8")
    assert second_text == first_text
    parsed_second = yaml.safe_load(second_text)
    assert len(parsed_second["api_keys"]) == 1


def test_ensure_aistudio_config_preserves_existing_keys_and_updates(tmp_path):
    config_file = tmp_path / "config.yaml"
    existing = {
        "api_keys": [
            "sk-plain-string",
            {"name": "friend", "key": "sk-friend", "created_at": "2025-01-01"},
            {
                "name": "egg-gateway-desktop",
                "key": "sk-old-gateway",
                "created_at": "2024-05-05 00:00:00",
            },
        ],
        "logging": {"level": "DEBUG"},
    }
    config_file.write_text(
        yaml.safe_dump(existing, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    new_key = "sk-aistudio-new-key"
    config_init.ensure_aistudio_config(config_file, None, new_key)
    parsed = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    entries = parsed["api_keys"]
    assert parsed["logging"] == {"level": "DEBUG"}
    assert [item["name"] for item in entries] == [
        "API Key",
        "friend",
        "egg-gateway-desktop",
    ]
    gateway_entries = [
        item for item in entries if item["name"] == "egg-gateway-desktop"
    ]
    assert len(gateway_entries) == 1
    assert gateway_entries[0]["key"] == new_key
    assert gateway_entries[0]["created_at"] == "2024-05-05 00:00:00"

    # Calling again with the same key leaves file untouched
    text_before = config_file.read_text(encoding="utf-8")
    config_init.ensure_aistudio_config(config_file, None, new_key)
    assert config_file.read_text(encoding="utf-8") == text_before


def test_ensure_aistudio_config_creates_minimal_when_template_missing(tmp_path):
    config_file = tmp_path / "data" / "config.yaml"
    config_init.ensure_aistudio_config(config_file, tmp_path / "missing.yaml", "sk-k")
    parsed = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert parsed["api_keys"][0]["name"] == "egg-gateway-desktop"
    assert parsed["api_keys"][0]["key"] == "sk-k"

    with pytest.raises(ValueError):
        config_init.ensure_aistudio_config(config_file, None, "   ")


def test_build_aistudio_env_direct_clears_proxy_vars(tmp_path):
    app_paths = resolve_app_paths(tmp_path / "root")
    secrets_bundle = _dummy_secrets()
    base_env = {
        "PATH": "/usr/bin",
        "HTTP_PROXY": "http://127.0.0.1:1234",
        "HTTPS_PROXY": "http://127.0.0.1:1234",
        "ALL_PROXY": "socks5://127.0.0.1:1234",
        "http_proxy": "http://127.0.0.1:1234",
        "https_proxy": "http://127.0.0.1:1234",
        "all_proxy": "socks5://127.0.0.1:1234",
    }
    env = config_init.build_aistudio_env(
        app_paths, secrets_bundle, 18080, "direct", base_env=base_env
    )
    assert env["PATH"] == "/usr/bin"
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        assert key not in env
    assert env["AISTUDIO_PROXY"] == "direct"
    expected = {
        "AISTUDIO_HOST": "127.0.0.1",
        "AISTUDIO_PORT": "18080",
        "AISTUDIO_DATA_DIR": str(app_paths.data_dir),
        "AISTUDIO_ACCOUNTS_DIR": str(app_paths.accounts_dir),
        "AISTUDIO_CONFIG_FILE": str(app_paths.aistudio_config_file),
        "AISTUDIO_TOOL_SIGNATURES_FILE": str(
            app_paths.data_dir / "tool_signatures.json"
        ),
        "AISTUDIO_REQUEST_LOG_FILE": str(app_paths.data_dir / "requests.json"),
        "AISTUDIO_RESPONSE_CACHE_FILE": str(
            app_paths.data_dir / "response_cache.json"
        ),
        "AISTUDIO_STATS_FILE": str(app_paths.data_dir / "stats.json"),
        "AISTUDIO_ROTATOR_STATE_FILE": str(
            app_paths.data_dir / "rotator_state.json"
        ),
        "AISTUDIO_TMP_DIR": str(app_paths.tmp_dir),
        "AISTUDIO_DUMP_DIR": str(app_paths.dumps_dir),
        "AISTUDIO_WEB_PASSWORD": secrets_bundle.web_password,
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "EGG_RELAY_DESKTOP": "1",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for key, value in expected.items():
        assert env[key] == value
    if app_paths.waa_signer_exe is not None:
        assert env["AISTUDIO_WAA_SIGNER_BIN"] == str(app_paths.waa_signer_exe)


def test_build_aistudio_env_custom_and_auto_proxy(tmp_path):
    app_paths = resolve_app_paths(tmp_path / "root")
    secrets_bundle = _dummy_secrets()
    env = config_init.build_aistudio_env(
        app_paths,
        secrets_bundle,
        8080,
        "127.0.0.1:7897",
        base_env={"HTTP_PROXY": "http://bad:1"},
    )
    assert env["AISTUDIO_PROXY"] == "http://127.0.0.1:7897"
    assert "HTTP_PROXY" not in env

    env_none = config_init.build_aistudio_env(
        app_paths, secrets_bundle, 8080, None, base_env={"HTTPS_PROXY": "http://bad:1"}
    )
    assert env_none["AISTUDIO_PROXY"] == "direct"
    assert "HTTPS_PROXY" not in env_none

    with pytest.raises(ValueError):
        config_init.build_aistudio_env(
            app_paths, secrets_bundle, 8080, "ftp://127.0.0.1:21"
        )


def test_build_gateway_env_paths_and_cleared_proxy(tmp_path):
    app_paths = resolve_app_paths(tmp_path / "root")
    secrets_bundle = _dummy_secrets()
    base_env = {
        "PATH": "/usr/bin",
        "HTTP_PROXY": "http://127.0.0.1:1234",
        "HTTPS_PROXY": "http://127.0.0.1:1234",
        "ALL_PROXY": "socks5://127.0.0.1:1234",
        "http_proxy": "http://127.0.0.1:1234",
        "https_proxy": "http://127.0.0.1:1234",
        "all_proxy": "socks5://127.0.0.1:1234",
    }
    env = config_init.build_gateway_env(
        app_paths, secrets_bundle, 19090, 13001, base_env=base_env
    )
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        assert key not in env
    expected = {
        "GATEWAY_HOST": "127.0.0.1",
        "GATEWAY_PORT": "13001",
        "GATEWAY_UPSTREAM": "http://127.0.0.1:19090",
        "GATEWAY_UPSTREAM_API_KEY": secrets_bundle.upstream_api_key,
        "GATEWAY_UPSTREAM_ADMIN_PASSWORD": secrets_bundle.web_password,
        "GATEWAY_ADMIN_PASSWORD": secrets_bundle.admin_password,
        "GATEWAY_ADMIN_SECRET": secrets_bundle.admin_secret,
        "GATEWAY_ADMIN_PORTAL_TOKEN": secrets_bundle.admin_portal_token,
        "GATEWAY_QUICK_ALLOW_ADMIN": "0",
        "GATEWAY_LOGS_DIR": str(app_paths.logs_dir),
        "GATEWAY_CACHE_FILE": str(
            app_paths.gateway_dir / "cache" / "responses.json"
        ),
        "GATEWAY_TOKENS_FILE": str(app_paths.gateway_dir / "tokens.json"),
        "GATEWAY_QUOTA_FILE": str(app_paths.gateway_dir / "quotas.json"),
        "GATEWAY_LOG_FILE": str(app_paths.gateway_dir / "logs.json"),
        "GATEWAY_SLUG_FILE": str(app_paths.gateway_dir / "current-slug.txt"),
        "GATEWAY_QUICK_URL_FILE": str(
            app_paths.cloudflared_dir / "current-url.txt"
        ),
        "GATEWAY_QUICK_LOG_FILE": str(
            app_paths.cloudflared_dir / "quick-gw.log"
        ),
        "GATEWAY_NAMED_LOG_FILE": str(
            app_paths.cloudflared_dir / "named-gw.log"
        ),
        "GATEWAY_CLOUDFLARED_PROTOCOL": "auto",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "EGG_RELAY_DESKTOP": "1",
        "PYTHONUTF8": "1",
    }
    for key, value in expected.items():
        assert env[key] == value
    assert "GATEWAY_CLOUDFLARED_EXE" in env
    assert env["GATEWAY_CLOUDFLARED_EXE"]
    assert "GATEWAY_CLOUDFLARED_PROXY" not in env

    env_quic = config_init.build_gateway_env(
        app_paths,
        secrets_bundle,
        19090,
        13001,
        base_env=base_env,
        cloudflared_protocol="QUIC",
        cloudflared_proxy="http://127.0.0.1:7897",
    )
    assert env_quic["GATEWAY_CLOUDFLARED_PROTOCOL"] == "quic"
    assert env_quic["GATEWAY_CLOUDFLARED_PROXY"] == "http://127.0.0.1:7897"
    env_invalid = config_init.build_gateway_env(
        app_paths,
        secrets_bundle,
        19090,
        13001,
        cloudflared_protocol="bogus",
        cloudflared_proxy="direct",
    )
    assert env_invalid["GATEWAY_CLOUDFLARED_PROTOCOL"] == "auto"
    assert "GATEWAY_CLOUDFLARED_PROXY" not in env_invalid
    # Ensure all generated state paths stay under the temp data root.
    for key in (
        "GATEWAY_CACHE_FILE",
        "GATEWAY_TOKENS_FILE",
        "GATEWAY_QUOTA_FILE",
        "GATEWAY_LOG_FILE",
        "GATEWAY_SLUG_FILE",
        "GATEWAY_QUICK_URL_FILE",
        "GATEWAY_QUICK_LOG_FILE",
        "GATEWAY_NAMED_LOG_FILE",
        "GATEWAY_NEWAPI_DB",
    ):
        assert Path(env[key]).is_relative_to(app_paths.user_data_dir)


def test_build_worker_base_env_strips_inherited_app_vars(monkeypatch):
    monkeypatch.setenv("AISTUDIO_PROXY", "http://127.0.0.1:1111")
    monkeypatch.setenv("GATEWAY_PORT", "9999")
    monkeypatch.setenv("EGG_RELAY_DATA_DIR", "/tmp/whatever")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:2222")
    monkeypatch.setenv("KEEP_ME", "yes")
    env = config_init.build_worker_base_env()
    assert env.get("KEEP_ME") == "yes"
    assert "AISTUDIO_PROXY" not in env
    assert "GATEWAY_PORT" not in env
    assert "EGG_RELAY_DATA_DIR" not in env
    assert "HTTP_PROXY" not in env


def test_desktop_settings_appearance_sanitizes_and_roundtrips(tmp_path):
    app_paths = resolve_app_paths(tmp_path / "theme-root")
    settings = DesktopSettings(
        appearance={
            "mode": "DARK",
            "brandColor": "#7c3aed",
            "bgMode": "gradient",
            "bgColor": "#0f172a",
            "bgGradientEnd": "#1e1b4b",
            "bgGradientAngle": 180,
            "bgImage": "javascript:alert(1)",
            "bgOverlay": 2.5,
            "cardOpacity": 0.2,
            "cardBlur": 99,
            "textColor": "not-a-hex",
        }
    ).normalized()
    assert settings.appearance["mode"] == "dark"
    assert settings.appearance["brandColor"] == "#7c3aed"
    assert settings.appearance["bgMode"] == "gradient"
    assert settings.appearance["bgOverlay"] == 0.85
    assert settings.appearance["cardOpacity"] == 0.4
    assert settings.appearance["cardBlur"] == 24
    assert "bgImage" not in settings.appearance
    assert "textColor" not in settings.appearance

    config_init.save_desktop_settings(app_paths, settings)
    loaded = config_init.load_desktop_settings(app_paths)
    assert loaded.appearance == settings.appearance
