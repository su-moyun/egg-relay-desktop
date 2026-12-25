"""浏览器调试与内置隔离浏览器管理包。"""

from __future__ import annotations

from aistudio_api.infrastructure.browser.embedded_browser import (
    EmbeddedBrowserManager,
    embedded_browser_manager,
)

__all__ = ["EmbeddedBrowserManager", "embedded_browser_manager"]
