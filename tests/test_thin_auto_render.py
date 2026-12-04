"""Empty and thin httpx pages may auto-render once, and only from run_extract."""

from __future__ import annotations

import asyncio
import logging

import pytest

from app.cache import ResultCache, cache_key
from app.errors import ArachneError, extract_empty, render_failed
from app.extract import article_text, html_needs_render, preview_generic
from app.fetch import FetchedPage
from app.limits import FixedWindowRateLimiter, Stats
from app.render import RenderedPage
from app.service import run_extract, run_suggest
from tests.conftest import CHALLENGE_CF_HTML, EMPTY_HTML, FIXTURES, SAMPLE_HTML

THIN_HTML = (FIXTURES / "thin_shell.html").read_text(encoding="utf-8")
URL = "https://example.com/article"
_EMPTY_ON = frozenset({"challenge_detected", "unauthorized_upstream", "extract_empty"})


def _page(body: str, url: str = URL, *, status_code: int = 200) -> FetchedPage:
    return FetchedPage(
        requested_url=url,
        final_url=url,
        status_code=status_code,
        content_type="text/html; charset=utf-8",
        body=body,
    )


def _rendered(page: FetchedPage, cookies: dict[str, str] | None = None) -> RenderedPage:
    return RenderedPage(page=page, cookies=dict(cookies or {}))


def _enable(monkeypatch: pytest.MonkeyPatch, *, thin: int = 80) -> None:
    monkeypatch.setattr("app.config.AUTO_RENDER", True)
    monkeypatch.setattr("app.config.AUTO_RENDER_ON", _EMPTY_ON)
    monkeypatch.setattr("app.config.THIN_MAIN_CHARS", thin)
    monkeypatch.setattr("app.render.playwright_available", lambda: True)


async def _run_extract(monkeypatch: pytest.MonkeyPatch, *, cache: ResultCache | None = None, **kwargs):
    # An empty ResultCache is falsy because it defines __len__. Do not use `or`.
    if cache is None:
        cache = ResultCache()
    return await run_extract(
        url=URL,
        client=None,  # type: ignore[arg-type]
        cache=cache,
        limiter=FixedWindowRateLimiter(qps=100),
        semaphore=asyncio.Semaphore(1),
        stats=Stats(),
        **kwargs,
    )


def test_thin_shell_trafilatura_is_under_the_default_limit():
    text = article_text(THIN_HTML, URL)
    assert 0 < len(text) < 80
    assert len(article_text(SAMPLE_HTML, URL)) >= 80
    assert article_text(EMPTY_HTML, URL) == ""
    assert html_needs_render(THIN_HTML, URL) is True
    assert html_needs_render(EMPTY_HTML, URL) is True
    assert html_needs_render(SAMPLE_HTML, URL) is False
    assert html_needs_render("", URL) is True


def test_thin_limit_zero_keeps_titled_page_and_still_flags_empty(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.config.THIN_MAIN_CHARS", 0)
    assert html_needs_render(THIN_HTML, URL) is False
    assert html_needs_render(EMPTY_HTML, URL) is True


def test_blank_thin_env_uses_default(monkeypatch: pytest.MonkeyPatch):
    from app.config import _env_int

    monkeypatch.setenv("ARACHNE_THIN_MAIN_CHARS", "   ")
    assert _env_int("ARACHNE_THIN_MAIN_CHARS", 80) == 80
    monkeypatch.delenv("ARACHNE_THIN_MAIN_CHARS", raising=False)
    assert _env_int("ARACHNE_THIN_MAIN_CHARS", 80) == 80


@pytest.mark.asyncio
async def test_thin_page_renders_once_and_a_repeat_uses_the_render_cache(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    calls = {"fetch": 0, "render": 0, "check": 0}
    real_check = preview_generic

    def counting(html: str, final_url: str):
        calls["check"] += 1
        return real_check(html, final_url)

    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        calls["fetch"] += 1
        return _page(THIN_HTML, url)

    async def fake_render(url: str, **_kwargs) -> RenderedPage:
        calls["render"] += 1
        return _rendered(_page(SAMPLE_HTML, url))

    _enable(monkeypatch)
    monkeypatch.setattr("app.service.preview_generic", counting)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    cache = ResultCache()
    with caplog.at_level(logging.INFO, logger="arachne"):
        result = await _run_extract(monkeypatch, cache=cache)
    assert result.response.title
    assert result.render_used is True
    assert calls == {"fetch": 1, "render": 1, "check": 1}
    assert await cache.get(cache_key(URL, {}, {})) is None
    assert await cache.get(cache_key(URL, {}, {}, render=True)) is not None
    assert "auto_render=1" in caplog.text
    assert "render_attempted=1" in caplog.text
    assert "first_error=-" in caplog.text
    assert "render_error=-" in caplog.text

    await _run_extract(monkeypatch, cache=cache)
    assert calls["render"] == 1
    assert calls["check"] == 1


@pytest.mark.asyncio
async def test_rendered_page_still_thin_is_cached_as_render(monkeypatch: pytest.MonkeyPatch):
    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(THIN_HTML, url)

    async def fake_render(url: str, **_kwargs) -> RenderedPage:
        calls["render"] += 1
        return _rendered(_page(THIN_HTML, url))

    calls = {"render": 0}
    _enable(monkeypatch)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    cache = ResultCache()
    result = await _run_extract(monkeypatch, cache=cache)
    assert result.render_used is True
    assert result.response.title == "Shell Headline"
    assert calls["render"] == 1
    assert await cache.get(cache_key(URL, {}, {})) is None
    stored = await cache.get(cache_key(URL, {}, {}, render=True))
    assert stored is not None
    assert stored.title == "Shell Headline"


@pytest.mark.asyncio
async def test_missing_playwright_returns_thin_page_uncached(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(THIN_HTML, url)

    async def fake_render(*_args, **_kwargs) -> RenderedPage:
        raise AssertionError("render_url must not run")

    _enable(monkeypatch)
    monkeypatch.setattr("app.render.playwright_available", lambda: False)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    cache = ResultCache()
    with caplog.at_level(logging.INFO, logger="arachne"):
        result = await _run_extract(monkeypatch, cache=cache)
    assert result.response.title == "Shell Headline"
    assert result.render_used is False
    assert await cache.get(cache_key(URL, {}, {})) is None
    assert await cache.get(cache_key(URL, {}, {}, render=True)) is None
    assert "auto_render=0" in caplog.text
    assert "render_attempted=0" in caplog.text
    assert "first_error=-" in caplog.text
    assert "render_error=-" in caplog.text


@pytest.mark.asyncio
async def test_render_failed_returns_thin_page_uncached(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(THIN_HTML, url)

    async def fake_render(*_args, **_kwargs) -> RenderedPage:
        raise render_failed()

    _enable(monkeypatch)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    cache = ResultCache()
    with caplog.at_level(logging.INFO, logger="arachne"):
        result = await _run_extract(monkeypatch, cache=cache)
    assert result.response.title == "Shell Headline"
    assert result.render_used is False
    assert await cache.get(cache_key(URL, {}, {})) is None
    assert await cache.get(cache_key(URL, {}, {}, render=True)) is None
    assert "auto_render=0" in caplog.text
    assert "render_attempted=1" in caplog.text
    assert "first_error=-" in caplog.text
    assert "render_error=render_failed" in caplog.text


@pytest.mark.asyncio
async def test_rejected_render_does_not_return_the_thin_page(monkeypatch: pytest.MonkeyPatch):
    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(THIN_HTML, url)

    async def fake_render(url: str, **_kwargs) -> RenderedPage:
        return _rendered(_page(CHALLENGE_CF_HTML, url, status_code=403))

    _enable(monkeypatch)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    cache = ResultCache()
    with pytest.raises(ArachneError) as exc:
        await _run_extract(monkeypatch, cache=cache)
    assert exc.value.code == "challenge_detected"
    assert await cache.get(cache_key(URL, {}, {})) is None
    assert await cache.get(cache_key(URL, {}, {}, render=True)) is None


@pytest.mark.asyncio
async def test_empty_page_stays_extract_empty_when_render_fails(monkeypatch: pytest.MonkeyPatch):
    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(EMPTY_HTML, url)

    async def fake_render(*_args, **_kwargs) -> RenderedPage:
        raise render_failed()

    _enable(monkeypatch)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    cache = ResultCache()
    with pytest.raises(ArachneError) as exc:
        await _run_extract(monkeypatch, cache=cache)
    assert exc.value.code == "extract_empty"
    assert await cache.get(cache_key(URL, {}, {})) is None
    assert await cache.get(cache_key(URL, {}, {}, render=True)) is None


@pytest.mark.asyncio
async def test_accepted_empty_render_persists_before_extract_empty(monkeypatch: pytest.MonkeyPatch):
    order: list[str] = []

    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(EMPTY_HTML, url)

    async def fake_render(url: str, **_kwargs) -> RenderedPage:
        return _rendered(_page(EMPTY_HTML, url), {"sid": "from-browser"})

    def spy_persist(url: str, cookies, *, session_id_provided: bool) -> str:
        order.append("persist")
        assert cookies == {"sid": "from-browser"}
        assert session_id_provided is False
        return "1"

    def spy_extract(*_args, **_kwargs):
        order.append("extract")
        raise extract_empty()

    _enable(monkeypatch)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    monkeypatch.setattr("app.service.persist_auto_session", spy_persist)
    monkeypatch.setattr("app.service._extract_response", spy_extract)
    with pytest.raises(ArachneError) as exc:
        await _run_extract(monkeypatch)
    assert exc.value.code == "extract_empty"
    assert order == ["persist", "extract"]


@pytest.mark.asyncio
async def test_thin_zero_skips_titled_page_but_empty_still_renders(monkeypatch: pytest.MonkeyPatch):
    calls = {"render": 0}

    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(body["html"], url)

    async def fake_render(url: str, **_kwargs) -> RenderedPage:
        calls["render"] += 1
        return _rendered(_page(SAMPLE_HTML, url))

    body = {"html": THIN_HTML}
    _enable(monkeypatch, thin=0)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    cache = ResultCache()
    result = await _run_extract(monkeypatch, cache=cache)
    assert calls["render"] == 0
    assert result.render_used is False
    assert await cache.get(cache_key(URL, {}, {})) is not None

    body["html"] = EMPTY_HTML
    rendered = await _run_extract(monkeypatch, cache=ResultCache())
    assert calls["render"] == 1
    assert rendered.render_used is True


@pytest.mark.asyncio
async def test_without_empty_token_thin_page_caches(monkeypatch: pytest.MonkeyPatch):
    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(THIN_HTML, url)

    async def fake_render(*_args, **_kwargs) -> RenderedPage:
        raise AssertionError("empty token is off")

    _enable(monkeypatch)
    monkeypatch.setattr(
        "app.config.AUTO_RENDER_ON",
        frozenset({"challenge_detected", "unauthorized_upstream"}),
    )
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    cache = ResultCache()
    result = await _run_extract(monkeypatch, cache=cache)
    assert result.render_used is False
    assert await cache.get(cache_key(URL, {}, {})) is not None
    assert await cache.get(cache_key(URL, {}, {}, render=True)) is None


@pytest.mark.asyncio
async def test_suggest_does_not_escalate_thin_or_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    calls = {"render": 0, "fetch": 0}

    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        calls["fetch"] += 1
        return _page(body["html"], url)

    async def fake_render(*_args, **_kwargs) -> RenderedPage:
        calls["render"] += 1
        raise AssertionError("suggest must not render a thin or empty page")

    body = {"html": THIN_HTML}
    _enable(monkeypatch)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    with caplog.at_level(logging.INFO, logger="arachne"):
        for html in (THIN_HTML, EMPTY_HTML):
            body["html"] = html
            try:
                await run_suggest(
                    url=URL,
                    client=None,  # type: ignore[arg-type]
                    limiter=FixedWindowRateLimiter(qps=100),
                    semaphore=asyncio.Semaphore(1),
                    stats=Stats(),
                )
            except ArachneError as exc:
                assert exc.code == "extract_empty"
    assert calls["fetch"] == 2
    assert calls["render"] == 0
    assert "suggest " in caplog.text
    assert "render_attempted=0" in caplog.text
    assert "first_error=-" in caplog.text
    assert "render_error=-" in caplog.text


@pytest.mark.asyncio
async def test_challenge_render_failure_logs_the_httpx_code(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture):
    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(CHALLENGE_CF_HTML, url, status_code=403)

    async def fake_render(*_args, **_kwargs) -> RenderedPage:
        raise render_failed()

    _enable(monkeypatch)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    with caplog.at_level(logging.INFO, logger="arachne"):
        with pytest.raises(ArachneError) as exc:
            await _run_extract(monkeypatch)
    assert exc.value.code == "render_failed"
    assert "first_error=challenge_detected" in caplog.text
    assert "render_error=render_failed" in caplog.text
    assert "render_attempted=1" in caplog.text


@pytest.mark.asyncio
async def test_explicit_render_does_not_run_the_empty_check(monkeypatch: pytest.MonkeyPatch):
    checks = {"n": 0}

    def counting(*_args, **_kwargs) -> bool:
        checks["n"] += 1
        return True

    async def fake_render(url: str, **_kwargs) -> RenderedPage:
        return _rendered(_page(THIN_HTML, url))

    _enable(monkeypatch)
    monkeypatch.setattr("app.service.preview_generic", counting)
    monkeypatch.setattr("app.service.render_url", fake_render)
    result = await _run_extract(monkeypatch, render=True)
    assert checks["n"] == 0
    assert result.render_used is True


@pytest.mark.asyncio
async def test_non_thin_generic_path_runs_trafilatura_once(monkeypatch: pytest.MonkeyPatch):
    import trafilatura

    calls = {"extract": 0, "meta": 0}
    real_extract = trafilatura.extract
    real_meta = trafilatura.extract_metadata

    def counting_extract(*args, **kwargs):
        calls["extract"] += 1
        return real_extract(*args, **kwargs)

    def counting_meta(*args, **kwargs):
        calls["meta"] += 1
        return real_meta(*args, **kwargs)

    monkeypatch.setattr(trafilatura, "extract", counting_extract)
    monkeypatch.setattr(trafilatura, "extract_metadata", counting_meta)

    async def fake_fetch(_client, url, **_kwargs) -> FetchedPage:
        return _page(SAMPLE_HTML, url)

    async def fake_render(*_args, **_kwargs) -> RenderedPage:
        raise AssertionError("a non-thin page must not render")

    _enable(monkeypatch)
    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.render_url", fake_render)
    result = await _run_extract(monkeypatch)
    assert result.render_used is False
    assert result.response.main_text
    assert calls == {"extract": 1, "meta": 1}
