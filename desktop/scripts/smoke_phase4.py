"""Phase 4 smoke test: RelaySupervisor + HubServer start and serve HTML/state.

Uses a temporary EGG_RELAY_DATA_DIR so nothing is written into the repository.
Run with:
    python desktop/scripts/smoke_phase4.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

DESKTOP_SRC = Path(__file__).resolve().parent.parent / "src"
if str(DESKTOP_SRC) not in sys.path:
    sys.path.insert(0, str(DESKTOP_SRC))

import httpx  # noqa: E402

from egg_relay_desktop.config_init import DesktopSettings  # noqa: E402
from egg_relay_desktop.hub_server import HubServer  # noqa: E402
from egg_relay_desktop.paths import resolve_app_paths  # noqa: E402
from egg_relay_desktop.supervisor import RelaySupervisor  # noqa: E402


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="egg-relay-phase4-smoke-") as temp_dir:
        os.environ["EGG_RELAY_DATA_DIR"] = temp_dir
        paths = resolve_app_paths()
        settings = DesktopSettings(proxy_mode="direct")
        supervisor = RelaySupervisor(paths, settings=settings, startup_timeout=45.0)
        hub = None
        try:
            supervisor.start()
            hub = HubServer(paths, supervisor, settings=settings)
            hub.start()
            base = hub.base_url
            with httpx.Client(trust_env=False, timeout=6.0) as client:
                html = client.get(f"{base}/")
                assert html.status_code == 200, html.status_code
                assert "Egg Relay 快捷助手" in html.text
                assert f'const HUB_TOKEN = "{hub.token}";' in html.text

                unauthorized = client.get(f"{base}/api/desktop/state")
                assert unauthorized.status_code == 401

                state_resp = client.get(
                    f"{base}/api/desktop/state",
                    headers={"X-Egg-Desktop-Token": hub.token},
                )
                assert state_resp.status_code == 200, state_resp.text
                state = state_resp.json()
                assert state["ok"] is True
                assert state["services"]["running"] is True
                assert state["services"]["ai_healthy"] is True
                assert state["services"]["gateway_healthy"] is True
                assert state["local_api_url"].endswith("/v1")
                assert state["accounts"] == []
            print(
                json.dumps(
                    {
                        "ok": True,
                        "hub_url": base,
                        "ai_port": supervisor.ai_port,
                        "gateway_port": supervisor.gateway_port,
                        "local_api_url": state["local_api_url"],
                        "extension_dir": state["extension_dir"],
                        "html_status": 200,
                        "state_status": 200,
                        "unauthorized_status": 401,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        finally:
            if hub is not None:
                hub.stop()
            supervisor.stop_all()


if __name__ == "__main__":
    raise SystemExit(main())
