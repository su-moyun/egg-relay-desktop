"""内置隔离浏览器管理与后台自动保活模块（支持本机弹窗与无头 VPS 网页远程交互）。

提供双重模式：
1. 本机桌面模式（gui）：拉起带 `--user-data-dir` 与 `--remote-debugging-port` 的独立
   Chrome / Edge / Chromium 窗口，用户登录后自动采集 HttpOnly Cookie 入库；
2. 远程无头模式（remote）：在无 `DISPLAY` / Docker / Linux VPS 环境下使用
   `--headless=new`，通过 HTTP 截图 + 鼠标键盘输入接口把页面画面映射到控制台弹窗内交互登录；
3. 后台自动检测与定期保活：复用同一个持久化 `browser_profile`，当号池为空、
   出现 `session_expired` 或无 429 冷却且距上次同步达到周期（默认 90 分钟）时，
   自动在后台以无头方式刷新页面并重新抓取最新 Cookie 导入号池。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from aistudio_api.config import resolve_data_dir, settings
from aistudio_api.infrastructure.browser import cdp_client
from aistudio_api.infrastructure.utils.logger import get_logger

if TYPE_CHECKING:
    from aistudio_api.application.account_rotator import AccountRotator
    from aistudio_api.application.account_service import AccountService

logger = get_logger("embedded_browser")

AI_STUDIO_URL = "https://aistudio.google.com/"
CANVAS_WIDTH = 1280
CANVAS_HEIGHT = 820
DEFAULT_KEEPALIVE_INTERVAL_MINUTES = 90
MIN_KEEPALIVE_INTERVAL_MINUTES = 30
MAX_KEEPALIVE_INTERVAL_MINUTES = 720
_DIRECT_PROXY_TOKENS = frozenset({"", "direct", "none", "off"})
_CORE_SESSION_COOKIES = ("__Secure-1PSID", "SID", "__Secure-3PSID")
_API_SID_COOKIES = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID", "APISID")
_DEFAULT_REMOTE_CHROME_MAJOR = "134"
_BROWSER_MAJOR_CACHE: dict[str, str] = {}
_VERSION_DIR_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)\.(\d+)$")
ROTATE_COOKIES_PAGE_URL = (
    "https://accounts.google.com/RotateCookiesPage?origin=https://aistudio.google.com&yt_pid=1"
)


def _detect_version_from_sibling_dirs(exe_path: Path) -> str | None:
    """扫描浏览器可执行文件同级版本目录（如 134.0.3124.93），取最高版本的主版本号。"""
    parent = exe_path.parent
    if not parent.is_dir():
        return None
    best_ver: tuple[int, int, int, int] | None = None
    with contextlib.suppress(OSError):
        for entry in parent.iterdir():
            if not entry.is_dir():
                continue
            m = _VERSION_DIR_RE.match(entry.name)
            if not m:
                continue
            ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
            if best_ver is None or ver > best_ver:
                best_ver = ver
    return str(best_ver[0]) if best_ver is not None else None


def _detect_browser_major_version(executable: str) -> str:
    """探测已安装 Chrome/Edge/Chromium 主版本号（仅成功时缓存，失败回退默认版本）。"""
    key = str(executable or "").strip()
    if not key:
        return _DEFAULT_REMOTE_CHROME_MAJOR
    cached = _BROWSER_MAJOR_CACHE.get(key)
    if cached:
        return cached
    detected: str | None = None
    exe_path = Path(key)
    if exe_path.is_file():
        # 优先扫描同级版本目录（Chrome / Edge Windows 安装结构，零阻塞）
        detected = _detect_version_from_sibling_dirs(exe_path)
        # Windows 下绝不调用 [exe, "--version"]（GUI 子系统可能拉起窗口或阻塞事件循环）
        if detected is None and os.name != "nt" and sys.platform != "win32":
            with contextlib.suppress(Exception):
                proc = subprocess.run(
                    [key, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=2.0,
                    check=False,
                )
                m = re.search(
                    r"\b(\d{2,3})\.\d+\.\d+",
                    (proc.stdout or "") + " " + (proc.stderr or ""),
                )
                if m:
                    detected = m.group(1)
    if detected:
        _BROWSER_MAJOR_CACHE[key] = detected
        return detected
    return _DEFAULT_REMOTE_CHROME_MAJOR


def _build_remote_user_agent(executable: str) -> str:
    """构建与实际浏览器主版本对齐的桌面 UA（移除 HeadlessChrome 特征）。"""
    major = _detect_browser_major_version(executable)
    if sys.platform == "darwin":
        platform_token = "Macintosh; Intel Mac OS X 10_15_7"
    elif sys.platform.startswith("linux"):
        platform_token = "X11; Linux x86_64"
    else:
        platform_token = "Windows NT 10.0; Win64; x64"
    return (
        f"Mozilla/5.0 ({platform_token}) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
    )


def _is_stale_probe_error(message: str) -> bool:
    """判断探活导入失败是否源于旧 Cookie 失效（HTTP 400 / 未探测到有效已登录）。"""
    text = str(message or "")
    low = text.lower()
    has_400 = "400" in low or "未探测到有效已登录" in text
    has_hint = (
        "未探测到有效已登录" in text
        or "cookie" in low
        or "失效" in text
        or "过期" in text
    )
    return bool(has_400 and has_hint)

_SPECIAL_KEYS: dict[str, tuple[str, int, str]] = {
    "Enter": ("Enter", 13, "\r"),
    "Return": ("Enter", 13, "\r"),
    "Backspace": ("Backspace", 8, ""),
    "Tab": ("Tab", 9, ""),
    "Escape": ("Escape", 27, ""),
    "Delete": ("Delete", 46, ""),
    "ArrowLeft": ("ArrowLeft", 37, ""),
    "ArrowUp": ("ArrowUp", 38, ""),
    "ArrowRight": ("ArrowRight", 39, ""),
    "ArrowDown": ("ArrowDown", 40, ""),
    "Home": ("Home", 36, ""),
    "End": ("End", 35, ""),
    "PageUp": ("PageUp", 33, ""),
    "PageDown": ("PageDown", 34, ""),
    "Space": (" ", 32, " "),
}


def clamp_keepalive_interval(raw: object) -> int:
    try:
        val = int(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return DEFAULT_KEEPALIVE_INTERVAL_MINUTES
    return max(MIN_KEEPALIVE_INTERVAL_MINUTES, min(MAX_KEEPALIVE_INTERVAL_MINUTES, val))


def has_desktop_display() -> bool:
    """判断当前运行环境是否具备图形桌面窗口能力。"""
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(
        (os.getenv("DISPLAY") or "").strip()
        or (os.getenv("WAYLAND_DISPLAY") or "").strip()
    )


def _display_name_for_path(exe_path: str) -> str:
    lower = Path(exe_path).name.lower()
    if "edge" in lower:
        return "Microsoft Edge"
    if "brave" in lower:
        return "Brave"
    if "chromium" in lower or "playwright" in exe_path.lower():
        return "Chromium"
    if "chrome" in lower:
        return "Google Chrome"
    return Path(exe_path).name or "Chromium"


def find_browser_executable() -> tuple[str, str]:
    """跨平台查找可用的 Chromium/Chrome/Edge 浏览器可执行文件，返回 `(path, name)`。"""
    env_override = (os.getenv("AISTUDIO_BROWSER_EXECUTABLE") or "").strip()
    if env_override and Path(env_override).is_file():
        return env_override, _display_name_for_path(env_override)

    candidates: list[tuple[str, str]] = []
    if sys.platform == "win32":
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        local = os.environ.get("LOCALAPPDATA", "")
        raw_paths = [
            (str(Path(pf86) / "Microsoft/Edge/Application/msedge.exe"), "Microsoft Edge"),
            (str(Path(pf) / "Microsoft/Edge/Application/msedge.exe"), "Microsoft Edge"),
            (str(Path(pf) / "Google/Chrome/Application/chrome.exe"), "Google Chrome"),
            (str(Path(pf86) / "Google/Chrome/Application/chrome.exe"), "Google Chrome"),
            (str(Path(local) / "Google/Chrome/Application/chrome.exe"), "Google Chrome"),
            (str(Path(pf) / "BraveSoftware/Brave-Browser/Application/brave.exe"), "Brave"),
        ]
        for p, label in raw_paths:
            if p and Path(p).is_file():
                return p, label
        for cmd in ("msedge", "chrome", "brave", "chromium"):
            found = shutil.which(cmd)
            if found:
                return found, _display_name_for_path(found)
    elif sys.platform == "darwin":
        mac_paths = [
            ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "Google Chrome"),
            ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "Microsoft Edge"),
            ("/Applications/Chromium.app/Contents/MacOS/Chromium", "Chromium"),
            ("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser", "Brave"),
        ]
        for p, label in mac_paths:
            if Path(p).is_file():
                return p, label
        for cmd in ("google-chrome", "chromium", "microsoft-edge"):
            found = shutil.which(cmd)
            if found:
                return found, _display_name_for_path(found)
    else:
        for cmd in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "microsoft-edge",
            "microsoft-edge-stable",
            "brave-browser",
        ):
            found = shutil.which(cmd)
            if found:
                candidates.append((found, _display_name_for_path(found)))
        if candidates:
            return candidates[0]

        for cache_root in (
            Path.home() / ".cache/ms-playwright",
            Path("/root/.cache/ms-playwright"),
            Path("/ms-playwright"),
        ):
            if not cache_root.is_dir():
                continue
            for pat in (
                "chromium-*/chrome-linux/chrome",
                "chromium-*/chrome-linux64/chrome",
                "chromium_headless_shell-*/chrome-linux/headless_shell",
            ):
                matches = sorted(cache_root.glob(pat), reverse=True)
                for match in matches:
                    if match.is_file():
                        return str(match), "Chromium (Playwright)"

    return "", ""


def get_install_hint() -> str:
    """当环境未检测到浏览器二进制时给出的安装指导。"""
    if sys.platform == "win32":
        return "未检测到 Edge / Chrome，请安装 Microsoft Edge 或 Chrome，或设置 AISTUDIO_BROWSER_EXECUTABLE。"
    if sys.platform == "darwin":
        return "未检测到 Chrome / Edge / Chromium，请安装浏览器或在 .env 设置 AISTUDIO_BROWSER_EXECUTABLE。"
    return (
        "未在服务器检测到 Chrome/Chromium：Debian/Ubuntu 可执行 "
        "`apt-get update && apt-get install -y chromium fonts-noto-cjk`（"
        "或用 `--build-arg INSTALL_BROWSER=1` 构建 Docker 镜像，或设置 AISTUDIO_BROWSER_EXECUTABLE）。"
    )


def normalize_proxy_for_browser(raw: str | None) -> str:
    """规范化传递给 Chrome/Chromium `--proxy-server` 的代理地址。"""
    text = str(raw or "").strip()
    if not text or text.lower() in _DIRECT_PROXY_TOKENS:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    if text.lower().startswith("socks5h://"):
        text = "socks5://" + text[len("socks5h://") :]
    return text


def is_login_redirect_url(raw_url: str | None) -> bool:
    """判断 URL 是否已跳转到 Google 登录/欢迎页（未登录态）。"""
    url = str(raw_url or "").strip()
    if not url:
        return False
    return bool(
        re.search(
            r"accounts\.google\.com/.*(ServiceLogin|signin|AccountChooser|InteractiveLogin)",
            url,
            re.IGNORECASE,
        )
        or re.search(r"aistudio\.google\.com/welcome\b", url, re.IGNORECASE)
    )


def is_aistudio_logged_in_url(raw_url: str | None) -> bool:
    """判断 URL 是否位于已登录的 AI Studio 主站页面。"""
    url = str(raw_url or "").strip()
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if (parsed.hostname or "").lower() != "aistudio.google.com":
        return False
    return not is_login_redirect_url(url)


def has_core_login_cookies(cookies: list[dict[str, Any]]) -> bool:
    """校验 CDP 抓到的 Cookie 列表中是否同时包含核心会话和 SAPISID 凭据。"""
    names = {str(c.get("name") or "") for c in cookies}
    return bool((set(_CORE_SESSION_COOKIES) & names) and (set(_API_SID_COOKIES) & names))


def _cookies_fingerprint(cookies: list[dict[str, Any]]) -> str:
    pairs = sorted(
        f"{c.get('name')}={c.get('value')}"
        for c in cookies
        if c.get("name") and c.get("value")
    )
    return hashlib.sha256(";".join(pairs).encode("utf-8")).hexdigest()


def build_browser_command(
    executable: str,
    *,
    port: int,
    profile_dir: Path | str,
    mode: str,
    start_url: str = AI_STUDIO_URL,
    proxy_url: str | None = None,
) -> list[str]:
    """构建独立隔离浏览器进程命令行参数。"""
    args = [
        executable,
        f"--remote-debugging-port={int(port)}",
        f"--user-data-dir={profile_dir}",
        f"--window-size={CANVAS_WIDTH},{CANVAS_HEIGHT}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
    ]
    if sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0:
        args.extend(["--no-sandbox", "--disable-setuid-sandbox"])
    norm_proxy = normalize_proxy_for_browser(proxy_url)
    if norm_proxy:
        args.append(f"--proxy-server={norm_proxy}")
    if mode == "remote":
        args.extend(
            [
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                f"--user-agent={_build_remote_user_agent(executable)}",
            ]
        )
    args.append(start_url or AI_STUDIO_URL)
    return args


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _default_config_state() -> dict[str, Any]:
    return {
        "keepalive_enabled": True,
        "keepalive_interval_minutes": DEFAULT_KEEPALIVE_INTERVAL_MINUTES,
        "last_sync_at": 0.0,
        "last_sync_ok": None,
        "last_sync_message": "",
        "needs_manual_login": False,
        "imported_accounts": [],
        "last_fingerprint": "",
    }


def _default_imported_accounts_summary(accounts: list[Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for acc in accounts:
        items.append(
            {
                "id": getattr(acc, "id", ""),
                "name": getattr(acc, "name", ""),
                "email": getattr(acc, "email", None),
                "tier": getattr(acc, "tier", "Free") or "Free",
                "auth_user": getattr(acc, "auth_user", "0") or "0",
            }
        )
    return items


class EmbeddedBrowserManager:
    """管理内置隔离浏览器、远程交互控制及持久化 Profile 后台自动保活。"""

    def __init__(self) -> None:
        self._profile_lock = asyncio.Lock()
        self._cdp_lock = asyncio.Lock()

        self._proc: subprocess.Popen[bytes] | None = None
        self._port: int = 0
        self._mode: str = "auto"
        self._phase: str = "idle"
        self._current_url: str = ""
        self._cookie_count: int = 0
        self._has_login_creds: bool = False
        self._last_error: str = ""
        self._auto_close_on_login: bool = False
        self._monitor_task: asyncio.Task[None] | None = None
        self._recovery_task: asyncio.Task[None] | None = None
        self._shutting_down: bool = False
        self._ws: Any = None
        self._ws_url: str = ""
        self._seq: int = 10

        self._consecutive_failures: int = 0
        self._next_retry_at: float = 0.0

    # ------------------------------------------------------------------ paths & config

    @property
    def profile_dir(self) -> Path:
        return resolve_data_dir() / "browser_profile" / "default"

    @property
    def config_file(self) -> Path:
        return resolve_data_dir() / "embedded_browser.json"

    def profile_exists(self) -> bool:
        p = self.profile_dir
        if not p.is_dir():
            return False
        markers = (
            p / ".profile_ready",
            p / "Default" / "Cookies",
            p / "Default" / "Network" / "Cookies",
        )
        return any(m.is_file() for m in markers)

    def _load_state(self) -> dict[str, Any]:
        base = _default_config_state()
        cfg_path = self.config_file
        if not cfg_path.is_file():
            return base
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            return base
        if not isinstance(raw, dict):
            return base
        base["keepalive_enabled"] = bool(raw.get("keepalive_enabled", True))
        base["keepalive_interval_minutes"] = clamp_keepalive_interval(
            raw.get("keepalive_interval_minutes")
        )
        try:
            base["last_sync_at"] = float(raw.get("last_sync_at") or 0.0)
        except (ValueError, TypeError):
            base["last_sync_at"] = 0.0
        last_ok = raw.get("last_sync_ok")
        base["last_sync_ok"] = bool(last_ok) if isinstance(last_ok, bool) else None
        base["last_sync_message"] = str(raw.get("last_sync_message") or "")
        base["needs_manual_login"] = bool(raw.get("needs_manual_login", False))
        imp = raw.get("imported_accounts")
        base["imported_accounts"] = imp if isinstance(imp, list) else []
        base["last_fingerprint"] = str(raw.get("last_fingerprint") or "")
        return base

    def _save_state(self, updates: dict[str, Any]) -> dict[str, Any]:
        state = self._load_state()
        state.update(updates)
        state["keepalive_interval_minutes"] = clamp_keepalive_interval(
            state.get("keepalive_interval_minutes")
        )
        cfg_path = self.config_file
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(cfg_path)
        return state

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def get_status(self) -> dict[str, Any]:
        exe, bname = find_browser_executable()
        has_gui = has_desktop_display()
        state = self._load_state()
        running = self.is_running()
        phase = self._phase
        if not running and phase in ("starting", "waiting_login", "syncing"):
            phase = "idle"
        if state.get("needs_manual_login") and not running and phase == "idle":
            phase = "needs_manual_login"
        return {
            "available": bool(exe),
            "browser_name": bname,
            "browser_path": exe,
            "has_gui": has_gui,
            "desktop_managed": os.getenv("EGG_RELAY_DESKTOP", "").strip() == "1",
            "install_hint": "" if exe else get_install_hint(),
            "profile_dir": str(self.profile_dir),
            "profile_exists": self.profile_exists(),
            "running": running,
            "mode": self._mode if running else ("gui" if has_gui else "remote"),
            "phase": phase,
            "current_url": self._current_url if running else "",
            "cookie_count": self._cookie_count,
            "has_login_creds": self._has_login_creds,
            "needs_manual_login": bool(state.get("needs_manual_login", False)),
            "last_error": self._last_error,
            "keepalive_enabled": bool(state.get("keepalive_enabled", True)),
            "keepalive_interval_minutes": int(
                state.get("keepalive_interval_minutes", DEFAULT_KEEPALIVE_INTERVAL_MINUTES)
            ),
            "last_sync_at": float(state.get("last_sync_at") or 0.0),
            "last_sync_ok": state.get("last_sync_ok"),
            "last_sync_message": str(state.get("last_sync_message") or ""),
            "imported_accounts": list(state.get("imported_accounts") or []),
        }

    def set_keepalive_config(
        self,
        *,
        enabled: bool | None = None,
        interval_minutes: int | None = None,
    ) -> dict[str, Any]:
        patch: dict[str, Any] = {}
        if enabled is not None:
            patch["keepalive_enabled"] = bool(enabled)
        if interval_minutes is not None:
            patch["keepalive_interval_minutes"] = clamp_keepalive_interval(
                interval_minutes
            )
        if patch:
            self._save_state(patch)
        return self.get_status()

    def can_auto_recover(self, account: Any = None) -> bool:
        """判断当前是否具备通过内置浏览器持久化 Profile 自动重拉续期的条件。

        传入 `account`（AccountMeta、account_id 或 email）时按账号粒度校验归属：
        仅当 `embedded_browser.json` 中 `imported_accounts` 匹配该账号 id 或归一化 email 时返回 True；
        `imported_accounts` 为空时保守返回 False（无参调用仍保持全局可用判断）。
        """
        state = self._load_state()
        if not state.get("keepalive_enabled", True):
            return False
        if state.get("needs_manual_login"):
            return False
        if not self.profile_exists():
            return False
        exe, _ = find_browser_executable()
        if not exe:
            return False
        if account is None:
            return True

        imported = state.get("imported_accounts") or []
        if not isinstance(imported, list) or not imported:
            return False

        target_id = ""
        target_email = ""
        if isinstance(account, str):
            raw = account.strip()
            if not raw:
                return False
            if "@" in raw:
                target_email = raw.lower()
            else:
                target_id = raw
        elif isinstance(account, dict):
            target_id = str(account.get("id") or "").strip()
            target_email = str(account.get("email") or "").strip().lower()
        else:
            target_id = str(getattr(account, "id", "") or "").strip()
            target_email = str(getattr(account, "email", "") or "").strip().lower()

        if not target_id and not target_email:
            return False

        for item in imported:
            if not isinstance(item, dict):
                continue
            imp_id = str(item.get("id") or "").strip()
            imp_email = str(item.get("email") or "").strip().lower()
            if target_id and imp_id and imp_id == target_id:
                return True
            if target_email and imp_email and imp_email == target_email:
                return True
        return False

    def trigger_background_recovery(
        self,
        *,
        account_service: AccountService | None,
        rotator: AccountRotator | None,
        client: Any,
    ) -> bool:
        """非阻塞触发一次后台重拉续期任务（若已在运行或处于退避期则安全跳过）。"""
        if self._shutting_down:
            return False
        if account_service is None or not self.can_auto_recover():
            return False
        if self.is_running() or self._profile_lock.locked():
            return False
        if self._next_retry_at and time.time() < self._next_retry_at:
            return False
        existing = self._recovery_task
        if existing is not None and not existing.done():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        async def _runner() -> None:
            with contextlib.suppress(Exception):
                await self.run_keepalive_tick(
                    account_service=account_service,
                    rotator=rotator,
                    client=client,
                )

        self._recovery_task = loop.create_task(_runner())
        return True

    # ------------------------------------------------------------------ process & CDP helpers

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None or proc.poll() is not None:
            return
        if os.name == "nt":
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=8,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
        else:
            with contextlib.suppress(Exception):
                import signal

                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        with contextlib.suppress(Exception):
            proc.wait(timeout=4.0)
        if proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=2.0)

    def _spawn_browser(
        self,
        exe: str,
        *,
        port: int,
        mode: str,
        start_url: str,
    ) -> subprocess.Popen[bytes]:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        cmd = build_browser_command(
            exe,
            port=port,
            profile_dir=self.profile_dir,
            mode=mode,
            start_url=start_url,
            proxy_url=settings.proxy_url,
        )
        kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen(cmd, **kwargs)

    @staticmethod
    async def _wait_cdp_targets(port: int, timeout_sec: float = 15.0) -> list[dict[str, Any]]:
        import httpx

        deadline = time.monotonic() + timeout_sec
        base = f"http://127.0.0.1:{port}"
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            while time.monotonic() < deadline:
                try:
                    r = await client.get(f"{base}/json/list")
                    if r.status_code == 200:
                        items = r.json()
                        if isinstance(items, list):
                            pages = [
                                t
                                for t in items
                                if isinstance(t, dict)
                                and t.get("type") == "page"
                                and t.get("webSocketDebuggerUrl")
                            ]
                            if pages:
                                return pages
                except Exception:
                    pass
                await asyncio.sleep(0.35)
        raise RuntimeError("内置浏览器启动超时，未能连接到 CDP 调试端口")

    async def _close_ws(self) -> None:
        ws = self._ws
        self._ws = None
        self._ws_url = ""
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    async def _ensure_page_ws(self) -> Any:
        import httpx
        import websockets

        if not self.is_running() or not self._port:
            raise RuntimeError("内置浏览器当前未运行")

        if self._ws is not None:
            closed = getattr(self._ws, "closed", False)
            state = getattr(self._ws, "state", None)
            is_open = not closed and (state is None or str(state).endswith("OPEN") or getattr(state, "name", "") == "OPEN")
            if is_open:
                return self._ws
            await self._close_ws()

        async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
            r = await client.get(f"http://127.0.0.1:{self._port}/json/list")
            r.raise_for_status()
            items = r.json()

        pages = [
            t
            for t in (items if isinstance(items, list) else [])
            if isinstance(t, dict)
            and t.get("type") == "page"
            and t.get("webSocketDebuggerUrl")
        ]
        if not pages:
            raise RuntimeError("未找到可用的浏览器页面标签")

        preferred = next(
            (
                t
                for t in pages
                if not str(t.get("url") or "").startswith(("devtools://", "chrome-extension://"))
            ),
            pages[0],
        )
        ws_url = str(preferred["webSocketDebuggerUrl"])
        if preferred.get("url"):
            self._current_url = str(preferred["url"])
        self._ws = await websockets.connect(ws_url, max_size=64 * 1024 * 1024)
        self._ws_url = ws_url
        return self._ws

    async def _cdp_call(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        async with self._cdp_lock:
            last_exc: Exception | None = None
            for _ in range(2):
                try:
                    ws = await self._ensure_page_ws()
                    self._seq += 1
                    seq = self._seq
                    return await cdp_client._call(ws, method, params, seq)
                except Exception as exc:
                    last_exc = exc
                    await self._close_ws()
            raise RuntimeError(f"CDP 调用 {method} 失败: {last_exc}") from last_exc

    async def _read_active_url(self) -> str:
        try:
            res = await self._cdp_call("Runtime.evaluate", {"expression": "window.location.href"})
            val = ((res.get("result") or {}).get("value")) if isinstance(res, dict) else None
            if isinstance(val, str) and val:
                self._current_url = val
                return val
        except Exception:
            pass
        return self._current_url

    async def _read_filtered_cookies(self) -> list[dict[str, Any]]:
        res = await self._cdp_call("Storage.getCookies", {})
        raw = res.get("cookies") if isinstance(res, dict) else None
        return cdp_client._filter(raw or [], ("google.com", "googleusercontent.com"))

    # ------------------------------------------------------------------ cookie import helper

    async def _import_cookies_snapshot(
        self,
        cookies: list[dict[str, Any]],
        *,
        account_service: AccountService,
        rotator: AccountRotator | None,
        client: Any,
        trigger: str,
    ) -> dict[str, Any]:
        from aistudio_api.application.account_orchestrator import (
            purge_existing_unusable_accounts,
        )
        from aistudio_api.infrastructure.account.cookie_parser import (
            format_probe_failure_detail,
            parse_cookie_string,
            probe_google_accounts_infinite,
        )

        raw_json = json.dumps(cookies, ensure_ascii=False)
        diag: dict[str, object] = {}
        try:
            probed = await probe_google_accounts_infinite(raw_json, diagnostics=diag)
        except TypeError:
            probed = await probe_google_accounts_infinite(raw_json)
        if not probed:
            raise RuntimeError(format_probe_failure_detail(diag))

        storage_state = parse_cookie_string(raw_json)
        had_active = account_service.get_active_account() is not None
        cid = f"cookie_{secrets.token_hex(4)}"
        metas = account_service.batch_import_accounts(
            probed_list=probed,
            storage_state=storage_state,
            prefix="Google Account",
            cookie_id=cid,
        )
        if rotator is not None:
            dirty_session_reset = False
            for meta in metas:
                rotator.add_account(meta.id)
                if trigger == "定时保活":
                    st = rotator.get_account_stats(meta.id)
                    if st is not None and (
                        getattr(st, "session_expired", False)
                        or getattr(st, "last_session_expired", 0.0)
                    ):
                        st.session_expired = False
                        st.last_session_expired = 0.0
                        dirty_session_reset = True
                else:
                    rotator.clear_cooldown(meta.id)
            if dirty_session_reset and hasattr(rotator, "save_state"):
                rotator.save_state()

        await purge_existing_unusable_accounts(
            probe_sessions=False,
            account_service=account_service,
            rotator=rotator,
            client=client,
        )

        active_account = account_service.get_active_account()
        imported_ids = {m.id for m in metas}
        reload_id = (
            metas[0].id
            if not had_active and metas
            else active_account.id
            if active_account is not None and active_account.id in imported_ids
            else None
        )
        if reload_id is not None and client is not None:
            session = getattr(client, "session", None)
            if session is not None:
                await account_service.activate_account(reload_id, session)

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        (self.profile_dir / ".profile_ready").write_text(
            str(time.time()), encoding="utf-8"
        )
        summary = _default_imported_accounts_summary(metas)
        msg = f"已从内置浏览器（{trigger}）同步并导入 {len(metas)} 个账号"
        self._save_state(
            {
                "last_sync_at": time.time(),
                "last_sync_ok": True,
                "last_sync_message": msg,
                "needs_manual_login": False,
                "imported_accounts": summary,
                "last_fingerprint": _cookies_fingerprint(cookies),
            }
        )
        self._consecutive_failures = 0
        self._next_retry_at = 0.0
        logger.info("内置浏览器导入账号成功: count=%d, trigger=%s", len(metas), trigger)
        return {"imported_count": len(metas), "accounts": summary, "message": msg}

    # ------------------------------------------------------------------ interactive lifecycle

    async def start(
        self,
        *,
        mode: str = "auto",
        url: str | None = None,
        auto_close_on_login: bool = False,
    ) -> dict[str, Any]:
        exe, _ = find_browser_executable()
        if not exe:
            hint = get_install_hint()
            self._last_error = hint
            self._phase = "error"
            raise RuntimeError(hint)

        req_mode = str(mode or "auto").strip().lower()
        if req_mode not in ("auto", "gui", "remote"):
            raise ValueError("mode 仅支持 auto、gui 或 remote")
        resolved_mode = ("gui" if has_desktop_display() else "remote") if req_mode == "auto" else req_mode
        if resolved_mode == "gui" and not has_desktop_display():
            resolved_mode = "remote"

        target_url = str(url or AI_STUDIO_URL).strip() or AI_STUDIO_URL
        if not target_url.lower().startswith(("http://", "https://")):
            target_url = AI_STUDIO_URL

        async with self._profile_lock:
            if self.is_running():
                return self.get_status()
            self._last_error = ""
            self._phase = "starting"
            self._mode = resolved_mode
            self._auto_close_on_login = bool(auto_close_on_login)
            port = _find_free_port()
            proc = self._spawn_browser(
                exe,
                port=port,
                mode=resolved_mode,
                start_url=target_url,
            )
            self._proc = proc
            self._port = port
            self._current_url = target_url
            try:
                pages = await self._wait_cdp_targets(port, timeout_sec=15.0)
                self._current_url = str(pages[0].get("url") or target_url)
                self._phase = "waiting_login"
                self._save_state({"needs_manual_login": False})
                self._start_monitor_task()
            except Exception as exc:
                self._last_error = str(exc)
                self._phase = "error"
                await self._stop_locked()
                raise
            return self.get_status()

    def _start_monitor_task(self) -> None:
        if self._monitor_task is not None and not self._monitor_task.done():
            self._monitor_task.cancel()
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def _stop_locked(self) -> None:
        if self._monitor_task is not None and not self._monitor_task.done():
            self._monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._monitor_task
        self._monitor_task = None
        await self._close_ws()
        proc = self._proc
        self._proc = None
        self._port = 0
        self._terminate_proc(proc)

    async def stop(self) -> dict[str, Any]:
        async with self._profile_lock:
            await self._stop_locked()
            if self._phase in ("starting", "waiting_login", "syncing"):
                self._phase = "idle"
            return self.get_status()

    async def shutdown(self) -> None:
        self._shutting_down = True
        recovery_task = self._recovery_task
        self._recovery_task = None
        if recovery_task is not None and not recovery_task.done():
            recovery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await recovery_task
        await self.stop()

    async def _monitor_loop(self) -> None:
        from aistudio_api.api.state import runtime_state

        while self.is_running():
            try:
                await asyncio.sleep(2.0)
                if not self.is_running():
                    break
                cur_url = await self._read_active_url()
                cookies = await self._read_filtered_cookies()
                self._cookie_count = len(cookies)
                self._has_login_creds = has_core_login_cookies(cookies)
                if not (is_aistudio_logged_in_url(cur_url) and self._has_login_creds):
                    continue
                fp = _cookies_fingerprint(cookies)
                state = self._load_state()
                svc = runtime_state.account_service
                if svc is None:
                    continue
                has_accounts = len(svc.list_accounts()) > 0
                if fp == state.get("last_fingerprint") and has_accounts and state.get("last_sync_ok"):
                    self._phase = "logged_in"
                    continue

                self._phase = "syncing"
                await self._import_cookies_snapshot(
                    cookies,
                    account_service=svc,
                    rotator=runtime_state.rotator,
                    client=runtime_state.client,
                    trigger="交互登录",
                )
                self._phase = "logged_in"
                if self._auto_close_on_login:
                    asyncio.create_task(self.stop())
                    return
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._last_error = str(exc)
                logger.debug("内置浏览器监控轮询: %s", exc)

    # ------------------------------------------------------------------ remote canvas interaction

    async def capture_screenshot(self) -> bytes:
        res = await self._cdp_call(
            "Page.captureScreenshot",
            {"format": "jpeg", "quality": 75},
        )
        data = res.get("data") if isinstance(res, dict) else ""
        if not isinstance(data, str) or not data:
            raise RuntimeError("未能获取浏览器画面帧")
        with contextlib.suppress(Exception):
            await self._read_active_url()
        return base64.b64decode(data)

    async def dispatch_input(self, action: dict[str, Any]) -> dict[str, Any]:
        kind = str(action.get("type") or "").strip().lower()
        if kind == "click":
            x = float(action.get("x") or 0)
            y = float(action.get("y") or 0)
            btn = "right" if str(action.get("button") or "").lower() == "right" else "left"
            await self._cdp_call(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": x, "y": y, "button": btn, "clickCount": 1},
            )
            await self._cdp_call(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": x, "y": y, "button": btn, "clickCount": 1},
            )
        elif kind == "move":
            await self._cdp_call(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": float(action.get("x") or 0), "y": float(action.get("y") or 0)},
            )
        elif kind == "wheel":
            await self._cdp_call(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseWheel",
                    "x": float(action.get("x") or CANVAS_WIDTH / 2),
                    "y": float(action.get("y") or CANVAS_HEIGHT / 2),
                    "deltaX": 0,
                    "deltaY": float(action.get("delta_y") or 0),
                },
            )
        elif kind == "insert_text":
            text = str(action.get("text") or "")
            if text:
                await self._cdp_call("Input.insertText", {"text": text})
        elif kind == "key":
            raw_key = str(action.get("key") or "").strip()
            if raw_key:
                key_name, vk, txt = _SPECIAL_KEYS.get(
                    raw_key, (raw_key, ord(raw_key[0].upper()) if len(raw_key) == 1 else 0, raw_key if len(raw_key) == 1 else "")
                )
                await self._cdp_call(
                    "Input.dispatchKeyEvent",
                    {"type": "rawKeyDown", "key": key_name, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk},
                )
                if txt:
                    await self._cdp_call(
                        "Input.dispatchKeyEvent",
                        {"type": "char", "text": txt, "key": key_name},
                    )
                await self._cdp_call(
                    "Input.dispatchKeyEvent",
                    {"type": "keyUp", "key": key_name, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk},
                )
        elif kind == "goto":
            url = str(action.get("url") or "").strip()
            if not url.lower().startswith(("http://", "https://")):
                raise ValueError("仅支持 http:// 或 https:// 地址跳转")
            await self._cdp_call("Page.navigate", {"url": url})
            self._current_url = url
        elif kind == "back":
            await self._cdp_call("Runtime.evaluate", {"expression": "history.back()"})
        elif kind == "reload":
            await self._cdp_call("Page.reload", {})
        else:
            raise ValueError(f"不支持的交互动作: {kind}")
        return {"ok": True, "current_url": self._current_url}

    # ------------------------------------------------------------------ headless refresh & auto-keepalive

    async def _headless_refresh_and_import(
        self,
        *,
        account_service: AccountService,
        rotator: AccountRotator | None,
        client: Any,
        trigger: str,
    ) -> dict[str, Any]:
        import httpx
        import websockets

        exe, _ = find_browser_executable()
        if not exe:
            raise RuntimeError(get_install_hint())
        if not self.profile_exists():
            raise RuntimeError("尚无内置浏览器登录会话，请先打开内置浏览器登录一次")

        port = _find_free_port()
        proc: subprocess.Popen[bytes] | None = None
        ws = None
        try:
            proc = self._spawn_browser(
                exe,
                port=port,
                mode="remote",
                start_url=AI_STUDIO_URL,
            )
            pages = await self._wait_cdp_targets(port, timeout_sec=15.0)
            ws_url = str(pages[0]["webSocketDebuggerUrl"])
            ws = await websockets.connect(ws_url, max_size=64 * 1024 * 1024)

            seq = 1
            async def _call(m: str, p: dict[str, Any] | None = None) -> dict[str, Any]:
                nonlocal seq
                seq += 1
                return await cdp_client._call(ws, m, p, seq)

            async def _wait_page_ready(wait_sec: float) -> str:
                deadline = time.monotonic() + wait_sec
                url_seen = ""
                while time.monotonic() < deadline:
                    with contextlib.suppress(Exception):
                        r_url = await _call("Runtime.evaluate", {"expression": "window.location.href"})
                        url_seen = str(((r_url.get("result") or {}).get("value")) or "")
                        r_rs = await _call("Runtime.evaluate", {"expression": "document.readyState"})
                        rs = str(((r_rs.get("result") or {}).get("value")) or "")
                        if is_login_redirect_url(url_seen):
                            return url_seen
                        if is_aistudio_logged_in_url(url_seen) and rs == "complete":
                            return url_seen
                    await asyncio.sleep(0.5)
                if not url_seen:
                    with contextlib.suppress(Exception):
                        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as hc:
                            lst = (await hc.get(f"http://127.0.0.1:{port}/json/list")).json()
                            if isinstance(lst, list) and lst:
                                url_seen = str(lst[0].get("url") or "")
                return url_seen

            async def _trigger_native_refresh() -> str:
                # 通过 CDP 原生导航至 accounts.google.com/RotateCookiesPage 触发同源 Cookie/DBSC 续期，
                # 再回到 AI Studio 页面等待就绪，彻底避免跨域 POST 被 CORS 预检静默拦截。
                with contextlib.suppress(Exception):
                    await _call("Page.navigate", {"url": ROTATE_COOKIES_PAGE_URL})
                await asyncio.sleep(1.5)
                with contextlib.suppress(Exception):
                    await _call("Page.navigate", {"url": AI_STUDIO_URL})
                return await _wait_page_ready(8.0)

            async def _grab_filtered_cookies() -> list[dict[str, Any]]:
                raw_res = await _call("Storage.getCookies", {})
                return cdp_client._filter(
                    (raw_res.get("cookies") if isinstance(raw_res, dict) else None) or [],
                    ("google.com", "googleusercontent.com"),
                )

            final_url = await _wait_page_ready(14.0)
            # 若首次出现登录重定向，重试导航一次，避免代理瞬时抖动永久写入 needs_manual_login
            if is_login_redirect_url(final_url):
                await asyncio.sleep(1.5)
                with contextlib.suppress(Exception):
                    await _call("Page.navigate", {"url": AI_STUDIO_URL})
                final_url = await _wait_page_ready(8.0)

            if is_login_redirect_url(final_url):
                msg = "内置浏览器 Google 登录态已退出，请重新打开内置浏览器登录一次"
                self._save_state(
                    {
                        "last_sync_at": time.time(),
                        "last_sync_ok": False,
                        "last_sync_message": msg,
                        "needs_manual_login": True,
                    }
                )
                self._phase = "needs_manual_login"
                self._last_error = msg
                raise RuntimeError(msg)

            await _trigger_native_refresh()
            await asyncio.sleep(2.0)
            cookies = await _grab_filtered_cookies()
            self._cookie_count = len(cookies)
            self._has_login_creds = has_core_login_cookies(cookies)
            if not self._has_login_creds:
                msg = "未从内置浏览器读取到核心登录凭据，请重新登录"
                self._save_state(
                    {
                        "last_sync_at": time.time(),
                        "last_sync_ok": False,
                        "last_sync_message": msg,
                        "needs_manual_login": True,
                    }
                )
                raise RuntimeError(msg)

            try:
                return await self._import_cookies_snapshot(
                    cookies,
                    account_service=account_service,
                    rotator=rotator,
                    client=client,
                    trigger=trigger,
                )
            except Exception as first_exc:
                if not _is_stale_probe_error(str(first_exc)):
                    raise
                # 陈旧 Cookie 探测失败时先执行真实页面重载并等待就绪，再触发原生 Cookie 刷新与重抓重试
                with contextlib.suppress(Exception):
                    await _call("Page.reload", {"ignoreCache": True})
                await _wait_page_ready(8.0)
                refreshed_url = await _trigger_native_refresh()
                await asyncio.sleep(2.5)
                recheck_url = refreshed_url
                with contextlib.suppress(Exception):
                    r_url = await _call("Runtime.evaluate", {"expression": "window.location.href"})
                    evaluated_url = str(((r_url.get("result") or {}).get("value")) or "")
                    if evaluated_url:
                        recheck_url = evaluated_url
                if is_login_redirect_url(recheck_url):
                    msg = "内置浏览器 Google 登录态已退出，请重新打开内置浏览器登录一次"
                    self._save_state(
                        {
                            "last_sync_at": time.time(),
                            "last_sync_ok": False,
                            "last_sync_message": msg,
                            "needs_manual_login": True,
                        }
                    )
                    self._phase = "needs_manual_login"
                    self._last_error = msg
                    raise RuntimeError(msg) from first_exc
                cookies = await _grab_filtered_cookies()
                self._cookie_count = len(cookies)
                self._has_login_creds = has_core_login_cookies(cookies)
                if not self._has_login_creds:
                    raise
                return await self._import_cookies_snapshot(
                    cookies,
                    account_service=account_service,
                    rotator=rotator,
                    client=client,
                    trigger=trigger,
                )
        finally:
            if ws is not None:
                # 先通过 CDP Browser.close 请求浏览器正常退出，让 SQLite Cookie/DBSC 状态落盘后再关闭连接与兜底强杀。
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(
                        cdp_client._call(ws, "Browser.close", None, 999999),
                        timeout=2.0,
                    )
                with contextlib.suppress(Exception):
                    await ws.close()
            if proc is not None and proc.poll() is None and callable(getattr(proc, "wait", None)):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(proc.wait, timeout=3.0)
            self._terminate_proc(proc)

    async def sync_now(
        self,
        account_service: AccountService,
        rotator: AccountRotator | None,
        client: Any,
        *,
        trigger: str = "手动抓取",
    ) -> dict[str, Any]:
        """立即从当前交互浏览器（或持久化 Profile 无头会话）采集并同步 Cookie。"""
        if self.is_running():
            cookies = await self._read_filtered_cookies()
            self._cookie_count = len(cookies)
            self._has_login_creds = has_core_login_cookies(cookies)
            if not self._has_login_creds:
                raise RuntimeError("当前内置浏览器尚未获取到核心登录凭据，请先登录 AI Studio")
            res = await self._import_cookies_snapshot(
                cookies,
                account_service=account_service,
                rotator=rotator,
                client=client,
                trigger=trigger,
            )
            self._phase = "logged_in"
            return res

        async with self._profile_lock:
            return await self._headless_refresh_and_import(
                account_service=account_service,
                rotator=rotator,
                client=client,
                trigger=trigger,
            )

    @staticmethod
    def _evaluate_keepalive_trigger(
        account_service: AccountService,
        rotator: AccountRotator | None,
        state: dict[str, Any],
        now: float,
    ) -> tuple[bool, str]:
        accounts = account_service.list_accounts()
        server_empty = len(accounts) == 0
        has_expired = False
        has_cooldown = False
        if rotator is not None:
            for acc in accounts:
                st = rotator.get_account_stats(acc.id)
                if st is None:
                    continue
                if bool(getattr(st, "session_expired", False)):
                    has_expired = True
                daily_models = getattr(st, "daily_models", None) or {}
                if float(getattr(st, "restricted_until", 0.0) or 0.0) > now or any(
                    float(getattr(m, "cooldown_until", 0.0) or 0.0) > now
                    for m in daily_models.values()
                ):
                    has_cooldown = True

        interval_sec = clamp_keepalive_interval(state.get("keepalive_interval_minutes")) * 60
        last_sync_at = float(state.get("last_sync_at") or 0.0)
        proactive_due = (not has_cooldown) and last_sync_at > 0 and (now - last_sync_at >= interval_sec)

        if not (server_empty or has_expired or proactive_due):
            return False, "up_to_date"
        trigger = "空池自愈" if server_empty else ("失效重拉" if has_expired else "定时保活")
        return True, trigger

    async def run_keepalive_tick(
        self,
        account_service: AccountService | None,
        rotator: AccountRotator | None,
        client: Any,
    ) -> dict[str, Any]:
        """后台巡检（每 60s 调一次），按需无头唤醒持久化 Profile 并重拉 Cookie。"""
        if self._shutting_down:
            return {"skipped": True, "reason": "shutting_down"}
        if account_service is None:
            return {"skipped": True, "reason": "no_service"}
        state = self._load_state()
        if not state.get("keepalive_enabled", True):
            return {"skipped": True, "reason": "disabled"}
        exe, _ = find_browser_executable()
        if not exe:
            return {"skipped": True, "reason": "no_browser"}
        if not self.profile_exists():
            return {"skipped": True, "reason": "no_profile"}
        if state.get("needs_manual_login"):
            return {"skipped": True, "reason": "needs_manual_login"}
        if self.is_running():
            return {"skipped": True, "reason": "interactive_running"}
        now = time.time()
        if self._next_retry_at and now < self._next_retry_at:
            return {"skipped": True, "reason": "backoff"}

        should_run, reason_or_trigger = self._evaluate_keepalive_trigger(
            account_service, rotator, state, now
        )
        if not should_run:
            return {"skipped": True, "reason": reason_or_trigger}

        async with self._profile_lock:
            if self._shutting_down:
                return {"skipped": True, "reason": "shutting_down"}
            if self.is_running():
                return {"skipped": True, "reason": "interactive_running"}
            state = self._load_state()
            if not state.get("keepalive_enabled", True):
                return {"skipped": True, "reason": "disabled"}
            if not self.profile_exists():
                return {"skipped": True, "reason": "no_profile"}
            if state.get("needs_manual_login"):
                return {"skipped": True, "reason": "needs_manual_login"}
            now = time.time()
            if self._next_retry_at and now < self._next_retry_at:
                return {"skipped": True, "reason": "backoff"}
            should_run, trigger = self._evaluate_keepalive_trigger(
                account_service, rotator, state, now
            )
            if not should_run:
                return {"skipped": True, "reason": trigger}
            try:
                res = await self._headless_refresh_and_import(
                    account_service=account_service,
                    rotator=rotator,
                    client=client,
                    trigger=trigger,
                )
                return {"skipped": False, **res}
            except Exception as exc:
                self._last_error = str(exc)
                cur = self._load_state()
                if not cur.get("needs_manual_login"):
                    self._consecutive_failures += 1
                    delay = min(1800, 300 * (2 ** (self._consecutive_failures - 1)))
                    self._next_retry_at = time.time() + delay
                    self._save_state(
                        {
                            "last_sync_at": time.time(),
                            "last_sync_ok": False,
                            "last_sync_message": f"{trigger}失败: {exc}",
                        }
                    )
                return {"skipped": False, "ok": False, "error": str(exc)}


embedded_browser_manager = EmbeddedBrowserManager()

__all__ = [
    "AI_STUDIO_URL",
    "CANVAS_HEIGHT",
    "CANVAS_WIDTH",
    "EmbeddedBrowserManager",
    "build_browser_command",
    "clamp_keepalive_interval",
    "embedded_browser_manager",
    "find_browser_executable",
    "get_install_hint",
    "has_core_login_cookies",
    "has_desktop_display",
    "is_aistudio_logged_in_url",
    "is_login_redirect_url",
    "normalize_proxy_for_browser",
]
