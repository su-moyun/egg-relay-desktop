"""System tray integration for the Egg Relay desktop app (pystray + Pillow).

Runs ``pystray.Icon.run()`` on a daemon thread and offers a Chinese menu for
non-technical users. All callbacks are injected by :mod:`egg_relay_desktop.app`.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from pathlib import Path
from typing import Any, Callable

from .constants import APP_NAME, APP_SLUG
from .paths import AppPaths, resolve_app_paths

_LOGGER = logging.getLogger(__name__)


class TrayController:
    """Create and manage the Egg Relay tray icon."""

    def __init__(
        self,
        paths: AppPaths | None = None,
        *,
        on_open_hub: Callable[[], Any] | None = None,
        on_open_admin: Callable[[], Any] | None = None,
        on_login_webview: Callable[[], Any] | None = None,
        on_login_edge: Callable[[], Any] | None = None,
        on_toggle_tunnel: Callable[[], Any] | None = None,
        on_open_data_folder: Callable[[], Any] | None = None,
        on_exit: Callable[[], Any] | None = None,
        tunnel_active: bool = False,
    ) -> None:
        self.paths = paths or resolve_app_paths()
        self.on_open_hub = on_open_hub
        self.on_open_admin = on_open_admin
        self.on_login_webview = on_login_webview
        self.on_login_edge = on_login_edge
        self.on_toggle_tunnel = on_toggle_tunnel
        self.on_open_data_folder = on_open_data_folder
        self.on_exit = on_exit
        self._tunnel_active = bool(tunnel_active)

        self._lock = threading.RLock()
        self._icon: Any = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ properties

    @property
    def running(self) -> bool:
        with self._lock:
            return bool(
                self._icon is not None
                and self._thread is not None
                and self._thread.is_alive()
            )

    @property
    def tunnel_active(self) -> bool:
        return self._tunnel_active

    # ------------------------------------------------------------------ icon image

    def _load_image(self) -> Any:
        from PIL import Image, ImageDraw

        for candidate in (self.paths.icon_png, self.paths.icon_ico):
            if candidate is None:
                continue
            try:
                if candidate.is_file():
                    with Image.open(candidate) as image:
                        return image.convert("RGBA").copy()
            except Exception:  # noqa: BLE001
                continue
        # Fallback: simple blue tile with a white egg (no assets required).
        size = 64
        image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((1, 1, size - 2, size - 2), radius=14, fill=(37, 99, 235, 255))
        draw.ellipse((18, 9, 46, 55), fill=(255, 255, 255, 255))
        return image

    # ------------------------------------------------------------------ menu

    def _wrap(self, callback: Callable[[], Any] | None) -> Callable[..., None]:
        def _handler(_icon: Any = None, _item: Any = None) -> None:
            if callback is None:
                return
            try:
                callback()
            except Exception:  # noqa: BLE001 - tray actions must never crash
                _LOGGER.exception("托盘菜单操作失败")

        return _handler

    def _tunnel_label(self, _item: Any = None) -> str:
        return "停止公网隧道" if self._tunnel_active else "开启公网隧道"

    def build_menu(self) -> Any:
        """Build the pystray menu (requires pystray)."""
        import pystray

        separator = pystray.Menu.SEPARATOR
        return pystray.Menu(
            pystray.MenuItem(
                "打开快捷助手主页", self._wrap(self.on_open_hub), default=True
            ),
            pystray.MenuItem(
                "打开统一 Web 控制台 (/admin)", self._wrap(self.on_open_admin)
            ),
            separator,
            pystray.MenuItem(
                "添加 Google 账号（内嵌登录）", self._wrap(self.on_login_webview)
            ),
            pystray.MenuItem(
                "添加 Google 账号（Edge 自动导入）", self._wrap(self.on_login_edge)
            ),
            separator,
            pystray.MenuItem(self._tunnel_label, self._wrap(self.on_toggle_tunnel)),
            pystray.MenuItem("打开数据与日志目录", self._wrap(self.on_open_data_folder)),
            separator,
            pystray.MenuItem("彻底退出 Egg Relay", self._wrap(self.on_exit)),
        )

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> bool:
        """Create the icon and run ``icon.run()`` on a background daemon thread."""
        with self._lock:
            if self._icon is not None:
                return True
            try:
                import pystray
            except ImportError as exc:
                _LOGGER.warning("pystray 不可用，跳过系统托盘: %s", exc)
                return False
            try:
                icon = pystray.Icon(
                    APP_SLUG,
                    self._load_image(),
                    APP_NAME,
                    self.build_menu(),
                )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning("创建系统托盘失败: %s", exc)
                return False
            thread = threading.Thread(
                target=self._run_icon,
                args=(icon,),
                name="egg-relay-tray",
                daemon=True,
            )
            self._icon = icon
            self._thread = thread
            thread.start()
            return True

    @staticmethod
    def _run_icon(icon: Any) -> None:
        try:
            icon.run()
        except Exception:  # noqa: BLE001 - headless/unsupported session
            _LOGGER.exception("系统托盘线程异常退出")

    def set_tunnel_active(self, active: bool) -> None:
        """Update the dynamic tunnel menu label."""
        changed = bool(active) != self._tunnel_active
        self._tunnel_active = bool(active)
        icon = self._icon
        if changed and icon is not None:
            updater = getattr(icon, "update_menu", None)
            if callable(updater):
                with contextlib.suppress(Exception):
                    updater()

    def notify(self, message: str, title: str = APP_NAME) -> None:
        """Best-effort desktop notification through the tray icon."""
        icon = self._icon
        if icon is None:
            return
        notifier = getattr(icon, "notify", None)
        if callable(notifier):
            with contextlib.suppress(Exception):
                notifier(message, title)

    def stop(self, timeout: float = 3.0) -> None:
        """Safely stop the tray icon and join its thread."""
        with self._lock:
            icon = self._icon
            thread = self._thread
            self._icon = None
            self._thread = None
        if icon is not None:
            with contextlib.suppress(Exception):
                icon.stop()
        if (
            thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ):
            thread.join(timeout=max(0.1, float(timeout)))

    def __enter__(self) -> TrayController:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.stop()
        return False
