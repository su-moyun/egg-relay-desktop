"""Unit tests for proxy detection, normalization and connectivity diagnostics."""

from __future__ import annotations

import socket
from typing import Any

import httpx
import pytest

from egg_relay_desktop import constants
from egg_relay_desktop import proxy as proxy_module


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("  HTTP://127.0.0.1:7890/  ", "http://127.0.0.1:7890"),
        ("https://proxy.example.com:8443", "https://proxy.example.com:8443"),
        ("socks5://127.0.0.1:1080", "socks5://127.0.0.1:1080"),
        (
            "socks5h://user:pass@proxy.example.com:1080",
            "socks5h://user:pass@proxy.example.com:1080",
        ),
        ("127.0.0.1:7897", "http://127.0.0.1:7897"),
        ("[::1]:7890", "http://[::1]:7890"),
        (None, None),
        ("", None),
        ("   ", None),
    ],
)
def test_normalize_proxy_url_valid(raw, expected):
    assert proxy_module.normalize_proxy_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "ftp://127.0.0.1:2121",
        "not a url",
        "http://",
        "://127.0.0.1:7890",
        "127.0.0.1:99999",
        "http://127.0.0.1:abc",
        "http://127.0.0.1:0",
    ],
)
def test_normalize_proxy_url_invalid(raw):
    with pytest.raises(ValueError):
        proxy_module.normalize_proxy_url(raw)


def test_parse_windows_proxy_server_variants():
    parse = proxy_module.parse_windows_proxy_server
    assert parse(None) is None
    assert parse("") is None
    assert parse("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert parse("http://127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert (
        parse("http=127.0.0.1:7890;https=127.0.0.1:7891")
        == "http://127.0.0.1:7891"
    )
    assert parse("http=127.0.0.1:7890;https=") == "http://127.0.0.1:7890"
    assert parse("ftp=127.0.0.1:21") is None


def test_detect_system_proxy_env_and_registry(monkeypatch):
    for name in (
        "AISTUDIO_PROXY",
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        proxy_module, "_read_windows_registry_proxy", lambda: "http://127.0.0.1:7891"
    )
    # No env -> registry fallback
    assert proxy_module.detect_system_proxy() == "http://127.0.0.1:7891"

    # Env wins over registry
    monkeypatch.setenv("HTTPS_PROXY", "127.0.0.1:8888")
    assert proxy_module.detect_system_proxy() == "http://127.0.0.1:8888"

    # Invalid env is skipped, still falls back to registry
    monkeypatch.setenv("HTTPS_PROXY", "ftp://bad")
    monkeypatch.setenv("HTTP_PROXY", "not a url")
    assert proxy_module.detect_system_proxy() == "http://127.0.0.1:7891"

    # Explicit direct token is not returned as a proxy
    monkeypatch.setattr(
        proxy_module, "_read_windows_registry_proxy", lambda: None
    )
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.setenv("AISTUDIO_PROXY", "direct")
    assert proxy_module.detect_system_proxy() is None


def test_probe_local_proxy_ports_only_reports_listening_ports():
    assert constants.LOCAL_PROXY_PROBE_PORTS == (7890, 7897, 10808, 10809, 2080)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        open_port = int(listener.getsockname()[1])
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed_socket:
            closed_socket.bind(("127.0.0.1", 0))
            closed_port = int(closed_socket.getsockname()[1])
        found = proxy_module.probe_local_proxy_ports(
            ports=(open_port, closed_port), timeout=0.2
        )
    assert found == [f"http://127.0.0.1:{open_port}"]


class _FakeResponse:
    def __init__(self, status_code: int, url: str) -> None:
        self.status_code = status_code
        self.url = url


def _install_fake_httpx_client(
    monkeypatch: pytest.MonkeyPatch,
    behaviour: str,
    recorded: list[dict[str, Any]],
) -> None:
    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            recorded.append(kwargs)

        def __enter__(self) -> "_FakeClient":
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

        def get(self, url: str) -> _FakeResponse:
            if behaviour == "ok":
                return _FakeResponse(200, url)
            if behaviour == "redirect":
                return _FakeResponse(302, "https://accounts.google.com/")
            if behaviour == "status500":
                return _FakeResponse(500, url)
            if behaviour == "timeout":
                raise httpx.TimeoutException("timed out")
            if behaviour == "proxy":
                raise httpx.ProxyError("proxy failed")
            if behaviour == "connect":
                raise httpx.ConnectError("connect failed")
            raise RuntimeError("unexpected")

    monkeypatch.setattr(proxy_module.httpx, "Client", _FakeClient)


def test_google_connectivity_success_uses_isolated_client(monkeypatch):
    recorded: list[dict[str, Any]] = []
    _install_fake_httpx_client(monkeypatch, "ok", recorded)
    result = proxy_module.test_google_connectivity("127.0.0.1:7890", timeout=4.0)
    assert result["ok"] is True
    assert result["status"] == 200
    assert result["error"] == ""
    assert result["error_type"] == ""
    assert result["latency_ms"] is not None and result["latency_ms"] >= 0
    assert result["proxy_url"] == "http://127.0.0.1:7890"
    assert result["final_url"] == "https://aistudio.google.com/"
    assert recorded[0]["trust_env"] is False
    assert recorded[0]["proxy"] == "http://127.0.0.1:7890"
    assert recorded[0]["timeout"] == 4.0


def test_google_connectivity_redacts_proxy_credentials(monkeypatch):
    recorded: list[dict[str, Any]] = []
    _install_fake_httpx_client(monkeypatch, "ok", recorded)
    result = proxy_module.test_google_connectivity(
        "http://user:secret@127.0.0.1:7890"
    )
    assert result["ok"] is True
    assert result["proxy_url"] == "http://***@127.0.0.1:7890"
    assert "secret" not in result["proxy_url"]


def test_google_connectivity_failure_modes(monkeypatch):
    recorded: list[dict[str, Any]] = []
    for behaviour, expected_type in (
        ("timeout", "timeout"),
        ("proxy", "proxy"),
        ("connect", "connect"),
        ("status500", "http_status"),
    ):
        _install_fake_httpx_client(monkeypatch, behaviour, recorded)
        result = proxy_module.test_google_connectivity(None)
        assert result["ok"] is False
        assert result["error_type"] == expected_type
        assert result["error"]
        assert result["proxy_url"] is None
        assert result["latency_ms"] is not None

    invalid = proxy_module.test_google_connectivity("ftp://127.0.0.1:21")
    assert invalid["ok"] is False
    assert invalid["error_type"] == "invalid_proxy"
    assert invalid["status"] is None


def test_google_connectivity_handles_redirects(monkeypatch):
    recorded: list[dict[str, Any]] = []
    _install_fake_httpx_client(monkeypatch, "redirect", recorded)
    result = proxy_module.test_google_connectivity(None)
    assert result["ok"] is True
    assert result["status"] == 302
    assert result["final_url"] == "https://accounts.google.com/"
    assert recorded[0]["proxy"] is None
    assert recorded[0]["trust_env"] is False
