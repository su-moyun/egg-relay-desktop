"""Unit tests for the desktop in-app updater and Hub update endpoints."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from egg_relay_desktop.config_init import DesktopSettings
from egg_relay_desktop.constants import (
    APP_VERSION,
    PORTABLE_FLAG_NAME,
    UPDATE_CHECKSUMS_ASSET,
    UPDATE_INSTALLER_ASSET,
    UPDATE_PORTABLE_ASSET,
    UPDATE_REPO,
)
from egg_relay_desktop.hub_server import HubServer
from egg_relay_desktop.paths import resolve_app_paths
from egg_relay_desktop.updater import (
    UpdateManager,
    build_installer_apply_script,
    build_portable_apply_script,
    check_for_update,
    detect_install_mode,
    download_and_verify_update,
    is_allowed_page_url,
    is_allowed_release_url,
    is_newer_version,
    locate_staged_app_dir,
    parse_sha256sums,
    parse_version,
    safe_extract_zip,
    select_asset_name,
    stage_and_launch_update,
)

_TOKEN = "test-upd-token"
_AUTH = {"X-Egg-Desktop-Token": _TOKEN}


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        *,
        json_data: Any = None,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        self._body = body if body else (
            json.dumps(json_data).encode("utf-8") if json_data is not None else b""
        )
        self.headers = headers or {"content-length": str(len(self._body))}
        self.text = self._body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return self._json_data if self._json_data is not None else json.loads(self.text)

    def iter_bytes(self, chunk_size: int = 65536):
        for idx in range(0, len(self._body), chunk_size):
            yield self._body[idx : idx + chunk_size]

    def close(self) -> None:
        return None


class _FakeHttpClient:
    def __init__(self, routes: dict[str, _FakeResponse | Exception], proxy_url: str | None) -> None:
        self._routes = routes
        self.proxy_url = proxy_url

    def __enter__(self) -> _FakeHttpClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def get(self, url: str) -> _FakeResponse:
        target = self._routes[url]
        if isinstance(target, Exception):
            raise target
        return target

    def build_request(self, method: str, url: str) -> tuple[str, str]:
        return (method, url)

    def send(self, request: tuple[str, str], stream: bool = False) -> _FakeResponse:
        _, url = request
        target = self._routes[url]
        if isinstance(target, Exception):
            raise target
        return target


def test_version_parsing_and_comparison():
    assert parse_version("v0.1.4") == ((0, 1, 4), 1, "")
    assert is_newer_version("v0.1.4", "0.1.3") is True
    assert is_newer_version("0.1.3", "0.1.3") is False
    assert is_newer_version("0.1.2", "0.1.3") is False
    assert is_newer_version("0.2", "0.1.9") is True
    assert is_newer_version("0.1.4", "0.1.4-rc1") is True
    assert is_newer_version("0.1.4-rc1", "0.1.4") is False


def test_install_mode_and_url_allowlists(tmp_path: Path):
    assert detect_install_mode(tmp_path, frozen=False) == "source"
    assert detect_install_mode(tmp_path, frozen=True) == "installer"
    (tmp_path / PORTABLE_FLAG_NAME).write_text("", encoding="utf-8")
    assert detect_install_mode(tmp_path, frozen=True) == "portable"

    assert select_asset_name("portable") == UPDATE_PORTABLE_ASSET
    assert select_asset_name("installer") == UPDATE_INSTALLER_ASSET

    good_dl = f"https://github.com/{UPDATE_REPO}/releases/download/v0.1.4/{UPDATE_PORTABLE_ASSET}"
    assert is_allowed_release_url(good_dl) is True
    assert is_allowed_release_url("http://github.com/su-moyun/egg-relay-desktop/releases/download/v0.1.4/a.zip") is False
    assert is_allowed_release_url("https://evil.example/su-moyun/egg-relay-desktop/releases/download/v0.1.4/a.zip") is False
    assert is_allowed_page_url(f"https://github.com/{UPDATE_REPO}/releases/tag/v0.1.4") is True
    assert is_allowed_page_url("https://evil.example/releases") is False


def test_parse_sha256sums():
    h1 = "a" * 64
    h2 = "B" * 64
    parsed = parse_sha256sums(f"{h1}  {UPDATE_PORTABLE_ASSET}\n{h2} *{UPDATE_INSTALLER_ASSET}\n")
    assert parsed[UPDATE_PORTABLE_ASSET] == h1.upper()
    assert parsed[UPDATE_INSTALLER_ASSET] == h2.upper()


def test_check_for_update_proxy_fallback_and_skip():
    api_url = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
    good_zip = f"https://github.com/{UPDATE_REPO}/releases/download/v0.1.4/{UPDATE_PORTABLE_ASSET}"
    good_sum = f"https://github.com/{UPDATE_REPO}/releases/download/v0.1.4/{UPDATE_CHECKSUMS_ASSET}"
    payload = {
        "tag_name": "v0.1.4",
        "html_url": f"https://github.com/{UPDATE_REPO}/releases/tag/v0.1.4",
        "body": "Bug fixes and updater",
        "published_at": "2026-12-19T00:00:00Z",
        "assets": [
            {"name": UPDATE_PORTABLE_ASSET, "size": 1234, "browser_download_url": good_zip},
            {"name": UPDATE_CHECKSUMS_ASSET, "size": 90, "browser_download_url": good_sum},
        ],
    }
    seen_proxies: list[str | None] = []

    def factory(proxy_url: str | None, timeout: float):
        seen_proxies.append(proxy_url)
        if proxy_url is not None:
            return _FakeHttpClient({api_url: httpx.ConnectError("proxy down")}, proxy_url)
        return _FakeHttpClient({api_url: _FakeResponse(200, json_data=payload)}, proxy_url)

    info = check_for_update(
        current_version="0.1.3",
        install_mode="portable",
        proxies=["http://127.0.0.1:7897", None],
        skipped_version="0.1.4",
        http_client_factory=factory,
    )
    assert seen_proxies == ["http://127.0.0.1:7897", None]
    assert info["has_update"] is True
    assert info["skipped"] is True
    assert info["latest_version"] == "0.1.4"
    assert info["download_url"] == good_zip
    assert info["checksums_url"] == good_sum


def test_download_and_verify_update_redirect_and_sha_mismatch(tmp_path: Path):
    good_zip = f"https://github.com/{UPDATE_REPO}/releases/download/v0.1.4/{UPDATE_PORTABLE_ASSET}"
    good_sum = f"https://github.com/{UPDATE_REPO}/releases/download/v0.1.4/{UPDATE_CHECKSUMS_ASSET}"
    cdn_zip = "https://objects.githubusercontent.com/github-production-release-asset/egg.zip"
    pkg_bytes = b"egg-relay-portable-test-bytes"
    good_sha = hashlib.sha256(pkg_bytes).hexdigest().upper()
    info = {
        "latest_version": "0.1.4",
        "install_mode": "portable",
        "asset_name": UPDATE_PORTABLE_ASSET,
        "asset_size": len(pkg_bytes),
        "download_url": good_zip,
        "checksums_url": good_sum,
    }
    progress: list[tuple[int, int]] = []
    routes = {
        good_sum: _FakeResponse(200, body=f"{good_sha}  {UPDATE_PORTABLE_ASSET}\n".encode()),
        good_zip: _FakeResponse(302, headers={"location": cdn_zip}),
        cdn_zip: _FakeResponse(200, body=pkg_bytes),
    }
    verified = download_and_verify_update(
        info,
        tmp_path / "dl",
        proxies=[None],
        on_progress=lambda d, t: progress.append((d, t)),
        http_client_factory=lambda p, t: _FakeHttpClient(routes, p),
    )
    assert verified["ok"] is True
    assert verified["sha256"] == good_sha
    assert Path(verified["path"]).read_bytes() == pkg_bytes
    assert progress and progress[-1] == (len(pkg_bytes), len(pkg_bytes))

    # Bad SHA-256 deletes partial file and raises.
    bad_routes = {
        good_sum: _FakeResponse(200, body=f"{'0' * 64}  {UPDATE_PORTABLE_ASSET}\n".encode()),
        good_zip: _FakeResponse(200, body=pkg_bytes),
    }
    with pytest.raises(RuntimeError, match="SHA-256"):
        download_and_verify_update(
            info,
            tmp_path / "bad",
            proxies=[None],
            http_client_factory=lambda p, t: _FakeHttpClient(bad_routes, p),
        )
    assert not (tmp_path / "bad" / (UPDATE_PORTABLE_ASSET + ".part")).exists()

    # Untrusted redirect target is blocked.
    evil_routes = {
        good_sum: _FakeResponse(200, body=f"{good_sha}  {UPDATE_PORTABLE_ASSET}\n".encode()),
        good_zip: _FakeResponse(302, headers={"location": "https://evil.example/payload.zip"}),
    }
    with pytest.raises(RuntimeError, match="非受信任"):
        download_and_verify_update(
            info,
            tmp_path / "evil",
            proxies=[None],
            http_client_factory=lambda p, t: _FakeHttpClient(evil_routes, p),
        )


def test_safe_extract_and_stage_portable_and_installer(tmp_path: Path):
    # Zip-slip is rejected.
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", "nope")
    with pytest.raises(RuntimeError, match="非法路径"):
        safe_extract_zip(evil_zip, tmp_path / "out_evil")

    # Valid portable zip stages cleanly and generates rollback-safe script.
    good_zip = tmp_path / "portable.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("EggRelay/EggRelay.exe", "bin")
        zf.writestr("EggRelay/_internal/marker.txt", "ok")

    paths = resolve_app_paths(tmp_path / "EggRelayData")
    paths.ensure_user_dirs()
    target_dir = tmp_path / "用户 目录's App"
    target_dir.mkdir(parents=True)
    target_exe = target_dir / "EggRelay.exe"
    target_exe.write_text("old", encoding="utf-8")

    spawned: list[Path] = []
    res = stage_and_launch_update(
        {
            "install_mode": "portable",
            "version": "0.1.4",
            "path": good_zip,
        },
        paths,
        exe_path=target_exe,
        wait_pid=999999,
        spawn_fn=spawned.append,
    )
    assert res["launched"] is True
    assert len(spawned) == 1
    script_text = spawned[0].read_text(encoding="utf-8-sig")
    assert "_internal.prev" in script_text
    assert "rolling back" in script_text
    assert "''s App" in script_text
    assert "Copy-Item -Recurse -Force $stagedInternal $targetInternal" in script_text
    assert "Copy-Item -Force $stagedExe $targetExe" in script_text
    assert "portable.flag" not in script_text
    assert locate_staged_app_dir(paths.tmp_dir / "update" / "0.1.4" / "extracted").name == "EggRelay"

    # Source mode refuses binary replacement.
    with pytest.raises(RuntimeError, match="源码运行模式"):
        stage_and_launch_update(
            {"install_mode": "source", "version": "0.1.4", "path": good_zip},
            paths,
            spawn_fn=spawned.append,
        )

    # Installer script uses silent Inno Setup flags.
    inst_script = build_installer_apply_script(
        installer_path=tmp_path / "EggRelay-Setup-win-x64.exe",
        target_dir=target_dir,
        wait_pid=1234,
        log_path=paths.logs_dir / "updater.log",
    )
    assert "/SILENT" in inst_script and "/RESTARTAPPLICATIONS" in inst_script
    port_script = build_portable_apply_script(
        staged_app_dir=tmp_path / "staged",
        target_dir=target_dir,
        exe_name="EggRelay.exe",
        wait_pid=1234,
        staging_root=tmp_path / "stage_root",
        log_path=paths.logs_dir / "updater.log",
    )
    assert "Start-Process -FilePath $targetExe" in port_script
    assert "Rename-WithRetry" in port_script
    assert "_PYI_|_MEIPASS" in port_script


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only PowerShell spawn check")
def test_spawn_detached_powershell_executes_script(tmp_path: Path):
    from egg_relay_desktop.updater import _spawn_detached_powershell

    marker = tmp_path / "spawn_ok.txt"
    ps1 = tmp_path / "probe.ps1"
    ps1.write_text(
        "Start-Sleep -Milliseconds 300\r\n"
        + f"Set-Content -Path '{str(marker).replace(chr(39), chr(39)*2)}' -Value 'OK' -Encoding UTF8\r\n",
        encoding="utf-8-sig",
    )
    _spawn_detached_powershell(ps1)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if marker.is_file():
            try:
                if "OK" in marker.read_text(encoding="utf-8-sig"):
                    return
            except OSError:
                pass
        time.sleep(0.1)
    pytest.fail("Detached PowerShell script did not execute and write marker file")


def test_hub_update_endpoints_and_ui(tmp_path: Path, monkeypatch):
    paths = resolve_app_paths(tmp_path / "data")
    paths.ensure_user_dirs()
    settings = DesktopSettings()
    exited: list[bool] = []
    opened_urls: list[str] = []

    def fake_check(**kwargs):
        return {
            "ok": True,
            "current_version": APP_VERSION,
            "latest_version": "0.9.9",
            "tag_name": "v0.9.9",
            "has_update": True,
            "skipped": kwargs.get("skipped_version") == "0.9.9",
            "install_mode": "portable",
            "asset_name": UPDATE_PORTABLE_ASSET,
            "asset_size": 2048,
            "download_url": f"https://github.com/{UPDATE_REPO}/releases/download/v0.9.9/{UPDATE_PORTABLE_ASSET}",
            "checksums_url": f"https://github.com/{UPDATE_REPO}/releases/download/v0.9.9/{UPDATE_CHECKSUMS_ASSET}",
            "release_url": f"https://github.com/{UPDATE_REPO}/releases/tag/v0.9.9",
            "notes": "Test release notes",
            "published_at": "2026-12-19T00:00:00Z",
            "checked_at": "2026-12-19T00:00:00+00:00",
        }

    def fake_download(info, dest_dir, **kwargs):
        on_progress = kwargs.get("on_progress")
        if callable(on_progress):
            on_progress(1024, 2048)
            on_progress(2048, 2048)
        pkg = dest_dir / UPDATE_PORTABLE_ASSET
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_bytes(b"ok")
        return {
            "ok": True,
            "path": pkg,
            "asset_name": UPDATE_PORTABLE_ASSET,
            "sha256": "A" * 64,
            "size": 2,
            "version": "0.9.9",
            "install_mode": "portable",
        }

    mgr = UpdateManager(
        paths,
        settings_getter=lambda: settings,
        current_version=APP_VERSION,
        install_mode="portable",
        check_fn=fake_check,
        download_fn=fake_download,
        launch_fn=lambda verified, p: {"ok": True, "launched": True, "message": "即将重启更新"},
    )
    hub = HubServer(
        paths,
        supervisor=None,
        settings=settings,
        hub_token=_TOKEN,
        updater=mgr,
        on_request_exit=lambda: exited.append(True),
    )
    monkeypatch.setattr("egg_relay_desktop.hub_server.webbrowser.open", opened_urls.append)
    client = TestClient(hub.app, base_url="http://127.0.0.1")

    html = client.get("/").text
    assert f"v{APP_VERSION}" in html
    assert "__APP_VERSION__" not in html
    assert "btn-check-update" in html
    assert "update-banner" in html

    r_chk = client.post("/api/desktop/update/check", headers=_AUTH)
    assert r_chk.status_code == 200
    assert r_chk.json()["update"]["info"]["latest_version"] == "0.9.9"

    r_skip = client.post("/api/desktop/update/skip", headers=_AUTH, json={"version": "v0.9.9"})
    assert r_skip.status_code == 200
    assert json.loads(paths.desktop_settings_file.read_text(encoding="utf-8"))["skipped_update_version"] == "0.9.9"

    r_open = client.post(
        "/api/desktop/update/open-release",
        headers=_AUTH,
        json={"url": f"https://github.com/{UPDATE_REPO}/releases/tag/v0.9.9"},
    )
    assert r_open.status_code == 200
    assert opened_urls == [f"https://github.com/{UPDATE_REPO}/releases/tag/v0.9.9"]
    assert client.post(
        "/api/desktop/update/open-release",
        headers=_AUTH,
        json={"url": "https://evil.example/releases"},
    ).status_code == 400

    r_apply = client.post("/api/desktop/update/apply", headers=_AUTH)
    assert r_apply.status_code == 200
    mgr._worker.join(timeout=5)
    assert exited == [True]
    assert mgr.snapshot()["status"] == "applying"


def _load_release_notes_module():
    import importlib.util

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "generate_release_notes.py"
    spec = importlib.util.spec_from_file_location("generate_release_notes", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generate_release_notes_changelog_fallback_and_git(tmp_path: Path):
    mod = _load_release_notes_module()
    changelog_path = Path(__file__).resolve().parent.parent / "CHANGELOG.md"
    assert changelog_path.is_file()

    # Exact section match from real desktop/CHANGELOG.md (and version boundary check).
    notes_14 = mod.build_release_notes(
        "0.11.45.14",
        changelog_path=changelog_path,
        prev_tag="v0.11.45.1",
        commits=["fix(gateway): 优化 SSE [DONE] 拆分", "feat: 全局最高总并发自动平均分配"],
    )
    assert "### 本次更新说明" in notes_14
    assert "流式扛截断-" in notes_14
    assert "DBSC" in notes_14
    assert "### 提交记录" in notes_14
    assert "- 优化 SSE [DONE] 拆分" in notes_14
    assert "- 全局最高总并发自动平均分配" in notes_14
    assert (
        "**Full Changelog**: https://github.com/su-moyun/egg-relay-desktop/compare/v0.11.45.1...v0.11.45.14"
        in notes_14
    )

    notes_4 = mod.extract_changelog_section(changelog_path.read_text(encoding="utf-8"), "0.11.4")
    assert "Inno Setup" in notes_4
    assert "SHA-256" not in notes_4

    # Fallback to real git commits when version is missing from CHANGELOG.md.
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.com",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.com",
    }

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, env=git_env, check=True, capture_output=True)

    _git("init")
    (repo / "a.txt").write_text("1", encoding="utf-8")
    _git("add", "a.txt")
    _git("commit", "-m", "chore: initial release")
    _git("tag", "v0.11.45.1")
    (repo / "a.txt").write_text("2", encoding="utf-8")
    _git("add", "a.txt")
    _git("commit", "-m", "feat(desktop): 新增详细中文更新说明")
    (repo / "a.txt").write_text("3", encoding="utf-8")
    _git("add", "a.txt")
    _git("commit", "-m", "[fix] 修复更新弹窗换行问题")

    out_file = tmp_path / "out" / "RELEASE_NOTES.md"
    rc = mod.main(
        [
            "--version",
            "0.11.45.99",
            "--changelog",
            str(changelog_path),
            "--out",
            str(out_file),
            "--repo",
            "su-moyun/egg-relay-desktop",
            "--repo-root",
            str(repo),
        ]
    )
    assert rc == 0
    generated = out_file.read_text(encoding="utf-8")
    assert "自动整理自提交记录" in generated
    assert "- 新增详细中文更新说明" in generated
    assert "- 修复更新弹窗换行问题" in generated
    assert "initial release" not in generated
    assert (
        "**Full Changelog**: https://github.com/su-moyun/egg-relay-desktop/compare/v0.11.45.1...v0.11.45.99"
        in generated
    )


def test_check_for_update_long_notes_and_empty_body():
    api_url = f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest"
    good_zip = f"https://github.com/{UPDATE_REPO}/releases/download/v0.11.45.15/{UPDATE_PORTABLE_ASSET}"
    good_sum = f"https://github.com/{UPDATE_REPO}/releases/download/v0.11.45.15/{UPDATE_CHECKSUMS_ASSET}"

    long_notes = "### 本次更新说明\n" + ("- 优化桌面端自动更新体验与中文日志展示\n" * 80)
    assert 1200 < len(long_notes) < 4000
    payload_long = {
        "tag_name": "v0.11.45.15",
        "html_url": f"https://github.com/{UPDATE_REPO}/releases/tag/v0.11.45.15",
        "body": long_notes.replace("\n", "\r\n"),
        "assets": [
            {"name": UPDATE_PORTABLE_ASSET, "size": 100, "browser_download_url": good_zip},
            {"name": UPDATE_CHECKSUMS_ASSET, "size": 64, "browser_download_url": good_sum},
        ],
    }
    info_long = check_for_update(
        current_version="0.11.45.14",
        install_mode="portable",
        proxies=[None],
        http_client_factory=lambda p, t: _FakeHttpClient(
            {api_url: _FakeResponse(200, json_data=payload_long)}, p
        ),
    )
    assert info_long["notes"] == long_notes.strip()
    assert not info_long["notes"].endswith("...")

    # Exceeding 4000 chars truncates cleanly without breaking.
    over_notes = "中" * 4500
    payload_over = {**payload_long, "body": over_notes}
    info_over = check_for_update(
        current_version="0.11.45.14",
        install_mode="portable",
        proxies=[None],
        http_client_factory=lambda p, t: _FakeHttpClient(
            {api_url: _FakeResponse(200, json_data=payload_over)}, p
        ),
    )
    assert len(info_over["notes"]) == 4003
    assert info_over["notes"].endswith("...")

    # Empty / None body does not crash and returns empty notes string.
    payload_empty = {**payload_long, "body": None}
    info_empty = check_for_update(
        current_version="0.11.45.14",
        install_mode="portable",
        proxies=[None],
        http_client_factory=lambda p, t: _FakeHttpClient(
            {api_url: _FakeResponse(200, json_data=payload_empty)}, p
        ),
    )
    assert info_empty["notes"] == ""


def test_hub_html_formats_update_notes_and_keeps_during_download():
    from egg_relay_desktop.hub_server import _HUB_HTML

    assert "max-height: 220px" in _HUB_HTML
    assert "line-height: 1.55" in _HUB_HTML
    assert "function formatUpdateNotesHtml(notes)" in _HUB_HTML
    assert "esc(raw)" in _HUB_HTML
    assert "formatUpdateNotesHtml(info.notes)" in _HUB_HTML

    # Verify the downloading/applying branch also injects notesHtml.
    start = _HUB_HTML.index('if (status === "downloading" || status === "applying")')
    end = _HUB_HTML.index("stopUpdatePolling();", start)
    downloading_block = _HUB_HTML[start:end]
    assert "notesHtml" in downloading_block

