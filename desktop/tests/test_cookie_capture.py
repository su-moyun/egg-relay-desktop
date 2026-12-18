"""Unit tests for cookie filtering, import contracts and Edge CDP parsing."""

from __future__ import annotations

import json
from http.cookies import SimpleCookie

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from egg_relay_desktop import cookie_capture as cc
from egg_relay_desktop import login_window as lw
from egg_relay_desktop.paths import resolve_app_paths

_REQUIRED_COOKIE_FIELDS = {
    "domain",
    "expirationDate",
    "hostOnly",
    "httpOnly",
    "name",
    "path",
    "sameSite",
    "secure",
    "session",
    "value",
}


def _sample_credentials():
    return [
        {
            "name": "SID",
            "value": "sid-value",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
        },
        {
            "name": "SAPISID",
            "value": "sapi-value",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
            "httpOnly": False,
        },
        {
            "name": "__Secure-1PSID",
            "value": "psid-value",
            "domain": ".google.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
        },
    ]


# ---------------------------------------------------------------------------
# Formatting / filtering
# ---------------------------------------------------------------------------


def test_format_cookie_webview2_session_expiry_and_cookie_editor_shape():
    session_cookie = cc.format_cookie(
        {
            "name": "__Secure-1PSID",
            "value": "psid",
            "domain": ".google.com",
            "path": "/",
            "expires": "0001-01-01T00:00:00Z",
            "httpOnly": True,
            "secure": True,
            "sameSite": "None",
        }
    )
    assert set(session_cookie) == _REQUIRED_COOKIE_FIELDS
    assert session_cookie["name"] == "__Secure-1PSID"
    assert session_cookie["session"] is True
    assert session_cookie["expirationDate"] is None
    assert session_cookie["httpOnly"] is True
    assert session_cookie["secure"] is True
    assert session_cookie["hostOnly"] is False  # leading dot domain
    assert session_cookie["sameSite"] == "no_restriction"

    persistent = cc.format_cookie(
        {
            "name": "SAPISID",
            "value": "sapi",
            "domain": ".google.com",
            "expires": 2000000000.5,
        }
    )
    assert persistent["session"] is False
    assert persistent["expirationDate"] == 2000000000.5
    assert persistent["sameSite"] == "unspecified"
    assert persistent["path"] == "/"

    # RFC 1123 DateTime.MinValue from pywebview/.NET also means session.
    rfc_session = cc.format_cookie(
        {
            "name": "LSID",
            "value": "lsid",
            "domain": ".google.com",
            "expires": "Mon, 01 Jan 0001 00:00:00 GMT",
        }
    )
    assert rfc_session["session"] is True
    assert rfc_session["expirationDate"] is None

    for sentinel in (-1, 0, "0", "-1", "", None):
        assert cc.parse_cookie_expiration(sentinel) is None

    # WebView2 explicit IsSession / IsHttpOnly aliases.
    wv2 = cc.format_cookie(
        {
            "Name": "__Host-1PLSID",
            "Value": "host-value",
            "Domain": "accounts.google.com",
            "Path": "/",
            "Expires": "0001-01-01T00:00:00+00:00",
            "IsSession": True,
            "IsHttpOnly": True,
            "IsSecure": True,
            "SameSite": "Lax",
        }
    )
    assert wv2["hostOnly"] is True
    assert wv2["session"] is True
    assert wv2["expirationDate"] is None
    assert wv2["httpOnly"] is True
    assert wv2["sameSite"] == "lax"


def test_filter_cookies_matches_extension_rules():
    raw = [
        {"name": "_ga", "value": "ga", "domain": ".google.com"},
        {"name": "_gid", "value": "gid", "domain": ".google.com"},
        {"name": "_ga_ABC123", "value": "ga4", "domain": ".google.com"},
        {"name": "_gcl_aw", "value": "gcl", "domain": ".google.com"},
        {"name": "NID", "value": "nid", "domain": ".google.com"},
        {"name": "ACCOUNT_CHOOSER", "value": "chooser", "domain": ".google.com"},
        {"name": "__Host-GAPS", "value": "gaps", "domain": "accounts.google.com"},
        {"name": "__Host-EVIL", "value": "evil", "domain": ".google.com"},
        {"name": "__Host-1PLSID", "value": "plsid", "domain": "accounts.google.com"},
        {"name": "__Host-3PLSID", "value": "plsid3", "domain": "accounts.google.com"},
        {"name": "SID", "value": "sid-main", "domain": ".google.com"},
        {"name": "SAPISID", "value": "sapi", "domain": ".google.com"},
        {"name": "__Secure-1PSID", "value": "psid", "domain": ".google.com"},
        {"name": "__Secure-1PSIDTS", "value": "ts", "domain": ".google.com"},
        {"name": "EMPTY", "value": "   ", "domain": ".google.com"},
    ]
    filtered = cc.filter_cookies(raw)
    names = {c["name"] for c in filtered}
    assert {
        "SID",
        "SAPISID",
        "__Secure-1PSID",
        "__Secure-1PSIDTS",
        "__Host-1PLSID",
        "__Host-3PLSID",
    } <= names
    for rejected in (
        "_ga",
        "_gid",
        "_ga_ABC123",
        "_gcl_aw",
        "NID",
        "ACCOUNT_CHOOSER",
        "__Host-GAPS",
        "__Host-EVIL",
        "EMPTY",
    ):
        assert rejected not in names

    # accounts.google.com source allows only LSID / __Host allowed / core.
    accounts_filtered = cc.filter_cookies(
        [
            {"name": "LSID", "value": "lsid", "domain": ".google.com"},
            {"name": "__Host-1PLSID", "value": "p1", "domain": ".google.com"},
            {"name": "__Secure-1PSIDTS", "value": "ts", "domain": ".google.com"},
            {"name": "SID", "value": "sid", "domain": ".google.com"},
        ],
        source_url="https://accounts.google.com/",
    )
    accounts_names = {c["name"] for c in accounts_filtered}
    assert accounts_names == {"LSID", "__Host-1PLSID", "SID"}

    # dedup="name" prefers non-accounts values even if accounts appeared first.
    deduped = cc.filter_cookies(
        [
            {"name": "SID", "value": "from-accounts", "domain": "accounts.google.com"},
            {"name": "SID", "value": "from-google", "domain": ".google.com"},
        ],
        dedup="name",
    )
    assert len(deduped) == 1
    assert deduped[0]["value"] == "from-google"

    # CDP browser-wide dump filters non-Google hosts.
    cdp_filtered = cc.filter_cdp_cookies(
        [
            {"name": "SID", "value": "s", "domain": ".google.com", "expires": -1},
            {"name": "SAPISID", "value": "a", "domain": ".googleusercontent.com"},
            {"name": "TOKEN", "value": "t", "domain": ".evil.example"},
            {"name": "TOKEN2", "value": "t2", "domain": "notgoogle.com"},
            {"name": "__Host-1PLSID", "value": "p", "domain": "accounts.google.com"},
        ]
    )
    assert {c["name"] for c in cdp_filtered} == {
        "SID",
        "SAPISID",
        "__Host-1PLSID",
    }
    assert cc.is_google_cookie_domain("mail.google.com") is True
    assert cc.is_google_cookie_domain(".googleusercontent.com") is True
    assert cc.is_google_cookie_domain("notgoogle.com") is False


def test_collect_cookies_by_source_dedups_by_name_domain_path():
    buckets = {
        "https://aistudio.google.com/": [
            {"name": "SID", "value": "sid", "domain": ".google.com", "path": "/"},
            {
                "name": "__Secure-1PSID",
                "value": "psid",
                "domain": ".google.com",
                "path": "/",
            },
            {"name": "SAPISID", "value": "sapi", "domain": ".google.com", "path": "/"},
            {"name": "_ga", "value": "ga", "domain": ".google.com", "path": "/"},
        ],
        "https://alkalimakersuite-pa.clients6.google.com/": [
            # Exact duplicate tuple returned by overlapping domain query.
            {"name": "SID", "value": "sid", "domain": ".google.com", "path": "/"},
            {
                "name": "__Secure-1PSIDTS",
                "value": "ts",
                "domain": ".google.com",
                "path": "/",
            },
        ],
        "https://accounts.google.com/": [
            {
                "name": "LSID",
                "value": "lsid",
                "domain": ".google.com",
                "path": "/",
            },
            {
                "name": "__Host-1PLSID",
                "value": "plsid",
                "domain": "accounts.google.com",
                "path": "/",
            },
            {"name": "NID", "value": "nid", "domain": ".google.com", "path": "/"},
            {
                "name": "__Host-EVIL",
                "value": "x",
                "domain": "accounts.google.com",
                "path": "/",
            },
        ],
    }
    collected = cc.collect_cookies_by_source(buckets)
    names = [c["name"] for c in collected]
    assert names.count("SID") == 1
    assert set(names) == {
        "SID",
        "__Secure-1PSID",
        "SAPISID",
        "__Secure-1PSIDTS",
        "LSID",
        "__Host-1PLSID",
    }
    assert cc.has_login_credentials(collected) is True


def test_has_login_credentials_requires_both_families():
    assert cc.has_login_credentials(_sample_credentials()) is True
    assert cc.has_login_credentials(
        [
            {"name": "__Secure-3PSID", "value": "x"},
            {"name": "APISID", "value": "y"},
        ]
    )
    assert cc.has_login_credentials(
        [{"name": "__Secure-1PSID", "value": "x"}, {"name": "SID", "value": "y"}]
    ) is False
    assert cc.has_login_credentials(
        [{"name": "SAPISID", "value": "x"}, {"name": "APISID", "value": "y"}]
    ) is False
    assert cc.has_login_credentials(
        [{"name": "SID", "value": ""}, {"name": "SAPISID", "value": "y"}]
    ) is False
    assert cc.has_login_credentials([]) is False


def test_parse_cookie_input_accepts_json_nested_and_cookie_header():
    cookies = _sample_credentials()
    assert cc.parse_cookie_input(json.dumps(cookies)) == cookies
    assert cc.parse_cookie_input({"cookies": cookies}) == cookies
    header = cc.parse_cookie_input("SID=abc; SAPISID=def; ; =bad")
    assert header == [
        {"name": "SID", "value": "abc"},
        {"name": "SAPISID", "value": "def"},
    ]
    prepared = cc.prepare_cookie_list(json.dumps(cookies + [{"name": "NID", "value": "x"}]))
    assert {c["name"] for c in prepared} == {"SID", "SAPISID", "__Secure-1PSID"}
    assert all("session" in c and "expirationDate" in c for c in prepared)


# ---------------------------------------------------------------------------
# probe-import contract with a FastAPI TestClient mock
# ---------------------------------------------------------------------------


def _build_mock_ai_app(captured: dict):
    mock_app = FastAPI()

    @mock_app.post("/api/accounts/probe-import")
    async def probe_import(request: Request):
        captured["authorization"] = request.headers.get("authorization")
        body = await request.json()
        captured["body"] = body
        cookie_list = json.loads(body["cookies"])
        captured["cookies"] = cookie_list
        if body.get("name_prefix") == "force-error":
            return JSONResponse(
                {"detail": "未探测到有效已登录 Google 账号"}, status_code=400
            )
        if not isinstance(cookie_list, list) or not cookie_list:
            return JSONResponse({"detail": "bad cookies"}, status_code=400)
        for item in cookie_list:
            missing = _REQUIRED_COOKIE_FIELDS - set(item)
            if missing:
                return JSONResponse(
                    {"detail": f"missing fields: {sorted(missing)}"}, status_code=400
                )
        return {
            "imported_count": 2,
            "accounts": [
                {"id": "acc-1", "name": "Google Account 1", "email": "a@example.com", "tier": "Free"},
                {"id": "acc-2", "name": "Google Account 2", "email": "b@example.com", "tier": "Pro"},
            ],
        }

    return mock_app


def test_import_cookies_contract_with_testclient_probe_import():
    captured: dict = {}
    mock_app = _build_mock_ai_app(captured)
    with TestClient(mock_app, base_url="http://127.0.0.1:18080") as client:
        accounts = cc.import_cookies_to_aistudio(
            "http://127.0.0.1:18080/",
            "web-password",
            _sample_credentials(),
            name_prefix="测试前缀",
            client=client,
        )
    assert captured["authorization"] == "Bearer web-password"
    assert captured["body"]["name_prefix"] == "测试前缀"
    assert isinstance(captured["body"]["cookies"], str)
    sent = captured["cookies"]
    assert [item["name"] for item in sent] == ["SID", "SAPISID", "__Secure-1PSID"]
    for item in sent:
        assert _REQUIRED_COOKIE_FIELDS <= set(item)
        assert item["session"] is True
        assert item["expirationDate"] is None
        assert item["path"] == "/"
    assert [a["id"] for a in accounts] == ["acc-1", "acc-2"]

    with TestClient(mock_app, base_url="http://127.0.0.1:18080") as client:
        with pytest.raises(RuntimeError, match="未探测到有效已登录 Google 账号"):
            cc.import_cookies_to_aistudio(
                "http://127.0.0.1:18080",
                "web-password",
                _sample_credentials(),
                name_prefix="force-error",
                client=client,
            )


def test_import_cookies_rejects_missing_credentials_and_bad_inputs():
    with pytest.raises(ValueError):
        cc.import_cookies_to_aistudio("", "pw", _sample_credentials())
    with pytest.raises(ValueError):
        cc.import_cookies_to_aistudio("http://127.0.0.1:1", "", _sample_credentials())
    with pytest.raises(ValueError, match="登录凭据"):
        cc.import_cookies_to_aistudio(
            "http://127.0.0.1:1", "pw", [{"name": "SID", "value": "x"}]
        )
    with pytest.raises(ValueError, match="Cookie 列表为空"):
        cc.import_cookies_to_aistudio("http://127.0.0.1:1", "pw", [])


# ---------------------------------------------------------------------------
# Edge CDP parsing / browser command / capture flow
# ---------------------------------------------------------------------------


def test_cdp_response_parsing_and_page_url_checks():
    version = cc.parse_cdp_version_response(
        json.dumps(
            {
                "Browser": "Edg/131.0",
                "Protocol-Version": "1.3",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc",
                "User-Agent": "Edg",
            }
        )
    )
    assert version["browser"] == "Edg/131.0"
    assert version["web_socket_debugger_url"].endswith("/abc")
    with pytest.raises(cc.CookieCaptureError):
        cc.parse_cdp_version_response({"Browser": "no-ws"})
    with pytest.raises(cc.CookieCaptureError):
        cc.parse_cdp_version_response("not-json")

    targets = cc.parse_cdp_targets(
        [
            {
                "id": "1",
                "type": "page",
                "title": "AI Studio",
                "url": "https://aistudio.google.com/prompts/new_chat",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1",
            },
            {"id": "2", "type": "service_worker", "url": "https://example.com/sw.js"},
        ]
    )
    assert len(targets) == 2
    assert targets[0]["web_socket_debugger_url"].endswith("/page/1")

    cdp_cookies = [
        {
            "name": "__Secure-1PSID",
            "value": "psid",
            "domain": ".google.com",
            "path": "/",
            "expires": -1,
            "httpOnly": True,
            "secure": True,
            "sameSite": "Lax",
        },
        {
            "name": "SAPISID",
            "value": "sapi",
            "domain": ".google.com",
            "path": "/",
            "expires": 2000000000.0,
            "httpOnly": False,
            "secure": True,
            "sameSite": "None",
        },
        {
            "name": "NID",
            "value": "discard",
            "domain": ".google.com",
            "path": "/",
            "expires": 2000000000.0,
        },
        {
            "name": "SID",
            "value": "evil",
            "domain": ".example.com",
            "path": "/",
            "expires": -1,
        },
        {
            "name": "__Host-1PLSID",
            "value": "plsid",
            "domain": "accounts.google.com",
            "path": "/",
            "expires": -1,
        },
    ]
    parsed = cc.parse_cdp_cookies_response({"id": 1, "result": {"cookies": cdp_cookies}})
    assert len(parsed) == 5
    filtered = cc.filter_cdp_cookies(parsed)
    by_name = {item["name"]: item for item in filtered}
    assert set(by_name) == {"__Secure-1PSID", "SAPISID", "__Host-1PLSID"}
    assert by_name["__Secure-1PSID"]["session"] is True
    assert by_name["__Secure-1PSID"]["expirationDate"] is None
    assert by_name["__Secure-1PSID"]["httpOnly"] is True
    assert by_name["__Secure-1PSID"]["sameSite"] == "lax"
    assert by_name["SAPISID"]["session"] is False
    assert by_name["SAPISID"]["expirationDate"] == 2000000000.0
    assert by_name["SAPISID"]["sameSite"] == "no_restriction"

    with pytest.raises(cc.CookieCaptureError, match="Method not found"):
        cc.parse_cdp_cookies_response(
            {"id": 1, "error": {"code": -32601, "message": "Method not found"}}
        )
    assert cc.parse_cdp_cookies_response({"id": 1, "result": {}}) == []

    assert cc.is_aistudio_logged_in_url(
        "https://aistudio.google.com/prompts/new_chat"
    ) is True
    assert cc.is_aistudio_logged_in_url(
        "https://accounts.google.com/ServiceLogin?service=abc"
    ) is False
    assert cc.is_aistudio_logged_in_url("https://aistudio.google.com/welcome") is False
    assert cc.is_aistudio_logged_in_url("") is False
    assert cc.is_login_redirect_url(
        "https://accounts.google.com/signin/v2/identifier"
    ) is True
    assert cc.is_login_redirect_url("https://aistudio.google.com/welcome") is True


def test_browser_command_and_discovery(monkeypatch, tmp_path):
    command = cc.build_browser_command(
        "msedge.exe",
        port=9333,
        user_data_dir=tmp_path / "edge_cdp",
        proxy_url="127.0.0.1:7890",
    )
    assert command[0] == "msedge.exe"
    assert "--remote-debugging-port=9333" in command
    assert f"--user-data-dir={tmp_path / 'edge_cdp'}" in command
    assert "--proxy-server=http://127.0.0.1:7890" in command
    assert "--remote-allow-origins=*" not in command
    assert command[-1] == "https://aistudio.google.com/"

    direct = cc.build_browser_command(
        "msedge.exe",
        port=9222,
        user_data_dir=tmp_path / "p2",
        proxy_url="direct",
    )
    assert not any(arg.startswith("--proxy-server=") for arg in direct)
    assert "--remote-allow-origins=*" not in direct

    socks = cc.build_browser_command(
        "msedge.exe",
        port=9222,
        user_data_dir=tmp_path / "p3",
        proxy_url="socks5h://127.0.0.1:1080",
    )
    assert "--proxy-server=socks5://127.0.0.1:1080" in socks
    assert "--remote-allow-origins=*" not in socks

    fake_exe = tmp_path / "msedge.exe"
    fake_exe.write_bytes(b"fake")
    monkeypatch.setenv("EGG_RELAY_BROWSER_EXE", str(fake_exe))
    assert cc.find_browser_executable() == fake_exe


def test_edge_cdp_capture_sync_now_and_error_paths(monkeypatch, tmp_path):
    paths = resolve_app_paths(tmp_path / "root")
    capture = cc.EdgeCdpCapture(
        paths,
        ai_base_url="http://127.0.0.1:18080",
        web_password="pw",
        proxy_url="direct",
    )
    raw_cdp = [
        {
            "name": "SID",
            "value": "sid",
            "domain": ".google.com",
            "path": "/",
            "expires": -1,
            "httpOnly": True,
            "secure": True,
        },
        {
            "name": "SAPISID",
            "value": "sapi",
            "domain": ".google.com",
            "path": "/",
            "expires": -1,
        },
        {
            "name": "__Secure-1PSID",
            "value": "psid",
            "domain": ".google.com",
            "path": "/",
            "expires": -1,
        },
    ]
    monkeypatch.setattr(
        capture,
        "_fetch_targets",
        lambda: [{"type": "page", "url": "https://aistudio.google.com/"}],
    )
    monkeypatch.setattr(capture, "_fetch_cookies_via_cdp", lambda: raw_cdp)
    imported: dict = {}

    def fake_import(ai_base_url, web_password, cookies, name_prefix):
        imported.update(
            ai_base_url=ai_base_url,
            web_password=web_password,
            cookies=cookies,
            name_prefix=name_prefix,
        )
        return [{"id": "acc-1", "name": "Google Account 1"}]

    monkeypatch.setattr(cc, "import_cookies_to_aistudio", fake_import)

    snapshot = capture.collect_snapshot()
    assert snapshot["has_login_credentials"] is True
    assert snapshot["page_logged_in"] is True
    result = capture.sync_now()
    assert result["ok"] is True
    assert result["imported_count"] == 1
    assert imported["ai_base_url"] == "http://127.0.0.1:18080"
    assert imported["web_password"] == "pw"
    assert {c["name"] for c in imported["cookies"]} == {
        "SID",
        "SAPISID",
        "__Secure-1PSID",
    }
    capture.close()

    # Without LOGIN credentials manual sync fails loudly.
    capture2 = cc.EdgeCdpCapture(
        paths, ai_base_url="http://127.0.0.1:18080", web_password="pw"
    )
    monkeypatch.setattr(capture2, "_fetch_targets", lambda: [])
    monkeypatch.setattr(
        capture2,
        "_fetch_cookies_via_cdp",
        lambda: [{"name": "SID", "value": "only", "domain": ".google.com"}],
    )
    with pytest.raises(cc.CookieCaptureError, match="登录凭据"):
        capture2.sync_now()
    capture2.close()

    # Missing browser produces a structured error rather than raising.
    monkeypatch.setattr(cc, "find_browser_executable", lambda prefer_edge=True: None)
    capture3 = cc.EdgeCdpCapture(
        paths, ai_base_url="http://127.0.0.1:18080", web_password="pw"
    )
    result = capture3.run(timeout=5)
    assert result["ok"] is False
    assert result["status"] == "error"
    assert "未找到" in result["message"]
    capture3.close()


# ---------------------------------------------------------------------------
# Login window helpers (Channel B, non-GUI paths)
# ---------------------------------------------------------------------------


def test_login_window_cookie_normalization_and_params_cleanup(tmp_path, monkeypatch):
    # pywebview window.get_cookies() returns SimpleCookie objects.
    cookie = SimpleCookie()
    cookie["SID"] = "abc123"
    cookie["SID"]["domain"] = ".google.com"
    cookie["SID"]["path"] = "/"
    cookie["SID"]["expires"] = "Mon, 01 Jan 0001 00:00:00 GMT"
    cookie["SID"]["secure"] = True
    cookie["SID"]["httponly"] = True
    cookie["SID"]["samesite"] = "Lax"

    normalized = lw.normalize_window_get_cookies([cookie])
    assert len(normalized) == 1
    raw = normalized[0]
    assert raw["name"] == "SID"
    assert raw["value"] == "abc123"
    assert raw["domain"] == ".google.com"
    assert raw["httpOnly"] is True
    assert raw["secure"] is True
    formatted = cc.format_cookie(raw)
    assert formatted["session"] is True
    assert formatted["expirationDate"] is None
    assert formatted["sameSite"] == "lax"

    # Dicts pass straight through.
    assert lw.normalize_window_get_cookies({"name": "X", "value": "Y"}) == [
        {"name": "X", "value": "Y"}
    ]

    class FakeExpires:
        Year = 1

    class FakeCoreCookie:
        Name = "__Host-1PLSID"
        Value = "v"
        Domain = "accounts.google.com"
        Path = "/"
        Expires = FakeExpires()
        IsSession = True
        IsSecure = True
        IsHttpOnly = True
        SameSite = 1

    raw_core = lw.LoginWindowController._core_cookie_to_raw(FakeCoreCookie())
    assert raw_core["sameSite"] == "lax"
    assert raw_core["session"] is True
    assert raw_core["httpOnly"] is True
    assert raw_core["expires"] == "0001-01-01T00:00:00Z"
    core_formatted = cc.format_cookie(raw_core)
    assert core_formatted["session"] is True
    assert core_formatted["expirationDate"] is None

    # Params file is deleted immediately after reading.
    params_file = tmp_path / "login-params.json"
    params = lw.build_login_params(
        ai_url="http://127.0.0.1:18080",
        web_password="secret-pw",
        proxy="http://127.0.0.1:7890",
        storage_dir=tmp_path / "profile",
        result_file=tmp_path / "result.json",
    )
    params_file.write_text(json.dumps(params), encoding="utf-8")
    loaded = lw.load_login_params_file(params_file)
    assert loaded["web_password"] == "secret-pw"
    assert not params_file.exists()

    # Command line only references the params file path, never the password.
    command = lw._login_window_command(params_file, "python.exe")
    assert "--login-window" in command
    assert "--params-file" in command
    assert "secret-pw" not in " ".join(command)

    # Proxy env setup for WebView2.
    monkeypatch.delenv("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", raising=False)
    applied = lw._apply_webview2_proxy_env("127.0.0.1:7890")
    assert applied == "http://127.0.0.1:7890"
    env_value = __import__("os").environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
    assert "--proxy-server=http://127.0.0.1:7890" in env_value
    monkeypatch.delenv("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", raising=False)
    assert lw._apply_webview2_proxy_env("direct") == ""
    assert "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS" not in __import__("os").environ
