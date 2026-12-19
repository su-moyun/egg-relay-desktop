"""安全加固回归测试：H3 鉴权/CORS、M2 上游 SSRF、M4 import_bundle 路径边界。"""

from __future__ import annotations

import os
import socket
import stat
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from aistudio_api.application import moon_upstream
from aistudio_api.config import (
    ensure_web_password_initialized,
    settings,
)
from aistudio_api.infrastructure.utils import common as common_module


# ---------------------------------------------------------------- H3


def test_ensure_web_password_initialized_generates_0600_file(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AISTUDIO_ALLOW_NO_AUTH", raising=False)
    monkeypatch.delenv("AISTUDIO_WEB_PASSWORD", raising=False)
    monkeypatch.delenv("AISTUDIO_ADMIN_PASSWORD", raising=False)

    chmod_calls: list[tuple[str, int]] = []
    real_chmod = os.chmod

    def _spy_chmod(path, mode, *args, **kwargs):
        chmod_calls.append((str(path), mode))
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(common_module.os, "chmod", _spy_chmod)

    obj = SimpleNamespace(web_password=None)
    password = ensure_web_password_initialized(obj)  # type: ignore[arg-type]

    assert password
    assert obj.web_password == password

    password_file = tmp_path / ".web_password"
    assert password_file.is_file()
    assert password_file.read_text(encoding="utf-8").strip() == password

    # mode=0o600 通过 os.chmod 兜底（Windows 下 stat 权限位不可靠，故同时校验调用参数）
    assert any(mode == 0o600 for _, mode in chmod_calls)
    if os.name == "posix":
        assert stat.S_IMODE(password_file.stat().st_mode) == 0o600


def test_ensure_web_password_initialized_reads_existing_file(tmp_path, monkeypatch):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AISTUDIO_ALLOW_NO_AUTH", raising=False)
    monkeypatch.delenv("AISTUDIO_WEB_PASSWORD", raising=False)
    monkeypatch.delenv("AISTUDIO_ADMIN_PASSWORD", raising=False)
    common_module.atomic_write_text(tmp_path / ".web_password", "existing-secret", mode=0o600)

    obj = SimpleNamespace(web_password=None)
    password = ensure_web_password_initialized(obj)  # type: ignore[arg-type]
    assert password == "existing-secret"
    assert obj.web_password == "existing-secret"


def test_ensure_web_password_respects_allow_no_auth(tmp_path, monkeypatch):
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AISTUDIO_ALLOW_NO_AUTH", "1")
    monkeypatch.delenv("AISTUDIO_WEB_PASSWORD", raising=False)
    monkeypatch.delenv("AISTUDIO_ADMIN_PASSWORD", raising=False)

    obj = SimpleNamespace(web_password=None)
    assert ensure_web_password_initialized(obj) is None  # type: ignore[arg-type]
    assert not (tmp_path / ".web_password").exists()


def test_main_refuses_non_loopback_without_password(tmp_path, monkeypatch):
    from aistudio_api.api import app as app_module

    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AISTUDIO_ALLOW_NO_AUTH", "1")
    monkeypatch.delenv("AISTUDIO_WEB_PASSWORD", raising=False)
    monkeypatch.delenv("AISTUDIO_ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(
        "sys.argv", ["aistudio-api-server", "--host", "0.0.0.0"]
    )

    with pytest.raises(SystemExit) as exc_info:
        app_module.main()
    assert exc_info.value.code == 1


def _client() -> httpx.AsyncClient:
    from aistudio_api.api.app import app

    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


@pytest.mark.asyncio
async def test_admin_routes_reject_wildcard_cors_while_v1_keeps_cors(monkeypatch):
    monkeypatch.setattr(settings, "web_password", None)
    monkeypatch.setattr(settings, "api_keys", frozenset())
    evil_origin = "https://evil.example"

    async with _client() as client:
        # 管理路由跨域预检：403 且不返回通配许可头
        for path in ("/api/accounts", "/config", "/stats", "/auth/check"):
            resp = await client.options(
                path,
                headers={
                    "Origin": evil_origin,
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert resp.status_code == 403, path
            assert resp.headers.get("access-control-allow-origin") is None, path

        # 管理路由跨域简单请求也不得回传 ACAO: *
        resp_admin_get = await client.get(
            "/config", headers={"Origin": evil_origin}
        )
        assert resp_admin_get.status_code == 200
        assert resp_admin_get.headers.get("access-control-allow-origin") != "*"

        # 推理/健康路由保留跨域许可（SillyTavern 插件调用 /v1/*）
        resp_health = await client.get("/health", headers={"Origin": evil_origin})
        assert resp_health.status_code == 200
        assert resp_health.headers.get("access-control-allow-origin") == "*"

        resp_preflight = await client.options(
            "/v1/chat/completions",
            headers={
                "Origin": evil_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        assert resp_preflight.status_code == 200
        assert resp_preflight.headers.get("access-control-allow-origin") == "*"


# ---------------------------------------------------------------- M2


@pytest.fixture
def isolated_upstreams(tmp_path, monkeypatch):
    monkeypatch.setattr(
        moon_upstream,
        "_storage_path",
        lambda: tmp_path / "independent_upstreams.json",
    )
    monkeypatch.setattr(moon_upstream, "_upstreams_cache", None)
    monkeypatch.setattr(moon_upstream, "_model_cache", {})
    monkeypatch.setattr(moon_upstream, "_stats_map", {})
    monkeypatch.delenv("AISTUDIO_UPSTREAM_ALLOW_PRIVATE", raising=False)
    return tmp_path


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8080",
        "http://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
        "ftp://example.invalid/file",
        "http://user:pass@example.invalid",
        "http://localhost:8080",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://10.0.0.8/v1",
        "http://[::1]:8080",
    ],
)
def test_create_upstream_rejects_ssrf_urls(isolated_upstreams, bad_url):
    with pytest.raises(ValueError):
        moon_upstream.create_upstream(
            {
                "name": "evil",
                "base_url": bad_url,
                "api_key": "sk-test",
                "prefix": "evil-",
            }
        )
    assert not (isolated_upstreams / "independent_upstreams.json").exists()


def _fake_getaddrinfo(addresses: list[str]):
    """构造 socket.getaddrinfo 假实现，用于模拟本地 DNS/TUN fake-ip 解析结果。"""

    def _fake(host, port, *args, **kwargs):
        infos = []
        for addr in addresses:
            if ":" in addr:
                sockaddr = (addr, port, 0, 0)
                family = socket.AF_INET6
            else:
                sockaddr = (addr, port)
                family = socket.AF_INET
            infos.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return infos

    return _fake


@pytest.mark.parametrize(
    "literal_url",
    [
        "http://198.18.0.71",
        "https://198.19.255.254/v1",
    ],
)
def test_literal_fake_ip_url_is_still_blocked(isolated_upstreams, literal_url):
    # 字面 IP 不走 fake-ip 放行逻辑，仍按 _is_blocked_ip 严格拦截。
    with pytest.raises(ValueError, match="内网或保留 IP"):
        moon_upstream._validate_upstream_url(literal_url)


@pytest.mark.parametrize("fake_ip", ["198.18.0.71", "198.19.255.254"])
def test_non_reserved_domain_resolving_to_clash_fake_ip_is_allowed(
    isolated_upstreams, monkeypatch, fake_ip
):
    monkeypatch.setattr(
        moon_upstream.socket,
        "getaddrinfo",
        _fake_getaddrinfo([fake_ip]),
    )
    assert moon_upstream._validate_upstream_url("https://api.example.com/v1/") == (
        "https://api.example.com"
    )


@pytest.mark.parametrize(
    "addresses",
    [
        ["198.18.0.71", "127.0.0.1"],
        ["127.0.0.1", "198.18.0.71"],
        ["198.18.0.71", "10.0.0.8"],
        ["198.18.0.71", "169.254.169.254"],
        ["198.18.0.71", "::1"],
    ],
)
def test_fake_ip_mixed_with_real_private_ip_is_still_blocked(
    isolated_upstreams, monkeypatch, addresses
):
    # 同一域名同时解析出 fake-ip 与真实内网/回环/链路本地 IP 时必须报错拦截。
    monkeypatch.setattr(
        moon_upstream.socket,
        "getaddrinfo",
        _fake_getaddrinfo(addresses),
    )
    with pytest.raises(ValueError, match="内网或保留 IP"):
        moon_upstream._validate_upstream_url("https://api.example.com")


@pytest.mark.parametrize(
    "real_ip",
    ["127.0.0.1", "10.0.0.8", "169.254.169.254", "::1"],
)
def test_domain_resolving_only_to_real_private_ip_is_still_blocked(
    isolated_upstreams, monkeypatch, real_ip
):
    monkeypatch.setattr(
        moon_upstream.socket,
        "getaddrinfo",
        _fake_getaddrinfo([real_ip]),
    )
    with pytest.raises(ValueError, match="内网或保留 IP"):
        moon_upstream._validate_upstream_url("https://api.example.com")


@pytest.mark.parametrize(
    "reserved_url",
    ["http://localhost:8080", "http://metadata.google.internal/v1"],
)
def test_reserved_host_still_blocked_even_if_dns_returns_fake_ip(
    isolated_upstreams, monkeypatch, reserved_url
):
    monkeypatch.setattr(
        moon_upstream.socket,
        "getaddrinfo",
        _fake_getaddrinfo(["198.18.0.71"]),
    )
    with pytest.raises(ValueError, match="保留域名"):
        moon_upstream._validate_upstream_url(reserved_url)


def test_create_and_update_upstream_flow(isolated_upstreams):
    created = moon_upstream.create_upstream(
        {
            "name": "good",
            "base_url": "https://example.invalid",
            "api_key": "sk-old",
            "prefix": "up-",
        }
    )
    uid = created["id"]

    # 修改域名但未重新提供 API Key -> 拒绝，不可沿用旧密钥
    with pytest.raises(ValueError, match="重新提供 API Key"):
        moon_upstream.update_upstream(
            uid, {"base_url": "https://other.example.invalid"}
        )

    # 仅提供掩码/空密钥同样拒绝
    with pytest.raises(ValueError, match="重新提供 API Key"):
        moon_upstream.update_upstream(
            uid,
            {"base_url": "https://other.example.invalid", "api_key": "sk-***"},
        )

    # 提供新的有效 API Key 后允许修改
    updated = moon_upstream.update_upstream(
        uid,
        {"base_url": "https://other.example.invalid", "api_key": "sk-new"},
    )
    assert updated["base_url"] == "https://other.example.invalid"
    assert updated["has_api_key"] is True

    # 同域名仅改路径无需重新提供密钥
    same_origin = moon_upstream.update_upstream(
        uid, {"base_url": "https://other.example.invalid/api"}
    )
    assert same_origin["base_url"] == "https://other.example.invalid/api"

    # update 同样阻止切换到内网地址
    with pytest.raises(ValueError):
        moon_upstream.update_upstream(
            uid, {"base_url": "http://127.0.0.1:8080", "api_key": "sk-new"}
        )


@pytest.mark.asyncio
async def test_fetch_upstream_models_disables_redirects(isolated_upstreams, monkeypatch):
    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return httpx.Response(
                200,
                json={"data": [{"id": "model-a"}, {"id": "model-b"}]},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(moon_upstream.httpx, "AsyncClient", FakeClient)
    upstream = {
        "id": "u1",
        "name": "u1",
        "enabled": True,
        "base_url": "https://example.invalid",
        "api_key": "sk-test",
        "prefix": "up-",
        "max_concurrency": 1,
    }
    models = await moon_upstream.fetch_upstream_models(upstream, force=True)
    assert models == ["up-model-a", "up-model-b"]
    assert captured.get("follow_redirects") is False

    # 非法地址在请求前即被拒绝
    bad = dict(upstream, id="u2", base_url="http://169.254.169.254")
    with pytest.raises(ValueError):
        await moon_upstream.fetch_upstream_models(bad, force=True)


@pytest.mark.asyncio
async def test_forward_openai_chat_disables_redirects_and_blocks_ssrf(
    isolated_upstreams, monkeypatch
):
    captured: list[dict[str, object]] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured.append(dict(kwargs))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return httpx.Response(
                200,
                json={"id": "ok", "choices": []},
                request=httpx.Request("POST", url),
            )

    upstream = {
        "id": "u1",
        "name": "u1",
        "enabled": True,
        "base_url": "https://example.invalid",
        "api_key": "sk-test",
        "prefix": "up-",
        "max_concurrency": 1,
    }
    body = {
        "model": "up-model",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
    }
    monkeypatch.setattr(moon_upstream.httpx, "AsyncClient", FakeClient)
    resp = await moon_upstream.forward_openai_chat(
        body, "up-model", upstream=upstream
    )
    assert resp.status_code == 200
    assert captured and captured[0].get("follow_redirects") is False

    # 非法上游地址返回 400 JSON，而不发起请求
    bad_upstream = dict(upstream, base_url="http://127.0.0.1:8080")
    resp_bad = await moon_upstream.forward_openai_chat(
        body, "up-model", upstream=bad_upstream
    )
    assert resp_bad.status_code == 400
    assert "error" in resp_bad.body.decode("utf-8")


@pytest.mark.asyncio
async def test_forward_openai_chat_stream_disables_redirects(
    isolated_upstreams, monkeypatch
):
    captured: list[dict[str, object]] = []

    class FakeResp:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def aiter_raw(self):
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        async def aclose(self):
            pass

    class FakeClient:
        def __init__(self, *args, **kwargs):
            captured.append(dict(kwargs))

        def build_request(self, method, url, headers=None, json=None):
            return httpx.Request(method, url)

        async def send(self, req, stream=False):
            return FakeResp()

        async def aclose(self):
            pass

    upstream = {
        "id": "u1",
        "name": "u1",
        "enabled": True,
        "base_url": "https://example.invalid",
        "api_key": "sk-test",
        "prefix": "up-",
        "max_concurrency": 1,
    }
    body = {
        "model": "up-model",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    monkeypatch.setattr(moon_upstream.httpx, "AsyncClient", FakeClient)
    resp = await moon_upstream.forward_openai_chat(
        body, "up-model", upstream=upstream
    )
    assert resp.status_code == 200
    chunks = [chunk async for chunk in resp.body_iterator]
    assert b"[DONE]" in b"".join(chunks)
    assert captured and captured[0].get("follow_redirects") is False


# ---------------------------------------------------------------- M4


@pytest.mark.asyncio
async def test_import_bundle_rejects_path_outside_data_dir_even_with_auth(
    tmp_path, monkeypatch
):
    from aistudio_api.api import routes_accounts
    from aistudio_api.api.routes_accounts import ImportBundleRequest, import_bundle

    data_root = tmp_path / "data"
    data_root.mkdir()
    monkeypatch.setenv("AISTUDIO_DATA_DIR", str(data_root))
    monkeypatch.setattr(settings, "web_password", "super-secret")
    assert settings.auth_enabled is True

    outside = tmp_path / "outside_bundle.json"
    outside.write_text('{"accounts": []}', encoding="utf-8")

    req = ImportBundleRequest(file_path=str(outside))
    with pytest.raises(HTTPException) as exc_info:
        await import_bundle(req, account_service=None)  # type: ignore[arg-type]
    assert exc_info.value.status_code == 403

    # 数据目录内部文件可正常进入解析流程（空 accounts 返回 400 而非 403）
    inside = data_root / "inside_bundle.json"
    inside.write_text('{"accounts": []}', encoding="utf-8")
    req_inside = ImportBundleRequest(file_path=str(inside))
    with pytest.raises(HTTPException) as exc_inner:
        await import_bundle(req_inside, account_service=None)  # type: ignore[arg-type]
    assert exc_inner.value.status_code == 400


def test_main_cli_defaults_to_loopback_host(monkeypatch):
    from aistudio_api import main as cli_main

    monkeypatch.delenv("AISTUDIO_HOST", raising=False)
    parser = cli_main.build_parser()
    args = parser.parse_args(["server"])
    assert args.host == "127.0.0.1"

    monkeypatch.setenv("AISTUDIO_HOST", "0.0.0.0")
    args_env = cli_main.build_parser().parse_args(["server"])
    assert args_env.host == "0.0.0.0"


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://example.invalid/v1", "https://example.invalid"),
        ("https://example.invalid/v1/", "https://example.invalid"),
        ("https://example.invalid/V1/", "https://example.invalid"),
        ("https://example.invalid/v1/models", "https://example.invalid"),
        ("https://example.invalid/v1/chat/completions", "https://example.invalid"),
        ("https://example.invalid/v1/v1/", "https://example.invalid"),
        ("https://example.invalid/api/v1", "https://example.invalid/api"),
        ("https://example.invalid/api", "https://example.invalid/api"),
        ("https://example.invalid/v1beta", "https://example.invalid/v1beta"),
    ],
)
def test_upstream_base_url_strips_trailing_v1(isolated_upstreams, raw_url, expected):
    created = moon_upstream.create_upstream(
        {
            "name": "v1test",
            "base_url": raw_url,
            "api_key": "sk-test",
            "prefix": "v1t-",
        }
    )
    assert created["base_url"] == expected


@pytest.mark.asyncio
async def test_fetch_and_forward_never_duplicate_v1_in_url(isolated_upstreams, monkeypatch):
    seen_urls: list[str] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            seen_urls.append(str(url))
            return httpx.Response(
                200,
                json={"data": [{"id": "m1"}]},
                request=httpx.Request("GET", url),
            )

        async def post(self, url, headers=None, json=None):
            seen_urls.append(str(url))
            return httpx.Response(
                200,
                json={"id": "ok", "choices": []},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(moon_upstream.httpx, "AsyncClient", FakeClient)
    legacy_upstream = {
        "id": "legacy",
        "name": "legacy",
        "enabled": True,
        "base_url": "https://example.invalid/v1/",
        "api_key": "sk-test",
        "prefix": "leg-",
        "max_concurrency": 1,
    }
    models = await moon_upstream.fetch_upstream_models(legacy_upstream, force=True)
    assert models == ["leg-m1"]
    resp = await moon_upstream.forward_openai_chat(
        {"model": "leg-m1", "messages": [{"role": "user", "content": "hi"}], "stream": False},
        "leg-m1",
        upstream=legacy_upstream,
    )
    assert resp.status_code == 200
    assert seen_urls == [
        "https://example.invalid/v1/models",
        "https://example.invalid/v1/chat/completions",
    ]

