"""In-app update checker, SHA-256 verifier, and detached Windows applier.

Supports both distribution layouts shipped by ``su-moyun/egg-relay-desktop``:
    * ``portable``: ``EggRelay-win-x64-portable.zip`` next to ``portable.flag``.
      Extracts safely to ``<user_data>/tmp/update/<ver>``, spawns a detached
      PowerShell script that waits for the running process tree to exit, backs
      up ``_internal`` and ``EggRelay.exe``, replaces only application binaries
      (never touching ``EggRelayData`` or ``portable.flag``), rolls back on
      failure, and relaunches the app.
    * ``installer``: ``EggRelay-Setup-win-x64.exe``. Verifies SHA-256, waits
      for the running process to exit, and invokes Inno Setup with
      ``/SILENT /CLOSEAPPLICATIONS /RESTARTAPPLICATIONS``.
    * ``source``: non-frozen checkout; checking and opening the release page
      work, while binary self-replacement is refused cleanly.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import httpx

from .config_init import DesktopSettings
from .constants import (
    APP_VERSION,
    PORTABLE_FLAG_NAME,
    UPDATE_CHECKSUMS_ASSET,
    UPDATE_INSTALLER_ASSET,
    UPDATE_PORTABLE_ASSET,
    UPDATE_REPO,
)
from .error_messages import format_error, humanize_error, is_humanized_error
from .paths import AppPaths, is_frozen
from .proxy import detect_system_proxy, normalize_proxy_url

_LOGGER = logging.getLogger(__name__)

_VERSION_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+.*)?$")
_SHA256_LINE_RE = re.compile(r"^\s*([0-9A-Fa-f]{64})\s+\*?(.+?)\s*$")
_ALLOWED_REDIRECT_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_MAX_REDIRECTS = 6
_MAX_NOTES_CHARS = 4000


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _ps_quote(value: str | Path) -> str:
    """Wrap a value as a PowerShell single-quoted literal."""
    return "'" + str(value).replace("'", "''") + "'"


_PYI_ENV_EXACT = frozenset({"_MEIPASS", "_MEIPASS2", "TCL_LIBRARY", "TK_LIBRARY"})


def _clean_updater_env() -> dict[str, str]:
    """Return environment dict stripped of PyInstaller-inherited variables."""
    cleaned: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in _PYI_ENV_EXACT or upper.startswith(("_PYI_", "_MEIPASS")):
            continue
        cleaned[key] = value
    return cleaned


def _find_powershell_exe() -> str:
    sys_root = (os.environ.get("SystemRoot") or r"C:\Windows").strip()
    candidate = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("powershell.exe") or "powershell.exe"


def parse_version(raw: str) -> tuple[tuple[int, ...], int, str]:
    """Parse a semver-like string into a comparable tuple.

    Returns ``(numeric_parts, is_final, prerelease)`` where final releases sort
    after prereleases with the same numeric prefix.
    """
    text = str(raw or "").strip()
    match = _VERSION_RE.match(text)
    if not match:
        return ((0,), 0, text.lower())
    nums = tuple(int(part) for part in match.group(1).split("."))
    while len(nums) > 1 and nums[-1] == 0:
        nums = nums[:-1]
    pre = (match.group(2) or "").strip().lower()
    return (nums, 0 if pre else 1, pre)


def normalize_version_label(raw: str) -> str:
    """Strip a leading ``v``/``V`` and surrounding whitespace from a version."""
    text = str(raw or "").strip()
    if text[:1] in ("v", "V") and len(text) > 1 and text[1].isdigit():
        return text[1:]
    return text


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when ``latest`` is strictly newer than ``current``."""
    return parse_version(latest) > parse_version(current)


def detect_install_mode(
    exe_dir: Path | None = None,
    *,
    frozen: bool | None = None,
) -> str:
    """Return ``portable``, ``installer``, or ``source``."""
    use_frozen = is_frozen() if frozen is None else bool(frozen)
    if not use_frozen:
        return "source"
    base = Path(exe_dir) if exe_dir is not None else Path(sys.executable).resolve().parent
    try:
        if (base / PORTABLE_FLAG_NAME).is_file():
            return "portable"
    except OSError:
        pass
    return "installer"


def select_asset_name(install_mode: str) -> str:
    """Choose the release asset matching ``install_mode``."""
    return (
        UPDATE_INSTALLER_ASSET
        if install_mode == "installer"
        else UPDATE_PORTABLE_ASSET
    )


def is_allowed_release_url(
    url: str,
    *,
    allowed_repo: str = UPDATE_REPO,
) -> bool:
    """Return True only for GitHub Release download URLs under ``allowed_repo``."""
    raw = str(url or "").strip()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "github.com":
        return False
    prefix = f"/{allowed_repo.strip('/')}/releases/download/"
    return parsed.path.startswith(prefix)


def is_allowed_page_url(
    url: str,
    *,
    allowed_repo: str = UPDATE_REPO,
) -> bool:
    """Return True only for HTTPS release web pages under ``allowed_repo``."""
    raw = str(url or "").strip()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or parsed.netloc.lower() != "github.com":
        return False
    prefix = f"/{allowed_repo.strip('/')}/releases"
    return parsed.path == prefix or parsed.path.startswith(prefix + "/")


def _is_allowed_redirect_target(url: str, *, allowed_repo: str = UPDATE_REPO) -> bool:
    try:
        parsed = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    host = parsed.netloc.lower()
    if host == "github.com":
        return parsed.path.startswith(f"/{allowed_repo.strip('/')}/releases/")
    return host in _ALLOWED_REDIRECT_HOSTS


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse ``SHA256SUMS.txt`` into ``{basename_or_path: UPPER_SHA256}``."""
    mapping: dict[str, str] = {}
    for line in str(text or "").splitlines():
        match = _SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest = match.group(1).upper()
        filename = match.group(2).strip().replace("\\", "/")
        basename = filename.rsplit("/", 1)[-1]
        mapping[basename] = digest
        mapping[filename] = digest
    return mapping


def compute_file_sha256(path: Path) -> str:
    """Compute the uppercase SHA-256 hex digest of ``path``."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().upper()


def verify_file_sha256(path: Path, expected_sha256: str) -> bool:
    """Return True when ``path`` matches ``expected_sha256`` (case-insensitive)."""
    expected = re.sub(r"\s+", "", str(expected_sha256 or "")).upper()
    if not re.fullmatch(r"[0-9A-F]{64}", expected):
        return False
    if not path.is_file():
        return False
    return compute_file_sha256(path) == expected


def resolve_update_proxies(settings: DesktopSettings | None = None) -> list[str | None]:
    """Return ordered proxy candidates reusing ``desktop_settings.json``."""
    candidates: list[str | None] = []
    if settings is not None:
        mode = str(settings.proxy_mode or "auto").strip().lower()
        if mode == "custom":
            custom = normalize_proxy_url(settings.proxy_url)
            if custom:
                candidates.append(custom)
        elif mode == "auto":
            detected = detect_system_proxy()
            if detected:
                candidates.append(detected)
        elif mode == "direct":
            return [None]
    else:
        detected = detect_system_proxy()
        if detected:
            candidates.append(detected)
    candidates.append(None)
    deduped: list[str | None] = []
    for item in candidates:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _default_client_factory(proxy_url: str | None, timeout: float) -> httpx.Client:
    return httpx.Client(
        proxy=proxy_url,
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"EggRelayDesktop/{APP_VERSION}",
        },
    )


def _open_stream_with_safe_redirects(
    client: httpx.Client,
    url: str,
    *,
    allowed_repo: str = UPDATE_REPO,
) -> httpx.Response:
    """Follow redirects manually while strictly checking every target host."""
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        resp = client.build_request("GET", current)
        sent = client.send(resp, stream=True)
        if sent.status_code in (301, 302, 303, 307, 308):
            location = sent.headers.get("location") or ""
            sent.close()
            if not location:
                raise RuntimeError(
                    format_error(
                        "更新下载重定向缺少目标地址",
                        "请稍后重试，或点击「打开下载页」从官方 GitHub Releases 手动下载",
                    )
                )
            if not _is_allowed_redirect_target(location, allowed_repo=allowed_repo):
                raise RuntimeError(
                    format_error(
                        "已拦截非受信任的更新重定向地址",
                        "出于安全原因已中止下载，请点击「打开下载页」从官方 GitHub Releases 手动下载",
                        raw=location,
                    )
                )
            current = location
            continue
        return sent
    raise RuntimeError(
        format_error(
            "更新下载重定向次数过多",
            "请检查网络代理设置后重试，或点击「打开下载页」手动下载",
        )
    )


def check_for_update(
    *,
    current_version: str = APP_VERSION,
    install_mode: str | None = None,
    proxies: list[str | None] | None = None,
    skipped_version: str = "",
    timeout: float = 12.0,
    allowed_repo: str = UPDATE_REPO,
    http_client_factory: Callable[[str | None, float], httpx.Client] | None = None,
) -> dict[str, Any]:
    """Query GitHub Releases for the latest desktop version."""
    mode = install_mode or detect_install_mode()
    asset_name = select_asset_name(mode)
    api_url = f"https://api.github.com/repos/{allowed_repo}/releases/latest"
    proxy_list = proxies if proxies is not None else resolve_update_proxies()
    factory = http_client_factory or _default_client_factory

    last_error = ""
    payload: dict[str, Any] | None = None
    for proxy_url in proxy_list:
        try:
            with factory(proxy_url, timeout) as client:
                response = client.get(api_url)
            if response.status_code == 404:
                raise RuntimeError(
                    format_error(
                        "仓库暂无已发布的正式版本",
                        "请稍后再试，或点击「打开下载页」查看官方发布记录",
                        raw="HTTP 404",
                    )
                )
            if response.status_code == 403 and "rate limit" in response.text.lower():
                raise RuntimeError(
                    format_error(
                        "GitHub API 触发频率限制",
                        "请稍等数分钟后重试，或切换代理节点 / 点击「打开下载页」手动下载",
                        raw="HTTP 403 rate limit",
                    )
                )
            if response.status_code != 200:
                raise RuntimeError(
                    humanize_error(
                        f"HTTP {response.status_code}",
                        category="update",
                        context=f"检查更新失败（HTTP {response.status_code}）",
                        status_code=response.status_code,
                    )
                )
            decoded = response.json()
            if not isinstance(decoded, dict):
                raise RuntimeError(
                    format_error(
                        "更新接口返回格式异常",
                        "请稍后重试，或点击「打开下载页」手动确认最新版本",
                    )
                )
            payload = decoded
            break
        except (httpx.HTTPError, OSError, ValueError) as exc:
            last_error = str(exc) or type(exc).__name__
            continue

    if payload is None:
        raise RuntimeError(
            humanize_error(
                last_error or "网络错误",
                category="update",
                context="无法连接更新服务器",
            )
        )

    tag_name = str(payload.get("tag_name") or payload.get("name") or "").strip()
    latest_version = normalize_version_label(tag_name)
    if not latest_version:
        raise RuntimeError(
            format_error(
                "最新版本信息缺少版本号",
                "请稍后重试，或点击「打开下载页」手动查看发布版本",
            )
        )

    assets = payload.get("assets")
    asset_list = assets if isinstance(assets, list) else []
    target_asset: dict[str, Any] | None = None
    checksum_asset: dict[str, Any] | None = None
    for entry in asset_list:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if name == asset_name:
            target_asset = entry
        elif name == UPDATE_CHECKSUMS_ASSET:
            checksum_asset = entry

    download_url = str((target_asset or {}).get("browser_download_url") or "").strip()
    checksums_url = str(
        (checksum_asset or {}).get("browser_download_url") or ""
    ).strip()
    if download_url and not is_allowed_release_url(
        download_url, allowed_repo=allowed_repo
    ):
        download_url = ""
    if checksums_url and not is_allowed_release_url(
        checksums_url, allowed_repo=allowed_repo
    ):
        checksums_url = ""

    raw_release_url = str(payload.get("html_url") or "").strip()
    release_url = (
        raw_release_url
        if is_allowed_page_url(raw_release_url, allowed_repo=allowed_repo)
        else f"https://github.com/{allowed_repo}/releases"
    )
    raw_body = payload.get("body")
    notes = (
        str(raw_body).replace("\r\n", "\n").replace("\r", "\n").strip()
        if raw_body is not None
        else ""
    )
    if len(notes) > _MAX_NOTES_CHARS:
        notes = notes[:_MAX_NOTES_CHARS].rstrip() + "..."

    has_update = is_newer_version(latest_version, current_version)
    skipped_clean = normalize_version_label(skipped_version)
    skipped = bool(has_update and skipped_clean and skipped_clean == latest_version)

    return {
        "ok": True,
        "current_version": normalize_version_label(current_version),
        "latest_version": latest_version,
        "tag_name": tag_name,
        "has_update": has_update,
        "skipped": skipped,
        "install_mode": mode,
        "asset_name": asset_name,
        "asset_size": int((target_asset or {}).get("size") or 0),
        "download_url": download_url,
        "checksums_url": checksums_url,
        "release_url": release_url,
        "notes": notes,
        "published_at": str(payload.get("published_at") or ""),
        "checked_at": _now_iso(),
    }


def download_and_verify_update(
    info: Mapping[str, Any],
    dest_dir: Path,
    *,
    proxies: list[str | None] | None = None,
    timeout: float = 180.0,
    allowed_repo: str = UPDATE_REPO,
    on_progress: Callable[[int, int], None] | None = None,
    http_client_factory: Callable[[str | None, float], httpx.Client] | None = None,
) -> dict[str, Any]:
    """Download the checksums file and update package, verifying SHA-256."""
    version = normalize_version_label(str(info.get("latest_version") or ""))
    install_mode = str(info.get("install_mode") or detect_install_mode())
    asset_name = str(info.get("asset_name") or select_asset_name(install_mode))
    download_url = str(info.get("download_url") or "").strip()
    checksums_url = str(info.get("checksums_url") or "").strip()

    if not version:
        raise ValueError(
            format_error(
                "缺少目标版本号",
                "请先点击「检查更新」获取最新版本信息后再试",
            )
        )
    if not is_allowed_release_url(download_url, allowed_repo=allowed_repo):
        raise ValueError(
            format_error(
                "安装包下载地址无效或不在官方仓库白名单内",
                "出于安全原因已拒绝下载，请点击「打开下载页」从官方 GitHub Releases 手动下载",
                raw=download_url or "empty",
            )
        )
    if not is_allowed_release_url(checksums_url, allowed_repo=allowed_repo):
        raise ValueError(
            format_error(
                "缺少官方 SHA256SUMS.txt 校验文件，已拒绝自动更新",
                "请等待发布页补齐校验文件，或点击「打开下载页」手动下载",
            )
        )

    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = dest_dir / asset_name
    part_path = dest_dir / (asset_name + ".part")

    proxy_list = proxies if proxies is not None else resolve_update_proxies()
    factory = http_client_factory or _default_client_factory
    expected_total = int(info.get("asset_size") or 0)
    last_error = ""

    for proxy_url in proxy_list:
        if part_path.exists():
            part_path.unlink(missing_ok=True)
        try:
            with factory(proxy_url, timeout) as client:
                sum_resp = _open_stream_with_safe_redirects(
                    client, checksums_url, allowed_repo=allowed_repo
                )
                try:
                    if sum_resp.status_code != 200:
                        raise RuntimeError(
                            format_error(
                                f"下载 SHA256SUMS.txt 失败（HTTP {sum_resp.status_code}）",
                                "请检查网络代理后重试，或点击「打开下载页」手动下载",
                                raw=f"HTTP {sum_resp.status_code}",
                            )
                        )
                    sum_text = b"".join(sum_resp.iter_bytes()).decode(
                        "utf-8", errors="replace"
                    )
                finally:
                    sum_resp.close()

                sums = parse_sha256sums(sum_text)
                expected_sha = sums.get(asset_name, "")
                if not expected_sha:
                    raise RuntimeError(
                        format_error(
                            f"SHA256SUMS.txt 中未找到 {asset_name} 的校验值",
                            "出于安全原因已中止自动更新，请点击「打开下载页」手动下载并核验",
                        )
                    )

                pkg_resp = _open_stream_with_safe_redirects(
                    client, download_url, allowed_repo=allowed_repo
                )
                try:
                    if pkg_resp.status_code != 200:
                        raise RuntimeError(
                            format_error(
                                f"下载更新包失败（HTTP {pkg_resp.status_code}）",
                                "请检查网络与代理节点后重试，或点击「打开下载页」手动下载",
                                raw=f"HTTP {pkg_resp.status_code}",
                            )
                        )
                    header_len = pkg_resp.headers.get("content-length")
                    total = expected_total or (
                        int(header_len) if header_len and header_len.isdigit() else 0
                    )
                    downloaded = 0
                    hasher = hashlib.sha256()
                    with part_path.open("wb") as handle:
                        for chunk in pkg_resp.iter_bytes(chunk_size=128 * 1024):
                            if not chunk:
                                continue
                            handle.write(chunk)
                            hasher.update(chunk)
                            downloaded += len(chunk)
                            if callable(on_progress):
                                on_progress(downloaded, total)
                finally:
                    pkg_resp.close()

            actual_sha = hasher.hexdigest().upper()
            if actual_sha != expected_sha:
                part_path.unlink(missing_ok=True)
                raise RuntimeError(
                    format_error(
                        "更新包 SHA-256 校验失败",
                        "下载文件可能不完整或已损坏，请重新下载，或点击「打开下载页」手动核验安装",
                        raw=f"期望 {expected_sha[:12]}...，实际 {actual_sha[:12]}...",
                    )
                )
            os.replace(part_path, final_path)
            return {
                "ok": True,
                "path": final_path,
                "asset_name": asset_name,
                "sha256": actual_sha,
                "size": final_path.stat().st_size,
                "version": version,
                "install_mode": install_mode,
            }
        except (httpx.HTTPError, OSError) as exc:
            part_path.unlink(missing_ok=True)
            last_error = str(exc) or type(exc).__name__
            continue
        except Exception:
            part_path.unlink(missing_ok=True)
            raise

    raise RuntimeError(
        humanize_error(
            last_error or "网络错误",
            category="update",
            context="下载更新失败",
        )
    )


def safe_extract_zip(archive_path: Path, extract_dir: Path) -> Path:
    """Extract a ZIP archive safely, blocking path-traversal entries."""
    extract_dir.mkdir(parents=True, exist_ok=True)
    root = extract_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as zf:
        for member in zf.infolist():
            member_path = (extract_dir / member.filename).resolve()
            if member_path != root and root not in member_path.parents:
                raise RuntimeError(
                    format_error(
                        "更新压缩包包含非法路径，已中止解压",
                        "出于安全原因已拒绝安装，请重新下载或点击「打开下载页」手动获取",
                        raw=member.filename,
                    )
                )
        zf.extractall(extract_dir)
    return extract_dir


def locate_staged_app_dir(extract_dir: Path, exe_name: str = "EggRelay.exe") -> Path:
    """Find the extracted folder containing ``EggRelay.exe`` and ``_internal``."""
    candidates = [extract_dir, extract_dir / "EggRelay"]
    for cand in candidates:
        if (cand / exe_name).is_file() and (cand / "_internal").is_dir():
            return cand
    for exe in extract_dir.rglob(exe_name):
        parent = exe.parent
        if (parent / "_internal").is_dir():
            return parent
    raise RuntimeError(
        format_error(
            f"更新包中未找到 {exe_name} 与 _internal 目录",
            "更新包结构不完整，请重新下载，或点击「打开下载页」手动获取便携版压缩包",
        )
    )


def build_portable_apply_script(
    *,
    staged_app_dir: Path,
    target_dir: Path,
    exe_name: str,
    wait_pid: int,
    staging_root: Path,
    log_path: Path,
) -> str:
    """Generate a self-contained PowerShell 5.1 portable updater script."""
    return "\r\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            f"$staged = {_ps_quote(staged_app_dir)}",
            f"$target = {_ps_quote(target_dir)}",
            f"$exeName = {_ps_quote(exe_name)}",
            f"$waitPid = {int(wait_pid)}",
            f"$stagingRoot = {_ps_quote(staging_root)}",
            f"$logPath = {_ps_quote(log_path)}",
            "function Write-Log([string]$msg) {",
            "  try { Add-Content -Path $logPath -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $msg) -Encoding UTF8 } catch {}",
            "}",
            "function Rename-WithRetry([string]$srcPath, [string]$newName) {",
            "  for ($r = 0; $r -lt 10; $r++) {",
            "    try { Rename-Item -Path $srcPath -NewName $newName -ErrorAction Stop; return } catch {",
            "      if ($r -eq 9) { throw }",
            "      Start-Sleep -Milliseconds 350",
            "    }",
            "  }",
            "}",
            "try {",
            "  Get-ChildItem Env: -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^(_PYI_|_MEIPASS|TCL_LIBRARY$|TK_LIBRARY$)' } | ForEach-Object { Remove-Item ('Env:' + $_.Name) -ErrorAction SilentlyContinue }",
            "  $logDir = Split-Path -Parent $logPath",
            "  if ($logDir -and -not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }",
            "  Write-Log ('Updater started: target=' + $target + ' waitPid=' + $waitPid)",
            "  $prefix = ($target.TrimEnd('\\') + '\\')",
            "  for ($i = 0; $i -lt 120; $i++) {",
            "    $mainAlive = $false",
            "    if ($waitPid -gt 0) { $mainAlive = [bool](Get-Process -Id $waitPid -ErrorAction SilentlyContinue) }",
            "    $treeAlive = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase) }",
            "    if (-not $mainAlive -and -not $treeAlive) { break }",
            "    Start-Sleep -Milliseconds 500",
            "  }",
            "  $stillLeft = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase) }",
            "  if ($stillLeft) {",
            "    foreach ($p in $stillLeft) { try { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue } catch {} }",
            "    Start-Sleep -Milliseconds 600",
            "  } else {",
            "    Start-Sleep -Milliseconds 300",
            "  }",
            "  $stagedExe = Join-Path $staged $exeName",
            "  $stagedInternal = Join-Path $staged '_internal'",
            "  if (-not (Test-Path $stagedExe) -or -not (Test-Path $stagedInternal)) {",
            "    throw 'Staged package incomplete'",
            "  }",
            "  $targetExe = Join-Path $target $exeName",
            "  $targetInternal = Join-Path $target '_internal'",
            "  $bakExe = Join-Path $target ($exeName + '.prev')",
            "  $bakInternal = Join-Path $target '_internal.prev'",
            "  if (Test-Path $bakInternal) { Remove-Item -Recurse -Force $bakInternal -ErrorAction SilentlyContinue }",
            "  if (Test-Path $bakExe) { Remove-Item -Force $bakExe -ErrorAction SilentlyContinue }",
            "  try {",
            "    if (Test-Path $targetInternal) { Rename-WithRetry $targetInternal '_internal.prev' }",
            "    if (Test-Path $targetExe) { Rename-WithRetry $targetExe ($exeName + '.prev') }",
            "    Copy-Item -Recurse -Force $stagedInternal $targetInternal",
            "    Copy-Item -Force $stagedExe $targetExe",
            "  } catch {",
            "    Write-Log ('Copy failed, rolling back: ' + $_.Exception.Message)",
            "    if (Test-Path $targetInternal) { Remove-Item -Recurse -Force $targetInternal -ErrorAction SilentlyContinue }",
            "    if (Test-Path $targetExe) { Remove-Item -Force $targetExe -ErrorAction SilentlyContinue }",
            "    if (Test-Path $bakInternal) { Rename-Item -Path $bakInternal -NewName '_internal' }",
            "    if (Test-Path $bakExe) { Rename-Item -Path $bakExe -NewName $exeName }",
            "    throw",
            "  }",
            "  Remove-Item -Recurse -Force $bakInternal -ErrorAction SilentlyContinue",
            "  Remove-Item -Force $bakExe -ErrorAction SilentlyContinue",
            "  $relaunched = Start-Process -FilePath $targetExe -WorkingDirectory $target -PassThru",
            "  Write-Log ('Update applied successfully, relaunched pid=' + $relaunched.Id)",
            "  try { Remove-Item -Recurse -Force $stagingRoot -ErrorAction SilentlyContinue } catch {}",
            "} catch {",
            "  Write-Log ('Updater FAILED: ' + $_.Exception.Message)",
            "  exit 1",
            "}",
            "",
        ]
    )


def build_installer_apply_script(
    *,
    installer_path: Path,
    target_dir: Path,
    wait_pid: int,
    log_path: Path,
) -> str:
    """Generate a PowerShell 5.1 script that waits for exit then runs Setup."""
    return "\r\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            f"$installer = {_ps_quote(installer_path)}",
            f"$target = {_ps_quote(target_dir)}",
            f"$waitPid = {int(wait_pid)}",
            f"$logPath = {_ps_quote(log_path)}",
            "function Write-Log([string]$msg) {",
            "  try { Add-Content -Path $logPath -Value ((Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $msg) -Encoding UTF8 } catch {}",
            "}",
            "try {",
            "  Get-ChildItem Env: -ErrorAction SilentlyContinue | Where-Object { $_.Name -match '^(_PYI_|_MEIPASS|TCL_LIBRARY$|TK_LIBRARY$)' } | ForEach-Object { Remove-Item ('Env:' + $_.Name) -ErrorAction SilentlyContinue }",
            "  $logDir = Split-Path -Parent $logPath",
            "  if ($logDir -and -not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }",
            "  Write-Log ('Installer updater started: installer=' + $installer + ' waitPid=' + $waitPid)",
            "  for ($i = 0; $i -lt 120; $i++) {",
            "    $mainAlive = $false",
            "    if ($waitPid -gt 0) { $mainAlive = [bool](Get-Process -Id $waitPid -ErrorAction SilentlyContinue) }",
            "    if (-not $mainAlive) { break }",
            "    Start-Sleep -Milliseconds 500",
            "  }",
            "  Start-Sleep -Milliseconds 300",
            "  if (-not (Test-Path $installer)) { throw ('Installer missing: ' + $installer) }",
            "  Write-Log 'Launching silent Inno Setup upgrade'",
            "  $setupProc = Start-Process -FilePath $installer -ArgumentList @('/SILENT', '/CLOSEAPPLICATIONS', '/RESTARTAPPLICATIONS') -PassThru",
            "  Write-Log ('Setup launched pid=' + $setupProc.Id)",
            "} catch {",
            "  Write-Log ('Installer updater FAILED: ' + $_.Exception.Message)",
            "  exit 1",
            "}",
            "",
        ]
    )


def _spawn_detached_powershell(script_path: Path) -> None:
    """Spawn PowerShell detached without combining DETACHED_PROCESS + CREATE_NO_WINDOW.

    On Windows, passing ``DETACHED_PROCESS`` together with ``CREATE_NO_WINDOW``
    causes ``powershell.exe`` to exit silently with code 0 before running
    ``-File``. We use ``CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`` instead
    (trying ``CREATE_BREAKAWAY_FROM_JOB`` first when allowed).
    """
    base_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
        subprocess, "CREATE_NO_WINDOW", 0
    )
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    cmd = [
        _find_powershell_exe(),
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
    ]
    env = _clean_updater_env()
    proc: subprocess.Popen[bytes] | None = None
    for flags in (base_flags | breakaway, base_flags):
        try:
            proc = subprocess.Popen(
                cmd,
                close_fds=True,
                creationflags=flags,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            break
        except PermissionError:
            continue
        except OSError:
            if flags == base_flags:
                raise
            continue
    if proc is None:
        raise RuntimeError(
            format_error(
                "无法启动更新辅助进程",
                "请检查 Windows PowerShell 是否可用或杀毒软件是否拦截，也可点击「打开下载页」手动更新",
            )
        )
    time.sleep(0.15)
    early_rc = proc.poll()
    if early_rc is not None:
        raise RuntimeError(
            format_error(
                "更新辅助进程提前退出",
                "请查看 updater.log 并检查杀毒软件拦截，或点击「打开下载页」手动更新",
                raw=f"code={early_rc}",
            )
        )


def stage_and_launch_update(
    verified: Mapping[str, Any],
    paths: AppPaths,
    *,
    exe_path: Path | None = None,
    wait_pid: int | None = None,
    spawn_fn: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Prepare the verified package and launch the detached updater script."""
    install_mode = str(verified.get("install_mode") or detect_install_mode())
    if install_mode == "source":
        raise RuntimeError(
            format_error(
                "当前为源码运行模式，不支持自动覆盖更新",
                "请在项目目录执行 git pull 更新源码并重启应用",
            )
        )
    if not sys.platform.startswith("win") and spawn_fn is None:
        raise RuntimeError(
            format_error(
                "自动替换目前仅支持 Windows 客户端",
                "请点击「打开下载页」手动下载并安装最新版本",
            )
        )

    package_path = Path(verified["path"])
    version = normalize_version_label(str(verified.get("version") or "latest"))
    target_exe = (
        Path(exe_path).resolve()
        if exe_path is not None
        else Path(sys.executable).resolve()
    )
    target_dir = target_exe.parent
    pid = int(wait_pid if wait_pid is not None else os.getpid())
    staging_root = paths.tmp_dir / "update" / version
    log_path = paths.logs_dir / "updater.log"
    launcher = spawn_fn or _spawn_detached_powershell

    if install_mode == "portable":
        extract_dir = staging_root / "extracted"
        if extract_dir.exists():
            shutil.rmtree(extract_dir, ignore_errors=True)
        safe_extract_zip(package_path, extract_dir)
        staged_app_dir = locate_staged_app_dir(extract_dir, exe_name=target_exe.name)
        script_path = staging_root / "apply-update.ps1"
        script_text = build_portable_apply_script(
            staged_app_dir=staged_app_dir,
            target_dir=target_dir,
            exe_name=target_exe.name,
            wait_pid=pid,
            staging_root=staging_root,
            log_path=log_path,
        )
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(script_text, encoding="utf-8-sig")
        launcher(script_path)
        return {
            "ok": True,
            "launched": True,
            "install_mode": install_mode,
            "version": version,
            "script_path": str(script_path),
            "message": f"已校验 v{version}，正在退出并无损更新便携版...",
        }

    script_path = staging_root / "apply-installer.ps1"
    script_text = build_installer_apply_script(
        installer_path=package_path,
        target_dir=target_dir,
        wait_pid=pid,
        log_path=log_path,
    )
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script_text, encoding="utf-8-sig")
    launcher(script_path)
    return {
        "ok": True,
        "launched": True,
        "install_mode": install_mode,
        "version": version,
        "script_path": str(script_path),
        "message": f"已校验 v{version}，正在退出并启动静默安装更新...",
    }


class UpdateManager:
    """Thread-safe coordinator for checking, downloading, and applying updates."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        settings_getter: Callable[[], DesktopSettings],
        current_version: str = APP_VERSION,
        install_mode: str | None = None,
        check_fn: Callable[..., dict[str, Any]] | None = None,
        download_fn: Callable[..., dict[str, Any]] | None = None,
        launch_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.paths = paths
        self._settings_getter = settings_getter
        self.current_version = current_version
        self._install_mode = install_mode
        self._check_fn = check_fn or check_for_update
        self._download_fn = download_fn or download_and_verify_update
        self._launch_fn = launch_fn or stage_and_launch_update

        self._lock = threading.RLock()
        self._status = "idle"
        self._error = ""
        self._message = ""
        self._info: dict[str, Any] | None = None
        self._downloaded = 0
        self._total = 0
        self._worker: threading.Thread | None = None

    @property
    def install_mode(self) -> str:
        return self._install_mode or detect_install_mode()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            percent = (
                min(100, int(self._downloaded * 100 / self._total))
                if self._total > 0
                else 0
            )
            return {
                "status": self._status,
                "current_version": normalize_version_label(self.current_version),
                "install_mode": self.install_mode,
                "error": self._error,
                "message": self._message,
                "downloaded": self._downloaded,
                "total": self._total,
                "percent": percent,
                "info": dict(self._info) if self._info is not None else None,
            }

    def check(self) -> dict[str, Any]:
        settings = self._settings_getter()
        with self._lock:
            if self._status in ("downloading", "applying"):
                return self.snapshot()
            self._status = "checking"
            self._error = ""
            self._message = "正在检查更新..."
        try:
            info = self._check_fn(
                current_version=self.current_version,
                install_mode=self.install_mode,
                proxies=resolve_update_proxies(settings),
                skipped_version=getattr(settings, "skipped_update_version", ""),
            )
            with self._lock:
                self._info = dict(info)
                self._status = "idle"
                self._error = ""
                if info.get("has_update"):
                    self._message = f"发现新版本 v{info.get('latest_version')}"
                else:
                    self._message = (
                        f"当前已是最新版本 v{info.get('current_version')}"
                    )
            return self.snapshot()
        except Exception as exc:  # noqa: BLE001
            formatted = humanize_error(exc, category="update", context="检查更新失败")
            _LOGGER.warning("检查更新失败: %s", formatted)
            with self._lock:
                self._status = "error"
                self._error = formatted
                self._message = formatted
            if is_humanized_error(str(exc)):
                raise
            raise RuntimeError(formatted) from exc

    def start_apply(
        self,
        *,
        on_request_exit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        if self.install_mode == "source":
            raise RuntimeError(
                format_error(
                    "当前为源码运行模式，不支持自动覆盖更新",
                    "请在项目目录执行 git pull 更新源码并重启应用",
                )
            )
        with self._lock:
            if self._status in ("downloading", "applying"):
                return self.snapshot()
            self._status = "downloading"
            self._error = ""
            self._message = "正在准备下载更新包..."
            self._downloaded = 0
            self._total = int((self._info or {}).get("asset_size") or 0)
            thread = threading.Thread(
                target=self._apply_worker,
                args=(on_request_exit,),
                name="egg-relay-updater",
                daemon=True,
            )
            self._worker = thread
            thread.start()
            return self.snapshot()

    def _apply_worker(
        self,
        on_request_exit: Callable[[], None] | None,
    ) -> None:
        try:
            settings = self._settings_getter()
            proxies = resolve_update_proxies(settings)
            with self._lock:
                info = dict(self._info) if self._info is not None else None
            if info is None or not info.get("download_url"):
                info = self._check_fn(
                    current_version=self.current_version,
                    install_mode=self.install_mode,
                    proxies=proxies,
                    skipped_version="",
                )
                with self._lock:
                    self._info = dict(info)
            if not info.get("has_update"):
                with self._lock:
                    self._status = "idle"
                    self._message = f"当前已是最新版本 v{info.get('current_version')}"
                return

            version = normalize_version_label(str(info.get("latest_version") or "new"))
            dest_dir = self.paths.tmp_dir / "update" / version

            def _on_progress(downloaded: int, total: int) -> None:
                with self._lock:
                    self._downloaded = int(downloaded)
                    if total > 0:
                        self._total = int(total)
                    pct = (
                        f" {min(100, int(downloaded * 100 / self._total))}%"
                        if self._total > 0
                        else ""
                    )
                    self._message = f"正在下载 v{version}...{pct}"

            verified = self._download_fn(
                info,
                dest_dir,
                proxies=proxies,
                on_progress=_on_progress,
            )
            with self._lock:
                self._status = "applying"
                self._message = f"校验通过，正在准备重启更新至 v{version}..."

            launched = self._launch_fn(verified, self.paths)
            with self._lock:
                self._message = str(
                    launched.get("message") or f"即将重启更新至 v{version}..."
                )
            if callable(on_request_exit):
                time.sleep(0.4)
                on_request_exit()
        except Exception as exc:  # noqa: BLE001
            formatted = humanize_error(exc, category="update", context="自动更新失败")
            _LOGGER.warning("自动更新失败: %s", formatted)
            with self._lock:
                self._status = "error"
                self._error = formatted
                self._message = formatted
