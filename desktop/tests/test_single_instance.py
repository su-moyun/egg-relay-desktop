"""Tests for single-instance locking, loopback wakeup, and worker isolation."""

from __future__ import annotations

import json
import threading
import time

from egg_relay_desktop import worker_entry
from egg_relay_desktop.hub_server import HubServer
from egg_relay_desktop.paths import resolve_app_paths
from egg_relay_desktop.single_instance import (
    SingleInstanceGuard,
    instance_scope_key,
)


def test_single_instance_exclusivity_release_and_scope(tmp_path):
    paths_a = resolve_app_paths(tmp_path / "data-a")
    paths_b = resolve_app_paths(tmp_path / "data-b")
    assert instance_scope_key(paths_a.user_data_dir) != instance_scope_key(
        paths_b.user_data_dir
    )

    guard1 = SingleInstanceGuard(paths_a)
    guard2 = SingleInstanceGuard(paths_a)
    guard_other = SingleInstanceGuard(paths_b)

    try:
        assert guard1.acquire() is True
        assert guard1.held is True
        # Re-acquiring the same guard is idempotent.
        assert guard1.acquire() is True

        # A second guard for the same data dir must fail immediately.
        assert guard2.acquire() is False
        assert guard2.held is False

        # A different data dir keeps an independent scope.
        assert guard_other.acquire() is True
        guard_other.release()

        # Releasing the primary guard lets the second one acquire.
        guard1.release()
        assert guard1.held is False
        assert guard2.acquire() is True
        guard2.release()
    finally:
        guard_other.release()
        guard2.release()
        guard1.release()


def test_single_instance_wakes_existing_hub_and_clears_stale_info(tmp_path):
    paths = resolve_app_paths(tmp_path / "wake-data")
    paths.ensure_user_dirs()

    # Seed a stale crash artifact pointing at a dead port before startup.
    stale_info = {
        "pid": 999999,
        "hub_port": 1,
        "hub_token": "stale-token",
    }
    (paths.user_data_dir / "desktop_instance.json").write_text(
        json.dumps(stale_info), encoding="utf-8"
    )

    activated = threading.Event()
    hub = HubServer(
        paths,
        supervisor=None,
        on_activate=activated.set,
    )
    guard1 = SingleInstanceGuard(paths)
    guard2 = SingleInstanceGuard(paths)
    try:
        assert guard1.acquire() is True
        # Acquiring the lock must purge stale instance metadata immediately.
        assert guard1.read_hub_info() is None

        hub.start()
        guard1.publish_hub(hub.port, hub.token)
        assert guard2.acquire() is False
        assert guard2.notify_existing_instance(timeout=2.5) is True
        assert activated.wait(timeout=1.5) is True
    finally:
        guard2.release()
        guard1.release()
        hub.stop()


def test_single_instance_notify_waits_for_startup_publish(tmp_path):
    paths = resolve_app_paths(tmp_path / "race-data")
    activated = threading.Event()
    hub = HubServer(paths, supervisor=None, on_activate=activated.set)
    guard1 = SingleInstanceGuard(paths)
    guard2 = SingleInstanceGuard(paths)

    def _delayed_publish() -> None:
        time.sleep(0.25)
        hub.start()
        guard1.publish_hub(hub.port, hub.token)

    t = threading.Thread(target=_delayed_publish, daemon=True)
    try:
        assert guard1.acquire() is True
        assert guard2.acquire() is False
        t.start()
        assert guard2.notify_existing_instance(timeout=3.0) is True
        assert activated.wait(timeout=1.5) is True
    finally:
        t.join(timeout=2.0)
        guard2.release()
        guard1.release()
        hub.stop()


def test_worker_and_login_modes_bypass_gui_dispatch(monkeypatch, tmp_path):
    called: list[str] = []
    monkeypatch.setenv("EGG_RELAY_DATA_DIR", str(tmp_path / "worker-data"))
    monkeypatch.setattr(
        worker_entry,
        "run_aistudio_worker",
        lambda: called.append("aistudio"),
    )
    monkeypatch.setattr(
        worker_entry,
        "run_gateway_worker",
        lambda: called.append("gateway"),
    )
    monkeypatch.setattr(
        worker_entry,
        "run_login_window",
        lambda params=None: called.append(f"login:{params}") or 0,
    )
    monkeypatch.setattr(
        worker_entry,
        "run_gui",
        lambda: called.append("gui") or 0,
    )

    assert worker_entry.main(["--worker", "aistudio-api"]) == 0
    assert worker_entry.main(["--worker", "gateway"]) == 0
    assert worker_entry.main(["--login-window", "--params-file", "p.json"]) == 0
    assert called == ["aistudio", "gateway", "login:p.json"]
