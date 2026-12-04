"""Playwright context: caller headers only, locale/timezone, and the render budget."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
import types
from contextlib import contextmanager
from pathlib import Path

import pytest

from app import config
from app.cache import ResultCache
from app.config import CHROME_ACCEPT, DEFAULT_ACCEPT_LANGUAGE, USER_AGENT
from app.errors import ArachneError
from app.fetch import FetchedPage
from app.limits import FixedWindowRateLimiter, Stats
from app.render import RenderedPage
from app.service import run_extract
from tests.conftest import CHALLENGE_CF_HTML, FIXTURES, SAMPLE_HTML

THIN_HTML = (FIXTURES / "thin_shell.html").read_text(encoding="utf-8")
REPO = Path(__file__).resolve().parents[1]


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
        status = int(behavior.get("status", 200))
        headers = {"content-type": "text/html"}

    class _Page:
        url = "https://example.com/final"

        async def goto(self, url, **kwargs):
            recorded["goto"] = {"url": url, **kwargs}
            recorded["goto_n"] = int(recorded.get("goto_n", 0)) + 1
            action = behavior.get("goto")
            if action == "timeout":
                raise _Timeout("goto")
            if action in {"closed", "closed-once"}:
                if action == "closed-once":
                    behavior["goto"] = None
                raise behavior["closed_error"]("Target page, context or browser has been closed")
            if callable(action):
                result = action()
                if asyncio.iscoroutine(result):
                    await result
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
            recorded["closes"] = int(recorded.get("closes", 0)) + 1

    class _Chromium:
        async def launch(self, **kwargs):
            recorded["launch"] = dict(kwargs)
            recorded["launches"] = int(recorded.get("launches", 0)) + 1
            action = behavior.get("launch")
            if callable(action):
                result = action()
                if asyncio.iscoroutine(result):
                    await result
            return _Browser()

    class _TargetClosed(Exception):
        pass

    behavior["closed_error"] = _TargetClosed

    class _Playwright:
        chromium = _Chromium()

        async def start(self):
            recorded["starts"] = int(recorded.get("starts", 0)) + 1
            return self

        async def stop(self):
            recorded["stops"] = int(recorded.get("stops", 0)) + 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    def async_playwright():
        return _Playwright()

    pkg = types.ModuleType("playwright")
    api = types.ModuleType("playwright.async_api")
    api.TimeoutError = _Timeout
    api.TargetClosedError = behavior["closed_error"]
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
    from app.render import render_url, shutdown_browser

    clock = {"now": 1_000.0}
    _freeze_clock(monkeypatch, clock)
    if behavior is None:
        behavior = {}
    behavior["clock"] = clock
    with _installed_playwright(recorded, behavior):
        try:
            return await render_url("https://example.com/", **kwargs)
        finally:
            await shutdown_browser()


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
    assert exc.value.detail == {}
    assert "content" not in recorded
    assert recorded["launches"] == 1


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
    assert recorded["launches"] == 1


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

    async def fake_render(url: str, *, headers=None, cookies=None, **_kwargs) -> RenderedPage:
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

    async def fake_render(url: str, *, headers=None, cookies=None, **_kwargs) -> RenderedPage:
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

    async def fake_render(url: str, *, headers=None, cookies=None, **_kwargs) -> RenderedPage:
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


def test_render_wait_defaults_to_three_and_concurrency_env():
    script = (
        "from app.config import RENDER_CONCURRENCY, RENDER_WAIT_SECONDS\n"
        "print(f'{RENDER_WAIT_SECONDS} {RENDER_CONCURRENCY}')\n"
    )
    env = os.environ.copy()
    env.pop("ARACHNE_RENDER_WAIT_SECONDS", None)
    env.pop("ARACHNE_RENDER_CONCURRENCY", None)
    out = subprocess.check_output([sys.executable, "-c", script], env=env, text=True, cwd=REPO)
    assert out.strip() == "3.0 2"
    for raw, expected in (("0", "1"), ("-4", "1"), ("   ", "2"), ("6", "6")):
        env["ARACHNE_RENDER_CONCURRENCY"] = raw
        out = subprocess.check_output([sys.executable, "-c", script], env=env, text=True, cwd=REPO)
        assert out.strip() == f"3.0 {expected}"
    env["ARACHNE_RENDER_CONCURRENCY"] = "nope"
    failed = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        cwd=REPO,
        capture_output=True,
        text=True,
    )
    assert failed.returncode != 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_navigation_status_401_or_403_skips_selector_wait(
    monkeypatch: pytest.MonkeyPatch,
    public_dns,
    status: int,
):
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    recorded: dict = {}
    rendered = await _render(monkeypatch, recorded, {"status": status})
    assert "wait" not in recorded
    assert recorded["content"] is True
    assert rendered.page.status_code == status


@pytest.mark.asyncio
async def test_skip_selector_wait_flag_skips_but_still_reads_html(
    monkeypatch: pytest.MonkeyPatch,
    public_dns,
):
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 3.0)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    recorded: dict = {}
    await _render(monkeypatch, recorded, skip_selector_wait=True)
    assert "wait" not in recorded
    assert recorded["content"] is True


@pytest.mark.asyncio
async def test_two_renders_share_one_chromium_and_shutdown_closes_it(
    monkeypatch: pytest.MonkeyPatch,
    public_dns,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 0)
    monkeypatch.setattr("app.config.RENDER_TIMEOUT", 15.0)
    from app.render import render_url, shutdown_browser

    recorded: dict = {}
    behavior: dict = {}

    def slow_launch() -> None:
        # Unit tests replace asyncio.sleep with an instant no-op. Burn real time.
        end = time.perf_counter() + 0.05
        while time.perf_counter() < end:
            pass

    behavior["launch"] = slow_launch
    caplog.set_level(logging.INFO, logger="arachne")
    with _installed_playwright(recorded, behavior):
        try:
            first = await _run(monkeypatch, render=True)
            second = await _run(monkeypatch, render=True)
        finally:
            launches = recorded["launches"]
            closes_before = recorded.get("closes", 0)
            await shutdown_browser()
    pending = [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "arachne-result-log" and not task.done()
    ]
    if pending:
        await asyncio.gather(*pending)
    assert first.render_used is True
    assert second.response.title
    assert launches == 1
    assert closes_before == 0
    assert recorded["closes"] == 1
    assert recorded["stops"] == 1
    lines = [line for line in caplog.text.splitlines() if "extract url=" in line]
    assert len(lines) == 2
    assert re.search(r"fetch_ms=- extract_ms=\d+\.\d{2} render_launch_ms=\d+\.\d{2} ", lines[0])
    assert "render_wait_ms=0.00" in lines[0]
    assert "render_goto_ms=" in lines[0]
    launch = re.search(r"render_launch_ms=(\d+\.\d{2})", lines[0])
    assert launch is not None and float(launch.group(1)) >= 40.0
    assert re.search(
        r"fetch_ms=- extract_ms=\d+\.\d{2} render_launch_ms=0\.00 render_goto_ms=\d+\.\d{2} render_wait_ms=0\.00 ",
        lines[1],
    )
    files = sorted(Path(str(config.RESULT_LOG_DIR)).rglob("*.json"))
    assert len(files) == 2
    bodies = [json.loads(path.read_text(encoding="utf-8")) for path in files]
    for body in bodies:
        keys = list(body)
        start = keys.index("latency_ms")
        assert keys[start + 1 : start + 6] == [
            "fetch_ms",
            "extract_ms",
            "render_launch_ms",
            "render_goto_ms",
            "render_wait_ms",
        ]
        assert keys[start + 6] == "error_code"
        assert body["fetch_ms"] is None
        assert isinstance(body["extract_ms"], float)
        assert isinstance(body["render_launch_ms"], float)
        assert isinstance(body["render_goto_ms"], float)
        assert body["render_wait_ms"] == 0.0
    assert any(body["render_launch_ms"] == 0.0 for body in bodies)
    assert any(body["render_launch_ms"] >= 40.0 for body in bodies)


@pytest.mark.asyncio
async def test_closed_browser_relaunches_once_in_the_same_render(
    monkeypatch: pytest.MonkeyPatch,
    public_dns,
):
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 0)
    recorded: dict = {}
    rendered = await _render(monkeypatch, recorded, {"goto": "closed-once"})
    assert rendered.page.body
    assert recorded["launches"] == 2
    assert recorded["goto_n"] == 2
    assert recorded["content"] is True


@pytest.mark.asyncio
async def test_second_closed_browser_is_still_render_failed(
    monkeypatch: pytest.MonkeyPatch,
    public_dns,
):
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 0)
    recorded: dict = {}
    with pytest.raises(ArachneError) as exc:
        await _render(monkeypatch, recorded, {"goto": "closed"})
    assert exc.value.code == "render_failed"
    assert exc.value.message == "Browser render failed"
    assert exc.value.detail == {}
    assert recorded["launches"] == 2
    assert recorded["goto_n"] == 2
    assert "content" not in recorded


@pytest.mark.asyncio
async def test_render_concurrency_queues_outside_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
    public_dns,
):
    monkeypatch.setattr("app.config.RENDER_CONCURRENCY", 1)
    monkeypatch.setattr("app.config.RENDER_TIMEOUT", 0.3)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 0)
    from app.render import render_url, shutdown_browser

    recorded: dict = {}
    behavior: dict = {}
    release = asyncio.Event()

    async def _tick() -> None:
        """Let other tasks run. The autouse retry fixture makes asyncio.sleep instant."""
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        loop.call_soon(fut.set_result, None)
        await fut

    async def hold_first() -> None:
        if recorded.get("goto_n") == 1:
            await release.wait()
            return
        if recorded["goto"]["timeout"] <= 1:
            raise TimeoutError("queue time was charged to the render budget")

    behavior["goto"] = hold_first
    with _installed_playwright(recorded, behavior):
        try:
            first = asyncio.create_task(render_url("https://example.com/a"))
            for _ in range(50):
                if recorded.get("goto_n") == 1:
                    break
                await _tick()
            assert recorded.get("goto_n") == 1
            second = asyncio.create_task(render_url("https://example.com/b"))
            for _ in range(20):
                await _tick()
            assert not second.done()
            assert recorded.get("goto_n") == 1
            # Real wait while the second render is queued. Queue time must not
            # shrink the budget that starts after the slot is acquired.
            time.sleep(0.45)
            release.set()
            pages = await asyncio.wait_for(asyncio.gather(first, second), timeout=2)
        finally:
            await shutdown_browser()
    assert [page.page.status_code for page in pages] == [200, 200]
    assert recorded["launches"] == 1


@pytest.mark.asyncio
async def test_concurrency_below_one_still_renders(monkeypatch: pytest.MonkeyPatch, public_dns):
    monkeypatch.setattr("app.config.RENDER_CONCURRENCY", 0)
    monkeypatch.setattr("app.config.RENDER_LOCALE", None)
    monkeypatch.setattr("app.config.RENDER_TIMEZONE", None)
    monkeypatch.setattr("app.config.RENDER_WAIT_SECONDS", 0)
    recorded: dict = {}
    rendered = await asyncio.wait_for(_render(monkeypatch, recorded), timeout=2)
    assert rendered.page.status_code == 200
    assert recorded["launches"] == 1


@pytest.mark.asyncio
async def test_challenge_and_unauthorized_pass_skip_selector_wait(monkeypatch: pytest.MonkeyPatch):
    seen: dict = {}

    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        if seen.get("mode") == "unauthorized":
            return FetchedPage(
                requested_url=url,
                final_url=url,
                status_code=401,
                content_type="text/html",
                body="<html><title>No</title><p>denied</p></html>",
            )
        return FetchedPage(
            requested_url=url,
            final_url=url,
            status_code=403,
            content_type="text/html",
            body=CHALLENGE_CF_HTML,
        )

    async def fake_render(url: str, **kwargs) -> RenderedPage:
        seen["skip"] = kwargs.get("skip_selector_wait")
        return RenderedPage(page=_html_page(url), cookies={})

    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    monkeypatch.setattr("app.render.playwright_available", lambda: True)
    await _run(monkeypatch, render=False)
    assert seen["skip"] is True
    seen["mode"] = "unauthorized"
    await _run(monkeypatch, render=False)
    assert seen["skip"] is True

    seen.clear()

    async def thin_fetch(_client, url, **_kwargs) -> FetchedPage:
        return FetchedPage(
            requested_url=url,
            final_url=url,
            status_code=200,
            content_type="text/html",
            body=THIN_HTML,
        )

    monkeypatch.setattr("app.service.fetch_with_retries", thin_fetch)
    monkeypatch.setattr("app.config.AUTO_RENDER", True)
    monkeypatch.setattr(
        "app.config.AUTO_RENDER_ON",
        frozenset({"challenge_detected", "unauthorized_upstream", "extract_empty"}),
    )
    monkeypatch.setattr("app.config.THIN_MAIN_CHARS", 80)
    await _run(monkeypatch, render=False)
    assert seen["skip"] is False
    await _run(monkeypatch, render=True)
    assert seen["skip"] is False
