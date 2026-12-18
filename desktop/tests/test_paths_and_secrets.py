"""Unit tests for paths, constants cookie parity, secrets and process guard."""

from __future__ import annotations

import logging
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from egg_relay_desktop import constants, paths, secrets_mgr
from egg_relay_desktop.process_guard import ProcessGuard

REPO_ROOT = Path(__file__).resolve().parents[2]


def _extract_js_set(text: str, name: str) -> set[str]:
    match = re.search(
        rf"export const {name} = new Set\(\[(.*?)\]\);",
        text,
        re.DOTALL,
    )
    assert match, f"missing {name} in shared.js"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


def _extract_js_array(text: str, name: str) -> tuple[str, ...]:
    match = re.search(
        rf"export const {name} = \[(.*?)\];",
        text,
        re.DOTALL,
    )
    assert match, f"missing {name} in shared.js"
    return tuple(re.findall(r'"([^"]+)"', match.group(1)))


def test_cookie_filter_matches_extension_shared_js():
    shared_js = REPO_ROOT / "extension" / "edge-cookie-sync" / "src" / "shared.js"
    text = shared_js.read_text(encoding="utf-8")
    assert _extract_js_set(text, "DISCARDABLE_COOKIE_NAMES") == set(
        constants.DISCARDABLE_COOKIE_NAMES
    )
    assert _extract_js_set(text, "ALLOWED_HOST_COOKIES") == set(
        constants.ALLOWED_HOST_COOKIES
    )
    assert _extract_js_array(text, "CORE_SESSION_COOKIES") == (
        constants.CORE_SESSION_COOKIES
    )
    assert _extract_js_array(text, "ROTATING_COOKIE_NAMES") == (
        constants.ROTATING_COOKIE_NAMES
    )


def test_google_cookie_urls_and_should_keep_cookie():
    assert constants.GOOGLE_COOKIE_URLS == (
        "https://aistudio.google.com/",
        "https://alkalimakersuite-pa.clients6.google.com/",
        "https://accounts.google.com/",
    )
    assert not constants.should_keep_cookie("", "x")
    assert not constants.should_keep_cookie("SID", "  ")
    assert not constants.should_keep_cookie("NID", "value")
    assert not constants.should_keep_cookie("_ga_XYZ", "value")
    assert not constants.should_keep_cookie("_gcl_AW", "value")
    assert not constants.should_keep_cookie("__Host-GAPS", "value")
    assert constants.should_keep_cookie("__Host-1PLSID", "value")
    assert constants.should_keep_cookie("__Secure-1PSID", "value")
    assert constants.should_keep_cookie("CUSTOM", "value")
    # From accounts.google.com only LSID / whitelisted __Host- / core cookies kept
    assert constants.should_keep_cookie("LSID", "value", from_accounts_host=True)
    assert constants.should_keep_cookie(
        "__Host-3PLSID", "value", from_accounts_host=True
    )
    assert constants.should_keep_cookie(
        "__Secure-1PSID", "value", from_accounts_host=True
    )
    assert not constants.should_keep_cookie(
        "CUSTOM", "value", from_accounts_host=True
    )
    assert not constants.should_keep_cookie("NID", "value", from_accounts_host=True)


def test_resolve_user_data_dir_prefers_env(monkeypatch, tmp_path):
    target = tmp_path / "custom-data"
    monkeypatch.setenv(constants.EGG_RELAY_DATA_DIR_ENV, str(target))
    assert paths.resolve_user_data_dir(tmp_path / "exe") == target


def test_resolve_user_data_dir_portable_flag(monkeypatch, tmp_path):
    monkeypatch.delenv(constants.EGG_RELAY_DATA_DIR_ENV, raising=False)
    base = tmp_path / "portable"
    base.mkdir()
    (base / constants.PORTABLE_FLAG_NAME).write_text("", encoding="utf-8")
    result = paths.resolve_user_data_dir(base)
    assert result == base / constants.PORTABLE_DATA_DIR_NAME


def test_resolve_user_data_dir_platform_branches(monkeypatch, tmp_path):
    monkeypatch.delenv(constants.EGG_RELAY_DATA_DIR_ENV, raising=False)
    exe_dir = tmp_path / "no-portable"
    exe_dir.mkdir()

    monkeypatch.setattr(sys, "platform", "win32")
    local = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert paths.resolve_user_data_dir(exe_dir) == local / "EggRelay"

    monkeypatch.setattr(sys, "platform", "darwin")
    home = tmp_path / "mac-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert (
        paths.resolve_user_data_dir(exe_dir)
        == home / "Library" / "Application Support" / "EggRelay"
    )

    monkeypatch.setattr(sys, "platform", "linux")
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
    assert paths.resolve_user_data_dir(exe_dir) == xdg / "egg-relay"
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert (
        paths.resolve_user_data_dir(exe_dir)
        == home / ".local" / "share" / "egg-relay"
    )


def test_resolve_app_paths_layout_and_dirs(monkeypatch, tmp_path):
    root = tmp_path / "egg-root"
    monkeypatch.setenv(constants.EGG_RELAY_DATA_DIR_ENV, str(root))
    app_paths = paths.resolve_app_paths()
    assert app_paths.user_data_dir == root
    assert app_paths.data_dir == root / "data"
    assert app_paths.accounts_dir == root / "accounts"
    assert app_paths.dumps_dir == root / "dumps"
    assert app_paths.tmp_dir == root / "tmp"
    assert app_paths.gateway_dir == root / "gateway"
    assert app_paths.cloudflared_dir == root / "cloudflared"
    assert app_paths.secrets_dir == root / "secrets"
    assert app_paths.logs_dir == root / "logs"
    assert app_paths.browser_profiles_dir == root / "browser-profiles"
    assert app_paths.aistudio_config_file == root / "data" / "config.yaml"
    assert app_paths.desktop_settings_file == root / "desktop_settings.json"
    assert os.fspath(app_paths) == str(root)

    app_paths.ensure_user_dirs()
    for directory in app_paths.writable_dirs():
        assert directory.is_dir()


def test_resource_discovery_source_layout(tmp_path):
    app_paths = paths.resolve_app_paths(tmp_path / "data")
    expected_waa = (
        REPO_ROOT / "aistudio-api" / "waa-signer" / "bin" / "waa-signer.exe"
    )
    assert app_paths.waa_signer_exe is not None
    assert app_paths.waa_signer_exe.is_file()
    assert app_paths.waa_signer_exe.resolve() == expected_waa.resolve()
    assert app_paths.aistudio_default_config is not None
    assert (
        app_paths.aistudio_default_config.resolve()
        == (REPO_ROOT / "aistudio-api" / "defaults" / "config.yaml").resolve()
    )
    assert app_paths.extension_dir is not None
    assert app_paths.extension_dir.is_dir()
    assert app_paths.gateway_source_dir is not None
    assert app_paths.gateway_source_dir.resolve() == (
        REPO_ROOT / "gateway"
    ).resolve()
    assert app_paths.aistudio_src_dir is not None
    assert (app_paths.aistudio_src_dir / "aistudio_api").is_dir()


def test_resource_discovery_frozen_layout(monkeypatch, tmp_path):
    meipass = tmp_path / "meipass"
    (meipass / "resources" / "bin").mkdir(parents=True)
    (meipass / "resources" / "bin" / "waa-signer.exe").write_bytes(b"stub")
    (meipass / "resources" / "bin" / "cloudflared.exe").write_bytes(b"stub")
    (meipass / "resources" / "icon.png").write_bytes(b"png")
    (meipass / "resources" / "icon.ico").write_bytes(b"ico")
    (meipass / "aistudio-api" / "defaults").mkdir(parents=True)
    (meipass / "aistudio-api" / "defaults" / "config.yaml").write_text(
        "api_keys: []\n", encoding="utf-8"
    )
    (meipass / "extension" / "edge-cookie-sync").mkdir(parents=True)
    (meipass / "gateway").mkdir(parents=True)
    (meipass / "gateway" / "gateway.py").write_text("", encoding="utf-8")
    (meipass / "aistudio-api" / "src" / "aistudio_api").mkdir(parents=True)

    exe_dir = tmp_path / "dist"
    exe_dir.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "executable", str(exe_dir / "EggRelay.exe"))

    assert paths.find_waa_signer() == meipass / "resources" / "bin" / "waa-signer.exe"
    assert paths.find_cloudflared() == meipass / "resources" / "bin" / "cloudflared.exe"
    assert paths.find_aistudio_default_config() == (
        meipass / "aistudio-api" / "defaults" / "config.yaml"
    )
    assert paths.find_extension_dir() == meipass / "extension" / "edge-cookie-sync"
    assert paths.find_icon_png() == meipass / "resources" / "icon.png"
    assert paths.find_icon_ico() == meipass / "resources" / "icon.ico"
    assert paths.find_gateway_source_dir() == meipass / "gateway"
    assert paths.find_aistudio_src_dir() == meipass / "aistudio-api" / "src"


def test_write_private_text_is_atomic_and_private(tmp_path):
    target = tmp_path / "nested" / "secret.txt"
    written = secrets_mgr.write_private_text(target, "hello-secret")
    assert written == target
    assert target.read_text(encoding="utf-8") == "hello-secret"
    leftovers = list(target.parent.glob("*.tmp")) + list(
        target.parent.glob(".*.tmp")
    )
    assert leftovers == []
    if os.name != "nt":
        mode = stat.S_IMODE(target.stat().st_mode)
        assert mode == 0o600
    # Second write replaces atomically
    secrets_mgr.write_private_text(target, "updated")
    assert target.read_text(encoding="utf-8") == "updated"


def test_ensure_secrets_generates_persists_and_never_logs(tmp_path, caplog):
    app_paths = paths.resolve_app_paths(tmp_path / "root")
    with caplog.at_level(logging.DEBUG):
        bundle = secrets_mgr.ensure_secrets(app_paths)
    assert bundle.web_password
    assert bundle.admin_password and bundle.admin_password != bundle.web_password
    assert bundle.upstream_api_key.startswith(constants.UPSTREAM_API_KEY_PREFIX)
    assert bundle.upstream_api_key != bundle.web_password
    assert len(bundle.admin_secret) == 64
    assert all(ch in "0123456789abcdef" for ch in bundle.admin_secret)
    assert len(bundle.admin_portal_token) == 16
    assert all(ch in "0123456789abcdef" for ch in bundle.admin_portal_token)

    expected_files = {
        "web_password": bundle.web_password,
        "admin_password": bundle.admin_password,
        "upstream_api_key": bundle.upstream_api_key,
        "admin_secret": bundle.admin_secret,
        "admin_portal_token": bundle.admin_portal_token,
    }
    for file_name, value in expected_files.items():
        secret_file = app_paths.secrets_dir / file_name
        assert secret_file.is_file()
        assert secret_file.read_text(encoding="utf-8").strip() == value

    again = secrets_mgr.ensure_secrets(app_paths)
    assert again == bundle

    log_text = caplog.text
    for value in expected_files.values():
        assert value not in log_text


def test_ensure_secrets_repairs_conflicting_values(tmp_path):
    app_paths = paths.resolve_app_paths(tmp_path / "root")
    app_paths.secrets_dir.mkdir(parents=True)
    shared_value = "sk-aistudio-shared-web-password"
    secrets_mgr.write_private_text(
        app_paths.secrets_dir / "web_password", shared_value
    )
    secrets_mgr.write_private_text(
        app_paths.secrets_dir / "upstream_api_key", shared_value
    )
    secrets_mgr.write_private_text(
        app_paths.secrets_dir / "admin_password", shared_value
    )
    secrets_mgr.write_private_text(app_paths.secrets_dir / "admin_secret", "bad")
    secrets_mgr.write_private_text(
        app_paths.secrets_dir / "admin_portal_token", "bad"
    )

    bundle = secrets_mgr.ensure_secrets(app_paths)
    assert bundle.web_password == shared_value
    assert bundle.admin_password != bundle.web_password
    assert bundle.upstream_api_key != bundle.web_password
    assert bundle.upstream_api_key.startswith(constants.UPSTREAM_API_KEY_PREFIX)
    assert len(bundle.admin_secret) == 64
    assert len(bundle.admin_portal_token) == 16


def test_set_custom_admin_password(tmp_path):
    app_paths = paths.resolve_app_paths(tmp_path / "root")
    bundle = secrets_mgr.ensure_secrets(app_paths)
    updated = secrets_mgr.set_custom_admin_password(app_paths, "  MyAdmin#2026  ")
    assert updated.admin_password == "MyAdmin#2026"
    assert updated.web_password == bundle.web_password
    assert updated.upstream_api_key == bundle.upstream_api_key
    assert updated.admin_secret == bundle.admin_secret
    assert (
        app_paths.secrets_dir / "admin_password"
    ).read_text(encoding="utf-8").strip() == "MyAdmin#2026"
    assert secrets_mgr.ensure_secrets(app_paths) == updated

    with pytest.raises(ValueError):
        secrets_mgr.set_custom_admin_password(app_paths, "   ")
    with pytest.raises(ValueError):
        secrets_mgr.set_custom_admin_password(app_paths, bundle.web_password)


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL specific test")
def test_harden_windows_acl_logs_failure_without_secret(tmp_path, monkeypatch, caplog):
    secret_path = tmp_path / "admin_password"
    secret_path.write_text("TOP-SECRET-VALUE", encoding="utf-8")

    monkeypatch.setattr(
        secrets_mgr.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=args[0], returncode=5, stdout=b"", stderr=b""
        ),
    )
    with caplog.at_level(logging.DEBUG):
        secrets_mgr._harden_windows_acl(secret_path)
    assert str(secret_path) in caplog.text
    assert "exit_code=5" in caplog.text
    assert "TOP-SECRET-VALUE" not in caplog.text

    def _timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="icacls", timeout=8)

    caplog.clear()
    monkeypatch.setattr(secrets_mgr.subprocess, "run", _timeout)
    with caplog.at_level(logging.DEBUG):
        secrets_mgr._harden_windows_acl(secret_path)
    assert str(secret_path) in caplog.text
    assert "timeout=8s" in caplog.text
    assert "TOP-SECRET-VALUE" not in caplog.text


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object specific test")
def test_process_guard_kills_assigned_process_on_close():
    guard = ProcessGuard()
    assert guard.available
    base_python = getattr(sys, "_base_executable", None) or sys.executable
    if not Path(base_python).is_file():
        base_python = sys.executable
    proc = subprocess.Popen(
        [base_python, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert guard.assign_process(proc) is True
        time.sleep(0.2)
        assert proc.poll() is None
        guard.close()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
            pytest.fail("assigned child process was not killed by Job Object close")
        assert proc.returncode is not None
    finally:
        guard.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)
