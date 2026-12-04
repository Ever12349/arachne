"""Optional Playwright HTML render. Dynamically imported so the default install stays browser-free."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from app import config
from app.errors import ArachneError, render_failed, render_unavailable
from app.fetch import FetchedPage
from app.proxy_util import playwright_proxy, redact_url_userinfo
from app.ssrf import assert_public_http_url

logger = logging.getLogger("arachne")

_MAIN_SELECTOR = "article, main, [role=main]"

# Process-wide Chromium. The lock covers ensure / relaunch / shutdown only,
# never navigation. It is recreated when the running loop changes so tests
# that use a fresh loop do not await a lock bound to a dead one.
_browser_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None
_shutting_down = False
_playwright: object | None = None
_browser: object | None = None
_generation = 0
_render_slots: asyncio.Semaphore | None = None
_render_slots_limit: int | None = None


def _remaining_ms(deadline: float) -> int:
    """Milliseconds left until `deadline`. Zero means the budget is spent.

    A positive remainder below 1ms is reported as 1. Playwright treats a
    timeout of 0 as its own default.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return 0
    millis = int(remaining * 1000)
    return millis if millis > 0 else 1


@dataclass(frozen=True)
class RenderedPage:
    """Browser fetch plus the cookie jar captured before the context closes."""

    page: FetchedPage
    cookies: dict[str, str]


@dataclass
class RenderTimings:
    """Mutable side channel. Stages are written as they finish, including 0."""

    render_launch_ms: float | None = None
    render_goto_ms: float | None = None
    render_wait_ms: float | None = None

    def add(self, name: str, ms: float) -> None:
        current = getattr(self, name)
        value = float(ms)
        setattr(self, name, value if current is None else float(current) + value)


def flatten_playwright_cookies(raw: object) -> dict[str, str]:
    """name → value. The same name later in the list wins. Domain is not filtered."""
    if not isinstance(raw, list):
        return {}
    out: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        value = item.get("value")
        if isinstance(name, str) and isinstance(value, str):
            out[name] = value
    return out


def playwright_available() -> bool:
    try:
        import playwright.async_api  # noqa: F401
    except ImportError:
        return False
    return True


def _concurrency_limit() -> int:
    """`ARACHNE_RENDER_CONCURRENCY`, with values below 1 treated as 1."""
    try:
        value = int(config.RENDER_CONCURRENCY)
    except (TypeError, ValueError):
        return 1
    return value if value >= 1 else 1


def _lock() -> asyncio.Lock:
    """Module-level lock for the running loop. A new loop gets a new lock."""
    global _browser_lock, _lock_loop, _render_slots, _render_slots_limit
    global _browser, _playwright
    loop = asyncio.get_running_loop()
    if _browser_lock is None or _lock_loop is not loop:
        _browser_lock = asyncio.Lock()
        _lock_loop = loop
        _render_slots = None
        _render_slots_limit = None
        # Objects from the previous loop cannot be awaited here.
        _browser = None
        _playwright = None
    return _browser_lock


def _connected(browser: object | None) -> bool:
    if browser is None:
        return False
    check = getattr(browser, "is_connected", None)
    if not callable(check):
        return True
    try:
        return bool(check())
    except Exception:
        return False


async def _close_browser_unlocked() -> None:
    """Drop the shared browser. Caller holds the lock. Does not stop Playwright."""
    global _browser, _generation
    browser = _browser
    _browser = None
    if browser is None:
        return
    _generation += 1
    try:
        await browser.close()
    except Exception:
        return


async def _launch_unlocked(factory: object) -> None:
    """Start Playwright if needed and launch Chromium. Caller holds the lock."""
    global _playwright, _browser, _generation
    if _shutting_down:
        raise render_failed()
    if _playwright is None:
        _playwright = await factory().start()  # type: ignore[operator]
    proxy = playwright_proxy()
    launch_kwargs: dict[str, object] = {
        "headless": True,
        "args": ["--disable-dev-shm-usage"],
    }
    if proxy is not None:
        launch_kwargs["proxy"] = proxy
    _browser = await _playwright.chromium.launch(**launch_kwargs)  # type: ignore[attr-defined]
    _generation += 1


async def _ensure_browser(factory: object) -> tuple[object, bool, int]:
    """Return `(browser, already_healthy, generation)`."""
    async with _lock():
        if _shutting_down:
            raise render_failed()
        if _connected(_browser):
            return _browser, True, _generation
        if _browser is not None:
            await _close_browser_unlocked()
        await _launch_unlocked(factory)
        return _browser, False, _generation


async def _relaunch_browser(factory: object, seen_gen: int) -> tuple[object, bool, int]:
    """Cold-start after a closed browser, unless shutdown or a peer already did."""
    async with _lock():
        if _shutting_down:
            raise render_failed()
        if _connected(_browser) and _generation != seen_gen:
            return _browser, False, _generation
        if _browser is None and _generation != seen_gen:
            raise render_failed()
        await _close_browser_unlocked()
        if _shutting_down:
            raise render_failed()
        await _launch_unlocked(factory)
        return _browser, True, _generation


async def _render_semaphore() -> asyncio.Semaphore:
    """Lazy semaphore from the current limit. Rebuilt when the limit or loop changes."""
    global _render_slots, _render_slots_limit
    limit = _concurrency_limit()
    if (
        _render_slots is not None
        and _render_slots_limit == limit
        and _lock_loop is asyncio.get_running_loop()
    ):
        return _render_slots
    async with _lock():
        limit = _concurrency_limit()
        if _render_slots is None or _render_slots_limit != limit:
            _render_slots = asyncio.Semaphore(limit)
            _render_slots_limit = limit
        return _render_slots


async def shutdown_browser() -> None:
    """Close the shared browser and Playwright driver. Safe to call more than once."""
    global _playwright, _render_slots, _render_slots_limit, _shutting_down
    async with _lock():
        _shutting_down = True
        try:
            await _close_browser_unlocked()
            playwright = _playwright
            _playwright = None
            if playwright is not None:
                stop = getattr(playwright, "stop", None)
                if callable(stop):
                    try:
                        await stop()
                    except Exception:
                        pass
            _render_slots = None
            _render_slots_limit = None
        finally:
            _shutting_down = False


def _is_closed_target(exc: BaseException, closed_type: type | None) -> bool:
    """Playwright closed-browser/page errors only. Timeouts and business errors are not."""
    if isinstance(exc, ArachneError):
        return False
    if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError":
        return False
    if closed_type is not None and isinstance(exc, closed_type):
        return True
    if type(exc).__name__ == "TargetClosedError":
        return True
    text = str(exc).lower()
    return (
        "target closed" in text
        or "has been closed" in text
        or "browser closed" in text
        or "connection closed" in text
    )


async def _close_quiet(context: object) -> None:
    close = getattr(context, "close", None)
    if not callable(close):
        return
    try:
        await close()
    except Exception:
        return


async def _open_page(
    browser: object,
    *,
    url: str,
    user_agent: str | None,
    extra_headers: dict[str, str],
    cookies: dict[str, str] | None,
    skip_selector_wait: bool,
    deadline: float,
    timings: RenderTimings,
    timeout_type: type,
) -> RenderedPage:
    """One context, navigation, optional selector wait, then HTML. Context is closed."""
    context_kwargs: dict[str, object] = {}
    if user_agent:
        context_kwargs["user_agent"] = user_agent
    if extra_headers:
        context_kwargs["extra_http_headers"] = extra_headers
    if config.RENDER_LOCALE:
        context_kwargs["locale"] = config.RENDER_LOCALE
    if config.RENDER_TIMEZONE:
        context_kwargs["timezone_id"] = config.RENDER_TIMEZONE

    goto_noted = False
    wait_noted = False
    wait_started = False
    t_goto = time.perf_counter()
    t_wait = t_goto
    context = None
    try:
        context = await browser.new_context(**context_kwargs)  # type: ignore[attr-defined]
        if cookies:
            await context.add_cookies(
                [{"name": name, "value": value, "url": url} for name, value in cookies.items()]
            )
        page = await context.new_page()
        goto_timeout = max(_remaining_ms(deadline), 1)
        response = await page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
        timings.add("render_goto_ms", (time.perf_counter() - t_goto) * 1000.0)
        goto_noted = True

        status_code = response.status if response is not None else 200
        content_type = "text/html"
        if response is not None:
            content_type = response.headers.get("content-type") or "text/html"
        skip_wait = (
            skip_selector_wait
            or status_code in {401, 403}
            or config.RENDER_WAIT_SECONDS <= 0
            or _remaining_ms(deadline) <= 0
        )
        t_wait = time.perf_counter()
        wait_started = True
        if skip_wait:
            timings.add("render_wait_ms", 0.0)
            wait_noted = True
        else:
            remaining_ms = _remaining_ms(deadline)
            wait_ms = min(max(int(config.RENDER_WAIT_SECONDS * 1000), 1), remaining_ms)
            try:
                await page.wait_for_selector(_MAIN_SELECTOR, timeout=wait_ms)
            except timeout_type:
                pass
            timings.add("render_wait_ms", (time.perf_counter() - t_wait) * 1000.0)
            wait_noted = True

        html = await page.content()
        final_url = page.url
        browser_cookies = flatten_playwright_cookies(await context.cookies())
        return RenderedPage(
            page=FetchedPage(
                requested_url=url,
                final_url=final_url,
                status_code=status_code,
                content_type=content_type,
                body=html,
            ),
            cookies=browser_cookies,
        )
    except BaseException:
        if not goto_noted:
            timings.add("render_goto_ms", (time.perf_counter() - t_goto) * 1000.0)
        elif wait_started and not wait_noted:
            timings.add("render_wait_ms", (time.perf_counter() - t_wait) * 1000.0)
        raise
    finally:
        if context is not None:
            await _close_quiet(context)


async def _time_browser(
    factory: object,
    timings: RenderTimings,
    seen_gen: int | None,
) -> tuple[object, int]:
    """Ensure or relaunch, and record launch time. `seen_gen` None means first ensure."""
    t0 = time.perf_counter()
    try:
        if seen_gen is None:
            browser, already, generation = await _ensure_browser(factory)
            launched = not already
        else:
            browser, launched, generation = await _relaunch_browser(factory, seen_gen)
    except BaseException:
        timings.add("render_launch_ms", (time.perf_counter() - t0) * 1000.0)
        raise
    if launched:
        timings.add("render_launch_ms", (time.perf_counter() - t0) * 1000.0)
    else:
        timings.add("render_launch_ms", 0.0)
    return browser, generation


async def render_url(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    skip_selector_wait: bool = False,
    timings: RenderTimings | None = None,
) -> RenderedPage:
    """Headless Chromium goto(wait_until=domcontentloaded) on the shared browser.

    SSRF-checks the URL (scheme, public IP, egress allowlist) first. The browser
    still connects by hostname — we do not pin-IP in Playwright. `headers` are
    sent as given: User-Agent becomes `user_agent`, the rest `extra_http_headers`.
    This function does not invent a UA, Accept, or Accept-Language.
    Each call opens and closes its own context. The shared browser starts on the
    first render. The render budget starts after a concurrency slot is acquired
    and before the browser is ensured, so queue time is outside the budget and
    launch time is inside it. After domcontentloaded, a short selector wait uses
    the time still left unless `skip_selector_wait` is set, the navigation status
    is 401 or 403, the wait setting is not positive, or the budget is spent.
    A closed browser mid-navigation drops the shared instance and cold-starts once.
    """
    await assert_public_http_url(url)
    if not playwright_available():
        raise render_unavailable()

    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
        import playwright.async_api as playwright_api
    except ImportError as exc:
        raise render_unavailable() from exc

    closed_type = getattr(playwright_api, "TargetClosedError", None)
    if not isinstance(closed_type, type):
        closed_type = None
    box = timings if timings is not None else RenderTimings()
    hdrs = dict(headers or {})
    user_agent = hdrs.pop("User-Agent", None)
    sem = await _render_semaphore()
    async with sem:
        deadline = time.monotonic() + float(config.RENDER_TIMEOUT)
        try:
            browser, generation = await _time_browser(async_playwright, box, None)
            relaunched = False
            while True:
                try:
                    return await _open_page(
                        browser,
                        url=url,
                        user_agent=user_agent,
                        extra_headers=hdrs,
                        cookies=cookies,
                        skip_selector_wait=skip_selector_wait,
                        deadline=deadline,
                        timings=box,
                        timeout_type=PlaywrightTimeoutError,
                    )
                except ArachneError:
                    raise
                except Exception as exc:
                    if relaunched or not _is_closed_target(exc, closed_type):
                        raise
                    browser, generation = await _time_browser(async_playwright, box, generation)
                    relaunched = True
        except ArachneError:
            raise
        except Exception:
            logger.info("render failed url=%s", redact_url_userinfo(url))
            raise render_failed() from None
