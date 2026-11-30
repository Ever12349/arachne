"""Playwright context: caller headers only, locale/timezone, and the render budget."""

from __future__ import annotations

import asyncio
import sys
import types
from contextlib import contextmanager

import pytest

from app.cache import ResultCache
from app.config import CHROME_ACCEPT, DEFAULT_ACCEPT_LANGUAGE, USER_AGENT
from app.errors import ArachneError
from app.fetch import FetchedPage
from app.limits import FixedWindowRateLimiter, Stats
from app.render import RenderedPage
from app.service import run_extract
from tests.conftest import CHALLENGE_CF_HTML, SAMPLE_HTML


def _html_page(url: str = "https://example.com/") -> FetchedPage:
    return FetchedPage(
        requested_url=url,
        final_url=url,
        status_code=200,
        content_type="text/html; charset=utf-8",
        body=SAMPLE_HTML,
    )


@contextmanager
def _installed_playwright(recorded: dict, behavior: dict):
    """Minimal async Playwright so render_url can run without a browser."""

    class _Timeout(Exception):
        pass

    class _Response:
        status = 200
        headers = {"content-type": "text/html"}

    class _Page:
        url = "https://example.com/final"

        async def goto(self, url, **kwargs):
            recorded["goto"] = {"url": url, **kwargs}
            action = behavior.get("goto")
            if action == "timeout":
                raise _Timeout("goto")
            if callable(action):
                action()
            return _Response()

        async def wait_for_selector(self, selector, **kwargs):
            recorded["wait"] = {"selector": selector, **kwargs}
            action = behavior.get("wait")
            if action == "timeout":
                raise _Timeout("selector")
            if action == "boom":
                raise RuntimeError("selector failed")
            return None

        async def content(self):
            recorded["content"] = True
            return "<html><title>Rendered</title><article>body text</article></html>"

    class _Context:
        async def add_cookies(self, cookies):
            return None

        async def cookies(self):
            return []

        async def new_page(self):
            return _Page()

    class _Browser:
        async def new_context(self, **kwargs):
            recorded["context"] = dict(kwargs)
            return _Context()

        async def close(self):
            return None

    class _Chromium:
        async def launch(self, **kwargs):
            recorded["launch"] = dict(kwargs)
            action = behavior.get("launch")
            if callable(action):
                action()
            return _Browser()

    class _Playwright:
        chromium = _Chromium()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    def async_playwright():
        return _Playwright()

    pkg = types.ModuleType("playwright")
    api = types.ModuleType("playwright.async_api")
    api.TimeoutError = _Timeout
    api.async_playwright = async_playwright
    pkg.async_api = api
    names = ("playwright", "playwright.async_api")
    saved = {name: sys.modules.get(name) for name in names}
    sys.modules["playwright"] = pkg
    sys.modules["playwright.async_api"] = api
    try:
        yield
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def _freeze_clock(monkeypatch: pytest.MonkeyPatch, clock: dict[str, float]) -> None:
    monkeypatch.setattr("app.render.time.monotonic", lambda: clock["now"])


async def _render(monkeypatch: pytest.MonkeyPatch, recorded: dict, behavior: dict | None = None, **kwargs):
    from app.render import render_url

    clock = {"now": 1_000.0}
    _freeze_clock(monkeypatch, clock)
    if behavior is None:
        behavior = {}
    behavior["clock"] = clock
    with _installed_playwright(recorded, behavior):
        return await render_url("https://example.com/", **kwargs)


def test_render_locale_and_timezone_env_empty_versus_unset(monkeypatch: pytest.MonkeyPatch):
    from app.config import _env_optional_str

    monkeypatch.delenv("ARACHNE_RENDER_LOCALE", raising=False)
    assert _env_optional_str("ARACHNE_RENDER_LOCALE", "zh-CN") == "zh-CN"
    monkeypatch.setenv("ARACHNE_RENDER_LOCALE", "")
    assert _env_optional_str("ARACHNE_RENDER_LOCALE", "zh-CN") is None
    monkeypatch.setenv("ARACHNE_RENDER_LOCALE", "   ")
    assert _env_optional_str("ARACHNE_RENDER_LOCALE", "zh-CN") is None
    monkeypatch.setenv("ARACHNE_RENDER_LOCALE", "en-US")
    assert _env_optional_str("ARACHNE_RENDER_LOCALE", "zh-CN") == "en-US"

    monkeypatch.delenv("ARACHNE_RENDER_TIMEZONE", raising=False)
    assert _env_optional_str("ARACHNE_RENDER_TIMEZONE", "Asia/Shanghai") == "Asia/Shanghai"
    monkeypatch.setenv("ARACHNE_RENDER_TIMEZONE", "")
    assert _env_optional_str("ARACHNE_RENDER_TIMEZONE", "Asia/Shanghai") is None
    monkeypatch.setenv("ARACHNE_RENDER_TIMEZONE", "UTC")
    assert _env_optional_str("ARACHNE_RENDER_TIMEZONE", "Asia/Shanghai") == "UTC"


@pytest.mark.asyncio
async def test_default_locale_and_timezone_are_passed(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_TIMEOUT", 15.0)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    monkeypatch.setattr("app.config.RENDER_LOCALE", "zh-CN")
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", "Asia/Shanghai")
    recorded: dict = {}
    rendered = await _render(monkeypatch, recorded)
    assert rendered.page.status_code == 200
    assert recorded["context"]["locale"] == "zh-CN"
    assert recorded["context"]["timezone_id"] == "Asia/Shanghai"
    assert "user_agent" not in recorded["context"]
    assert "extra_http_headers" not in recorded["context"]
    assert "viewport" not in recorded["context"]
    assert recorded["launch"]["headless"] is True
    assert recorded["goto"]["wait_until"] == "domcontentloaded"
    assert recorded["goto"]["timeout"] == 15_000
    assert recorded["wait"] == {"selector": "article, main, [role=main]", "timeout": 3_000}
    assert recorded["content"] is True


@pytest.mark.asyncio
async def test_explicit_locale_and_timezone_are_passed(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_LOCALE", "en-US")
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", "UTC")
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    recorded: dict = {}
    await _render(monkeypatch, recorded)
    assert recorded["context"]["locale"] == "en-US"
    assert recorded["context"]["timezone_id"] == "UTC"


@pytest.mark.asyncio
async def test_empty_locale_and_timezone_are_omitted(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", "")
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 0)
    recorded: dict = {}
    await _render(monkeypatch, recorded)
    assert "locale" not in recorded["context"]
    assert "timezone_id" not in recorded["context"]
    assert "user_agent" not in recorded["context"]


@pytest.mark.asyncio
async def test_caller_ua_reaches_context_without_default_accept(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    recorded: dict = {}
    await _render(
        monkeypatch,
        recorded,
        headers={"User-Agent": "Caller/9", "Accept": "text/html"},
    )
    assert recorded["context"]["user_agent"] == "Caller/9"
    assert recorded["context"]["extra_http_headers"] == {"Accept": "text/html"}
    assert DEFAULT_ACCEPT_LANGUAGE not in recorded["context"]["extra_http_headers"].values()
    assert USER_AGENT not in recorded["context"].values()
    assert CHROME_ACCEPT not in recorded["context"]["extra_http_headers"].values()


@pytest.mark.asyncio
async def test_selector_timeout_still_returns_content(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    recorded: dict = {}
    rendered = await _render(monkeypatch, recorded, {"wait": "timeout"})
    assert recorded["content"] is True
    assert "Rendered" in rendered.page.body


@pytest.mark.asyncio
async def test_goto_timeout_is_render_failed(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    recorded: dict = {}
    with pytest.raises(ArachneError) as exc:
        await _render(monkeypatch, recorded, {"goto": "timeout"})
    assert exc.value.code == "render_failed"
    assert "content" not in recorded


@pytest.mark.asyncio
async def test_other_selector_error_is_render_failed(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    recorded: dict = {}
    with pytest.raises(ArachneError) as exc:
        await _render(monkeypatch, recorded, {"wait": "boom"})
    assert exc.value.code == "render_failed"
    assert "content" not in recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_seconds", [0, -1])
async def test_non_positive_wait_skips_selector(monkeypatch: pytest.MonkeyPatch, public_dns, wait_seconds: float):
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", wait_seconds)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    recorded: dict = {}
    rendered = await _render(monkeypatch, recorded)
    assert "wait" not in recorded
    assert recorded["content"] is True
    assert rendered.page.body


@pytest.mark.asyncio
async def test_no_time_left_after_goto_skips_selector(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_TIMEOUT", 15.0)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    recorded: dict = {}
    behavior: dict = {}

    def _exhaust() -> None:
        behavior["clock"]["now"] += 100

    behavior["goto"] = _exhaust
    rendered = await _render(monkeypatch, recorded, behavior)
    assert "wait" not in recorded
    assert recorded["content"] is True
    assert rendered.page.body


@pytest.mark.asyncio
async def test_goto_timeout_is_never_zero(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_TIMEOUT", 0)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    recorded: dict = {}
    await _render(monkeypatch, recorded)
    assert recorded["goto"]["timeout"] == 1
    assert "wait" not in recorded

    monkeypatch.setattr("app.config.RENDER_TIMEOUT", 15.0)
    recorded.clear()

    def _consume_launch() -> None:
        behavior["clock"]["now"] += 100

    behavior = {"launch": _consume_launch}
    await _render(monkeypatch, recorded, behavior)
    assert recorded["goto"]["timeout"] == 1


async def _run(monkeypatch: pytest.MonkeyPatch, **kwargs):
    return await run_extract(
        url="https://example.com/article",
        client=None,  # type: ignore[arg-type]
        cache=ResultCache(),
        limiter=FixedWindowRateLimiter(qps=100),
        semaphore=asyncio.Semaphore(1),
        stats=Stats(),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_explicit_render_sends_only_caller_headers(monkeypatch: pytest.MonkeyPatch):
    seen: dict = {}

    async def fake_render(url: str, *, headers=None, cookies=None) -> RenderedPage:
        seen["headers"] = headers
        return RenderedPage(page=_html_page(url), cookies={})

    monkeypatch.setattr("app.service.render_url", fake_render)
    monkeypatch.setattr("app.render.playwright_available", lambda: True)
    result = await _run(
        monkeypatch,
        render=True,
        headers={"User-Agent": "Caller/9", "Accept": "text/html", "X-Custom": "no"},
    )
    assert result.response.title
    assert seen["headers"] == {"User-Agent": "Caller/9", "Accept": "text/html"}


@pytest.mark.asyncio
async def test_explicit_render_without_caller_headers_injects_nothing(monkeypatch: pytest.MonkeyPatch):
    seen: dict = {}

    async def fake_render(url: str, *, headers=None, cookies=None) -> RenderedPage:
        seen["headers"] = headers
        return RenderedPage(page=_html_page(url), cookies={})

    monkeypatch.setattr("app.service.render_url", fake_render)
    monkeypatch.setattr("app.render.playwright_available", lambda: True)
    await _run(monkeypatch, render=True)
    assert seen["headers"] is None


@pytest.mark.asyncio
async def test_auto_render_keeps_defaults_on_httpx_only(monkeypatch: pytest.MonkeyPatch):
    seen: dict = {}

    async def fake_fetch(_client, _url, *, headers=None, cookies=None) -> FetchedPage:
        seen["httpx"] = dict(headers or {})
        return FetchedPage(
            requested_url=_url,
            final_url=_url,
            status_code=403,
            content_type="text/html",
            body=CHALLENGE_CF_HTML,
        )

    async def fake_render(url: str, *, headers=None, cookies=None) -> RenderedPage:
        seen["browser"] = headers
        return RenderedPage(page=_html_page(url), cookies={})

    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    monkeypatch.setattr("app.render.playwright_available", lambda: True)
    await _run(monkeypatch, render=False, headers={"Referer": "https://caller.example/"})
    assert seen["httpx"]["User-Agent"] == USER_AGENT
    assert seen["httpx"]["Accept"] == CHROME_ACCEPT
    assert seen["httpx"]["Accept-Language"] == DEFAULT_ACCEPT_LANGUAGE
    assert seen["httpx"]["Referer"] == "https://caller.example/"
    assert seen["browser"] == {"Referer": "https://caller.example/"}
