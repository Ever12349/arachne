"""ARACHNE_HTTP_PROXY selects the httpx proxy transport and the Playwright proxy."""

from __future__ import annotations

import logging
import ssl
import sys
import types

import httpx
import pytest

from app.errors import ArachneError
from app.fetch import create_http_client, ssrf_request_hook
from app.proxy_util import playwright_proxy, redact_proxy_url, redact_url_userinfo
from app.tls_aia import aia_timeout, peer_capture_ssl_context
from app.transport import PinIPAsyncTransport


def _proxy_host(client: httpx.AsyncClient) -> str | None:
    for transport in client._mounts.values():
        pool = getattr(transport, "_pool", None)
        url = getattr(pool, "_proxy_url", None)
        if url is None:
            continue
        host = url.host.decode() if isinstance(url.host, bytes) else str(url.host)
        return host
    return None


async def test_empty_proxy_uses_pin_transport(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.config.HTTP_PROXY", "   ")
    client = create_http_client()
    try:
        assert isinstance(client._transport, PinIPAsyncTransport)
        assert client._mounts == {}
        assert ssrf_request_hook in client.event_hooks["request"]
    finally:
        await client.aclose()


async def test_proxy_skips_pin_transport(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.config.HTTP_PROXY", "http://proxy.example:8080")
    client = create_http_client()
    try:
        assert not isinstance(client._transport, PinIPAsyncTransport)
        assert all(not isinstance(transport, PinIPAsyncTransport) for transport in client._mounts.values())
        assert _proxy_host(client) == "proxy.example"
        assert ssrf_request_hook in client.event_hooks["request"]
        assert client.trust_env is False
    finally:
        await client.aclose()


async def test_proxy_userinfo_redacted_and_closed(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    monkeypatch.setattr("app.config.HTTP_PROXY", "http://alice:s3cret@proxy.example:8080")
    with caplog.at_level(logging.INFO, logger="arachne"):
        client = create_http_client()
    try:
        assert "s3cret" not in caplog.text
        assert "alice" not in caplog.text
        assert redact_proxy_url("http://alice:s3cret@proxy.example:8080") == "http://***:***@proxy.example:8080"
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "value",
    [
        "not a url",
        "ftp://proxy.example:8080",
        "http://",
        "socks5://127.0.0.1:1080",
        "http://alice:s3cret",
    ],
)
def test_invalid_proxy_is_fetch_failed(monkeypatch: pytest.MonkeyPatch, value: str):
    monkeypatch.setattr("app.config.HTTP_PROXY", value)
    with pytest.raises(ArachneError) as exc:
        create_http_client()
    assert exc.value.code == "fetch_failed"
    assert "Invalid ARACHNE_HTTP_PROXY" in exc.value.message
    blob = str(exc.value.detail)
    assert "s3cret" not in blob
    assert "alice" not in blob


def test_playwright_proxy_splits_userinfo(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.config.HTTP_PROXY", "http://alice:s3cret@proxy.example:8080")
    assert playwright_proxy() == {
        "server": "http://proxy.example:8080",
        "username": "alice",
        "password": "s3cret",
    }


def _ssl_contexts(client: httpx.AsyncClient) -> list[ssl.SSLContext]:
    found: list[ssl.SSLContext] = []
    transports: list[object] = [client._transport, *client._mounts.values()]
    for transport in transports:
        if isinstance(transport, PinIPAsyncTransport):
            transport = transport._transport
        pool = getattr(transport, "_pool", None)
        ctx = getattr(pool, "_ssl_context", None)
        if isinstance(ctx, ssl.SSLContext):
            found.append(ctx)
    return found


async def test_default_client_verifies(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.config.HTTP_PROXY", "")
    client = create_http_client()
    try:
        contexts = _ssl_contexts(client)
        assert contexts
        assert all(ctx.verify_mode == ssl.CERT_REQUIRED for ctx in contexts)
        assert ssrf_request_hook in client.event_hooks["request"]
    finally:
        await client.aclose()


async def test_pin_client_uses_given_verify_context():
    ctx = peer_capture_ssl_context()
    client = create_http_client(ctx, timeout=aia_timeout())
    try:
        assert isinstance(client._transport, PinIPAsyncTransport)
        contexts = _ssl_contexts(client)
        assert contexts
        assert all(item is ctx for item in contexts)
        assert ctx.verify_mode == ssl.CERT_NONE
        assert client.timeout.connect == 5.0
        assert ssrf_request_hook in client.event_hooks["request"]
    finally:
        await client.aclose()


async def test_proxy_client_uses_same_verify_context(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.config.HTTP_PROXY", "http://proxy.example:8080")
    ctx = peer_capture_ssl_context()
    client = create_http_client(ctx, timeout=aia_timeout())
    try:
        assert _proxy_host(client) == "proxy.example"
        contexts = _ssl_contexts(client)
        assert contexts
        assert any(item is ctx for item in contexts)
        assert all(item.verify_mode == ssl.CERT_NONE for item in contexts)
        assert ssrf_request_hook in client.event_hooks["request"]
    finally:
        await client.aclose()


def test_playwright_proxy_off_when_empty(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.config.HTTP_PROXY", "")
    assert playwright_proxy() is None


@pytest.mark.asyncio
async def test_render_launch_uses_same_proxy(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.HTTP_PROXY", "http://alice:s3cret@proxy.example:8080")
    launched: dict[str, object] = {}

    class _Response:
        status = 200
        headers = {"content-type": "text/html"}

    class _Page:
        url = "https://example.com/"

        async def goto(self, url, wait_until, timeout):
            return _Response()

        async def wait_for_selector(self, selector, timeout):
            return None

        async def content(self):
            return "<html><title>t</title></html>"

    class _Context:
        async def add_cookies(self, cookies):
            return None

        async def cookies(self):
            return []

        async def new_page(self):
            return _Page()

    class _Browser:
        async def new_context(self, **kwargs):
            return _Context()

        async def close(self):
            return None

    class _Chromium:
        async def launch(self, **kwargs):
            launched.update(kwargs)
            return _Browser()

    class _Playwright:
        chromium = _Chromium()

        async def start(self):
            return self

        async def stop(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    def async_playwright():
        return _Playwright()

    class _PlaywrightTimeout(Exception):
        pass

    pkg = types.ModuleType("playwright")
    api = types.ModuleType("playwright.async_api")
    api.TimeoutError = _PlaywrightTimeout
    api.async_playwright = async_playwright
    pkg.async_api = api
    saved = {name: sys.modules.get(name) for name in ("playwright", "playwright.async_api")}
    sys.modules["playwright"] = pkg
    sys.modules["playwright.async_api"] = api
    try:
        from app.render import render_url, shutdown_browser

        try:
            rendered = await render_url("https://example.com/")
        finally:
            await shutdown_browser()
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
    assert rendered.page.status_code == 200
    assert rendered.cookies == {}
    assert launched["proxy"] == {
        "server": "http://proxy.example:8080",
        "username": "alice",
        "password": "s3cret",
    }


def test_redact_url_userinfo_keeps_path_and_query():
    assert (
        redact_url_userinfo("https://alice:s3cret@example.com/private?x=1#f")
        == "https://***:***@example.com/private?x=1#f"
    )
    assert redact_url_userinfo("https://example.com/@alice") == "https://example.com/@alice"


def test_redact_url_userinfo_hides_password_when_port_is_invalid():
    redacted = redact_url_userinfo("https://alice:s3cret@example.com:99999/path?q=1")
    assert "s3cret" not in redacted
    assert "/path?q=1" in redacted
    assert "example.com:99999" in redacted

