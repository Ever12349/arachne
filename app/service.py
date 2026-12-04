"""Orchestrate QPS → cache → fetch/extract → truncate for a single URL."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import httpx

from app import config
from app import render as render_mod
from app.antibot import fetch_with_retries, headers_for_upstream, raise_if_challenge
from app.auto_session import persist_auto_session, resolve_session_material
from app.cache import ResultCache, cache_key, session_fingerprint
from app.errors import (
    BAD_URL,
    CHALLENGE_DETECTED,
    EXTRACT_EMPTY,
    INTERNAL,
    RENDER_FAILED,
    RENDER_UNAVAILABLE,
    UNAUTHORIZED_UPSTREAM,
    ArachneError,
    fetch_failed,
    http_status_for,
    unauthorized_upstream,
    unsupported_content,
)
from app.extract import GenericPreview, apply_max_chars, preview_generic
from app.fetch import FetchedPage, is_html_content_type
from app.headers_policy import filter_request_headers
from app.limits import FixedWindowRateLimiter, Stats
from app.models import ExtractResponse

from app.profiles.apply import extract_with_profile
from app.profiles.loader import ProfileRegistry, resolve_profile
from app.profiles.models import SuggestResponse, SuggestStrategy
from app.profiles.suggest import suggest_from_html
from app.proxy_util import redact_url_userinfo
from app.render import render_url
from app.result_log import (
    detail_for_log,
    message_for_log,
    prepare_result_log,
    start_result_log_write,
    title_for_log,
)
from app.ssrf import parse_http_url
from app.threads import run_in_cpu_pool


@dataclass(frozen=True)
class ExtractResult:
    """Success body plus whether it came from Playwright (for the HTTP header)."""

    response: ExtractResponse
    render_used: bool = False


logger = logging.getLogger("arachne")

_SESSION_PREFIX_LEN = 12
_SKIP_SELECTOR_WAIT = {CHALLENGE_DETECTED, UNAUTHORIZED_UPSTREAM}
_STAGE_FIELDS = (
    "fetch_ms",
    "extract_ms",
    "render_launch_ms",
    "render_goto_ms",
    "render_wait_ms",
)


@dataclass
class _ExtractStages:
    """CPU and network stages for one extract. Render stages live on `RenderTimings`."""

    fetch_ms: float | None = None
    extract_ms: float | None = None

    def set_fetch(self, ms: float) -> None:
        self.fetch_ms = float(ms)

    def add_extract(self, ms: float) -> None:
        value = float(ms)
        self.extract_ms = value if self.extract_ms is None else self.extract_ms + value


def _stage_format(value: float | None) -> tuple[str, object]:
    """`%.2f` when the stage ran (including 0); `-` when it did not."""
    if value is None:
        return "%s", "-"
    return "%.2f", float(value)


def _reject_error_status(page: FetchedPage) -> None:
    if page.status_code < 400:
        return
    detail = {"status_code": page.status_code}
    if page.status_code in {401, 403}:
        raise unauthorized_upstream(
            f"Upstream returned {page.status_code}",
            detail,
        )
    raise fetch_failed(f"Upstream returned {page.status_code}", detail)


def _accept_page(page: FetchedPage) -> None:
    raise_if_challenge(page)
    _reject_error_status(page)
    if not is_html_content_type(page.content_type):
        raise unsupported_content(
            "Unsupported content type",
            {"content_type": page.content_type, "status_code": page.status_code},
        )


def _remember_page(log: dict, page: FetchedPage) -> None:
    """Last page actually held, including one `_accept_page` is about to reject."""
    log["page"] = page


async def _render_once(
    url: str,
    *,
    headers: dict[str, str] | None,
    cookies: dict[str, str] | None,
    render_log: dict,
    render_timings: render_mod.RenderTimings | None = None,
) -> render_mod.RenderedPage:
    """One `render_url` call. `render_attempted` is set only because this runs."""
    render_log["render_attempted"] = 1
    skip_selector_wait = render_log.get("first_error") in _SKIP_SELECTOR_WAIT
    try:
        rendered = await render_url(
            url,
            headers=headers,
            cookies=cookies,
            skip_selector_wait=skip_selector_wait,
            timings=render_timings,
        )
    except ArachneError as exc:
        render_log["render_error"] = exc.code
        raise
    _remember_page(render_log, rendered.page)
    return rendered


async def fetch_ready_page(
    url: str,
    client: httpx.AsyncClient,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    render: bool = False,
    browser_headers: dict[str, str] | None = None,
    escalate_empty: bool = False,
    render_log: dict | None = None,
    stage: _ExtractStages | None = None,
    render_timings: render_mod.RenderTimings | None = None,
) -> tuple[FetchedPage, int, dict[str, str] | None]:
    """Fetch or render, then apply challenge / status / HTML gates.

    Returns `(page, auto_render, browser_cookies)`. `auto_render` is 1 only
    after a successful Playwright fallback. `browser_cookies` is the flattened
    jar after an accepted browser page, and None on the httpx-only path.
    `headers` are for httpx. `browser_headers` are the only headers Playwright
    sees (caller/session values). Default, env, and rotated UA, and the
    injected Accept / Accept-Language, stay off the browser.
    Explicit `render=True` is browser-only and does not run the empty/thin check.
    When `render` is false and the httpx error code is in `ARACHNE_AUTO_RENDER_ON`,
    one render is attempted if `ARACHNE_AUTO_RENDER` is on and Playwright imports.
    Missing Playwright or `render_unavailable` keeps the original error.
    `render_failed` still replaces that error.
    `escalate_empty` (extract only) may try one render when the httpx page is
    empty or thin and `extract_empty` is selected. A page already from Playwright
    is never checked again. Missing Playwright, `render_unavailable`, and
    `render_failed` keep that httpx page. A rendered page that fails
    `_accept_page` raises that error.
    `render_log` may record `render_attempted`, `first_error`, `render_error`,
    `qualified_empty`, and `page` (the last `FetchedPage` held, set before
    `_accept_page`, including a page that gate rejects). Caller holds the
    extract semaphore and has already taken the single QPS slot.
    """
    log = render_log if render_log is not None else {}
    requested = (url or "").strip()
    if render:
        rendered = await _render_once(
            requested,
            headers=browser_headers,
            cookies=cookies,
            render_log=log,
            render_timings=render_timings,
        )
        _accept_page(rendered.page)
        return rendered.page, 0, rendered.cookies

    t_fetch = time.perf_counter()
    try:
        page = await fetch_with_retries(client, requested, headers=headers, cookies=cookies)
    finally:
        if stage is not None:
            stage.set_fetch((time.perf_counter() - t_fetch) * 1000.0)
    _remember_page(log, page)
    try:
        _accept_page(page)
    except ArachneError as exc:
        log["first_error"] = exc.code
        if not config.AUTO_RENDER or exc.code not in config.AUTO_RENDER_ON:
            raise
        if not render_mod.playwright_available():
            raise
        try:
            rendered = await _render_once(
                requested,
                headers=browser_headers,
                cookies=cookies,
                render_log=log,
                render_timings=render_timings,
            )
        except ArachneError as render_exc:
            if render_exc.code == RENDER_UNAVAILABLE:
                raise exc from render_exc
            raise
        _accept_page(rendered.page)
        return rendered.page, 1, rendered.cookies

    if escalate_empty and config.AUTO_RENDER and EXTRACT_EMPTY in config.AUTO_RENDER_ON:
        t_check = time.perf_counter()
        try:
            preview = await run_in_cpu_pool(preview_generic, page.body, page.final_url)
        finally:
            if stage is not None:
                stage.add_extract((time.perf_counter() - t_check) * 1000.0)
        # Same httpx HTML. Dropped when a browser page replaces it.
        log["generic_preview"] = preview
        if preview.needs_render:
            log["qualified_empty"] = 1
            if render_mod.playwright_available():
                try:
                    rendered = await _render_once(
                        requested,
                        headers=browser_headers,
                        cookies=cookies,
                        render_log=log,
                        render_timings=render_timings,
                    )
                except ArachneError as render_exc:
                    if render_exc.code in {RENDER_UNAVAILABLE, RENDER_FAILED}:
                        return page, 0, None
                    raise
                _accept_page(rendered.page)
                log.pop("generic_preview", None)
                return rendered.page, 1, rendered.cookies
    return page, 0, None


async def extract_page(
    url: str,
    client: httpx.AsyncClient,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    render: bool = False,
    site_profile: str | None = None,
    profiles: ProfileRegistry | None = None,
) -> ExtractResponse:
    requested = (url or "").strip()
    page, _auto_render, _browser_cookies = await fetch_ready_page(
        requested,
        client,
        headers=headers,
        cookies=cookies,
        render=render,
        browser_headers=headers,
    )
    return await run_in_cpu_pool(
        _extract_response,
        page,
        requested=requested,
        site_profile=site_profile,
        profiles=profiles,
    )


def _extract_response(
    page: FetchedPage,
    *,
    requested: str,
    site_profile: str | None,
    profiles: ProfileRegistry | None,
    precomputed: GenericPreview | None = None,
) -> ExtractResponse:
    try:
        profile = resolve_profile(profiles, site_profile=site_profile, url=page.final_url)
        return extract_with_profile(
            page.body,
            profile=profile,
            requested_url=requested,
            final_url=page.final_url,
            status_code=page.status_code,
            content_type=page.content_type,
            precomputed=precomputed,
        )
    except ArachneError:
        raise
    except Exception:
        logger.exception("extract failed for %s", redact_url_userinfo(requested))
        raise


def _log_extract(
    *,
    url: str,
    cache_status: str | None,
    latency_ms: float,
    error_code: str | None,
    session_prefix: str,
    profile: str,
    qps_wait_ms: float,
    auto_render: int,
    session_persist: str,
    render_used: bool,
    render_attempted: int,
    first_error: str | None,
    render_error: str | None,
    fetch_ms: float | None,
    extract_ms: float | None,
    render_launch_ms: float | None,
    render_goto_ms: float | None,
    render_wait_ms: float | None,
    final_url: str | None = None,
    upstream_status: int | None = None,
    response: ExtractResponse | None = None,
    error: ArachneError | None = None,
) -> None:
    # Structured fields only: never log Cookie / Authorization / cookies / session plaintext / proxy userinfo.
    # A cancel (neither a success body nor an ArachneError) keeps the short line, plus stage fields.
    # Stage fields are part of the message string. JSON logging does not add top-level keys.
    stage_map = {
        "fetch_ms": fetch_ms,
        "extract_ms": extract_ms,
        "render_launch_ms": render_launch_ms,
        "render_goto_ms": render_goto_ms,
        "render_wait_ms": render_wait_ms,
    }
    head_parts = [
        "extract url=%s",
        "cache=%s",
        "latency_ms=%.2f",
        "error_code=%s",
        "session=%s",
        "profile=%s",
        "qps_wait_ms=%.2f",
    ]
    values: list[object] = [
        redact_url_userinfo(url),
        cache_status or "-",
        latency_ms,
        error_code or "-",
        session_prefix,
        profile or "-",
        qps_wait_ms,
    ]
    for name in _STAGE_FIELDS:
        fmt, token = _stage_format(stage_map[name])
        head_parts.append(f"{name}={fmt}")
        values.append(token)
    head_parts.extend(
        [
            "auto_render=%s",
            "session_persist=%s",
            "render_used=%s",
            "render_attempted=%s",
            "first_error=%s",
            "render_error=%s",
        ]
    )
    values.extend(
        [
            1 if auto_render else 0,
            session_persist,
            1 if render_used else 0,
            1 if render_attempted else 0,
            first_error or "-",
            render_error or "-",
        ]
    )
    head = " ".join(head_parts)
    if response is None and error is None:
        logger.info(head, *values)
        return

    if response is None:
        assert error is not None
        http_status = http_status_for(error.code)
    else:
        http_status = 200
    parts = ["final_url=%s", "status_code=%s", "http_status=%s"]
    values.extend(
        [
            redact_url_userinfo(final_url) if final_url else "-",
            "-" if upstream_status is None else upstream_status,
            http_status,
        ]
    )
    if response is not None:
        parts.extend(
            ["title=%s", "main_text_chars=%s", "links=%s", "images=%s", "truncated=%s"]
        )
        values.extend(
            [
                title_for_log(response.title),
                len(response.main_text),
                len(response.links),
                len(response.images),
                1 if response.truncated else 0,
            ]
        )
        response_body = response.model_dump(mode="json")
        logged_error: str | None = None
    else:
        assert error is not None
        parts.extend(["message=%s", "detail=%s"])
        values.extend([message_for_log(error.message), detail_for_log(error.detail)])
        response_body = {
            "error": {
                "code": error.code,
                "message": error.message,
                "detail": error.detail,
            }
        }
        logged_error = error.code

    pending = None
    if error is None or error.code != BAD_URL:
        pending = prepare_result_log(
            requested_url=url,
            final_url=final_url,
            http_status=http_status,
            upstream_status=upstream_status,
            cache=cache_status,
            latency_ms=latency_ms,
            error_code=logged_error,
            session=session_prefix,
            profile=profile or "-",
            auto_render=auto_render,
            session_persist=session_persist,
            render_used=render_used,
            render_attempted=render_attempted,
            first_error=first_error,
            render_error=render_error,
            response_body=response_body,
            fetch_ms=fetch_ms,
            extract_ms=extract_ms,
            render_launch_ms=render_launch_ms,
            render_goto_ms=render_goto_ms,
            render_wait_ms=render_wait_ms,
        )
    if pending is not None:
        parts.append("log=%s")
        values.append(pending.token)
    logger.info(head + " " + " ".join(parts), *values)
    if pending is not None:
        start_result_log_write(pending)


async def _acquire_qps(limiter: FixedWindowRateLimiter, stats: Stats, slot: dict[str, float]) -> None:
    """One slot per run. `slot['ms']` is set even when acquire raises rate_limited."""
    try:
        slot["ms"] = await limiter.acquire()
    except ArachneError as exc:
        slot["ms"] = float(getattr(exc, "wait_ms", 0.0) or 0.0)
        stats.record_qps_wait(slot["ms"])
        raise
    stats.record_qps_wait(slot["ms"])


async def run_extract(
    *,
    url: str,
    client: httpx.AsyncClient,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    max_chars: int | None = None,
    session_id: str | None = None,
    ua_strategy: str = "default",
    render: bool = False,
    site_profile: str | None = None,
    profiles: ProfileRegistry | None = None,
    cache: ResultCache,
    limiter: FixedWindowRateLimiter,
    semaphore: asyncio.Semaphore,
    stats: Stats,
) -> ExtractResult:
    """QPS → cache lookup → (miss) semaphore → fetch or render / extract → store → max_chars."""
    t0 = time.perf_counter()
    stats.record_request()
    error_code: str | None = None
    cache_status: str | None = None
    session_prefix = "-"
    profile_label = "-"
    requested = (url or "").strip()
    entered_inflight = False
    qps_wait_ms = 0.0
    auto_render = 0
    session_persist = "0"
    render_used = False
    render_log: dict = {}
    final_url: str | None = None
    upstream_status: int | None = None
    outcome_response: ExtractResponse | None = None
    outcome_error: ArachneError | None = None
    stages = _ExtractStages()
    render_timings = render_mod.RenderTimings()

    def finish_log() -> None:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        stats.record_latency(latency_ms)
        _log_extract(
            url=requested,
            cache_status=cache_status,
            latency_ms=latency_ms,
            error_code=error_code,
            session_prefix=session_prefix,
            profile=profile_label,
            qps_wait_ms=qps_wait_ms,
            auto_render=auto_render,
            session_persist=session_persist,
            render_used=render_used,
            render_attempted=int(render_log.get("render_attempted") or 0),
            first_error=render_log.get("first_error") or None,
            render_error=render_log.get("render_error") or None,
            fetch_ms=stages.fetch_ms,
            extract_ms=stages.extract_ms,
            render_launch_ms=render_timings.render_launch_ms,
            render_goto_ms=render_timings.render_goto_ms,
            render_wait_ms=render_timings.render_wait_ms,
            final_url=final_url,
            upstream_status=upstream_status,
            response=outcome_response,
            error=outcome_error,
        )

    try:
        parse_http_url(requested)
        merged = resolve_session_material(requested, session_id, cookies, headers)
        safe_headers = filter_request_headers(merged.headers)
        safe_cookies = dict(merged.cookies)
        fingerprint = session_fingerprint(safe_headers, safe_cookies)
        session_prefix = fingerprint[:_SESSION_PREFIX_LEN]
        strategy = ua_strategy or "default"
        explicit = (site_profile or "").strip() or None
        lookup_profile = resolve_profile(profiles, site_profile=explicit, url=requested)
        lookup_id = lookup_profile.id if lookup_profile else ""
        lookup_version = lookup_profile.version if lookup_profile else ""
        profile_label = f"{lookup_id}@{lookup_version}" if lookup_id else "-"

        qps_slot = {"ms": 0.0}
        try:
            await _acquire_qps(limiter, stats, qps_slot)
        finally:
            qps_wait_ms = qps_slot["ms"]

        stats.enter_in_flight()
        entered_inflight = True
        key = cache_key(
            requested,
            safe_headers,
            safe_cookies,
            render=render,
            ua_strategy=strategy,
            profile_id=lookup_id,
            profile_version=lookup_version,
        )
        entry = await cache.get_entry(key)
        if entry is None and not render:
            entry = await cache.get_entry(
                cache_key(
                    requested,
                    safe_headers,
                    safe_cookies,
                    render=True,
                    ua_strategy=strategy,
                    profile_id=lookup_id,
                    profile_version=lookup_version,
                )
            )
        if entry is not None:
            cache_status = "hit"
            stats.record_cache_hit()
            render_used = entry.render_used
            final_url = entry.response.url
            upstream_status = entry.response.status_code
            outcome_response = apply_max_chars(entry.response, max_chars)
            return ExtractResult(response=outcome_response, render_used=render_used)

        cache_status = "miss"
        stats.record_cache_miss()
        upstream_headers = headers_for_upstream(safe_headers, strategy)
        async with semaphore:
            page, auto_render, browser_cookies = await fetch_ready_page(
                requested,
                client,
                headers=upstream_headers or None,
                cookies=safe_cookies or None,
                render=render,
                browser_headers=safe_headers or None,
                escalate_empty=not render,
                render_log=render_log,
                stage=stages,
                render_timings=render_timings,
            )
            final_url = page.final_url
            upstream_status = page.status_code
            if auto_render:
                stats.record_auto_render()
        session_persist = await run_in_cpu_pool(
            persist_auto_session,
            requested,
            browser_cookies,
            session_id_provided=session_id is not None,
        )
        preview = render_log.get("generic_preview")
        precomputed = preview if isinstance(preview, GenericPreview) else None
        t_extract = time.perf_counter()
        try:
            result = await run_in_cpu_pool(
                _extract_response,
                page,
                requested=requested,
                site_profile=explicit,
                profiles=profiles,
                precomputed=precomputed,
            )
        finally:
            stages.add_extract((time.perf_counter() - t_extract) * 1000.0)
        render_used = bool(auto_render or render)
        if auto_render:
            key = cache_key(
                requested,
                safe_headers,
                safe_cookies,
                render=True,
                ua_strategy=strategy,
                profile_id=lookup_id,
                profile_version=lookup_version,
            )
        # An httpx page that qualified for empty/thin escalation is not stored
        # when the browser page was not accepted. A raised extract_empty never
        # reaches this write.
        if not (render_log.get("qualified_empty") and not auto_render):
            await cache.set(key, result, render_used=render_used)
        outcome_response = apply_max_chars(result, max_chars)
        return ExtractResult(response=outcome_response, render_used=render_used)
    except ArachneError as exc:
        error_code = exc.code
        outcome_error = exc
        stats.record_error(exc.code)
        raise
    except Exception:
        error_code = INTERNAL
        stats.record_error(INTERNAL)
        logger.exception("unhandled extract error")
        outcome_error = ArachneError(INTERNAL, "Internal server error")
        raise outcome_error from None
    finally:
        if final_url is None:
            held = render_log.get("page")
            if isinstance(held, FetchedPage):
                final_url = held.final_url or None
                upstream_status = held.status_code
        if entered_inflight:
            stats.leave_in_flight()
        finish_log()


def _log_suggest(
    *,
    url: str,
    strategy: str,
    latency_ms: float,
    error_code: str | None,
    session_prefix: str,
    qps_wait_ms: float,
    auto_render: int,
    render_attempted: int,
    first_error: str | None,
    render_error: str | None,
) -> None:
    logger.info(
        "suggest url=%s strategy=%s latency_ms=%.2f error_code=%s session=%s "
        "qps_wait_ms=%.2f auto_render=%s render_attempted=%s first_error=%s render_error=%s",
        redact_url_userinfo(url),
        strategy or "-",
        latency_ms,
        error_code or "-",
        session_prefix,
        qps_wait_ms,
        1 if auto_render else 0,
        1 if render_attempted else 0,
        first_error or "-",
        render_error or "-",
    )


async def run_suggest(
    *,
    url: str,
    client: httpx.AsyncClient,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    session_id: str | None = None,
    render: bool = False,
    strategy: SuggestStrategy = "heuristic",
    limiter: FixedWindowRateLimiter,
    semaphore: asyncio.Semaphore,
    stats: Stats,
) -> SuggestResponse:
    """QPS → semaphore fetch/render → heuristic/LLM suggest. No cache, no disk write."""
    t0 = time.perf_counter()
    stats.record_request()
    error_code: str | None = None
    session_prefix = "-"
    requested = (url or "").strip()
    entered_inflight = False
    used_strategy = strategy or "heuristic"
    qps_wait_ms = 0.0
    auto_render = 0
    render_log: dict = {}

    try:
        parse_http_url(requested)
        merged = resolve_session_material(requested, session_id, cookies, headers)
        safe_headers = filter_request_headers(merged.headers)
        safe_cookies = dict(merged.cookies)
        fingerprint = session_fingerprint(safe_headers, safe_cookies)
        session_prefix = fingerprint[:_SESSION_PREFIX_LEN]

        qps_slot = {"ms": 0.0}
        try:
            await _acquire_qps(limiter, stats, qps_slot)
        finally:
            qps_wait_ms = qps_slot["ms"]

        stats.enter_in_flight()
        entered_inflight = True
        upstream_headers = headers_for_upstream(safe_headers, "default")
        async with semaphore:
            page, auto_render, _browser_cookies = await fetch_ready_page(
                requested,
                client,
                headers=upstream_headers or None,
                cookies=safe_cookies or None,
                render=render,
                browser_headers=safe_headers or None,
                render_log=render_log,
            )
            if auto_render:
                stats.record_auto_render()
        result = await suggest_from_html(page.body, url=page.final_url, strategy=used_strategy)
        used_strategy = result.evidence.strategy_used
        return result
    except ArachneError as exc:
        error_code = exc.code
        stats.record_error(exc.code)
        raise
    except Exception:
        error_code = INTERNAL
        stats.record_error(INTERNAL)
        logger.exception("unhandled suggest error")
        raise ArachneError(INTERNAL, "Internal server error") from None
    finally:
        if entered_inflight:
            stats.leave_in_flight()
        latency_ms = (time.perf_counter() - t0) * 1000.0
        stats.record_latency(latency_ms)
        _log_suggest(
            url=requested,
            strategy=used_strategy,
            latency_ms=latency_ms,
            error_code=error_code,
            session_prefix=session_prefix,
            qps_wait_ms=qps_wait_ms,
            auto_render=auto_render,
            render_attempted=int(render_log.get("render_attempted") or 0),
            first_error=render_log.get("first_error") or None,
            render_error=render_log.get("render_error") or None,
        )
