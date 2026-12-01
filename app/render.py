"""Optional Playwright HTML render. Dynamically imported so the default install stays browser-free."""

from __future__ import annotations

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


async def render_url(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> RenderedPage:
    """Headless Chromium goto(wait_until=domcontentloaded).

    SSRF-checks the URL (scheme, public IP, egress allowlist) first. The browser
    still connects by hostname — we do not pin-IP in Playwright. `headers` are
    sent as given: User-Agent becomes `user_agent`, the rest `extra_http_headers`.
    This function does not invent a UA, Accept, or Accept-Language.
    The render budget starts immediately before `chromium.launch`. After
    domcontentloaded, a short selector wait uses the time still left.
    """
    await assert_public_http_url(url)
    if not playwright_available():
        raise render_unavailable()

    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise render_unavailable() from exc

    hdrs = dict(headers or {})
    user_agent = hdrs.pop("User-Agent", None)
    proxy = playwright_proxy()
    launch_kwargs: dict[str, object] = {
        "headless": True,
        "args": ["--disable-dev-shm-usage"],
    }
    if proxy is not None:
        launch_kwargs["proxy"] = proxy

    try:
        async with async_playwright() as playwright:
            # Budget starts here so Chromium launch counts and import/SSRF do not.
            deadline = time.monotonic() + float(config.RENDER_TIMEOUT)
            browser = await playwright.chromium.launch(**launch_kwargs)
            try:
                context_kwargs: dict[str, object] = {}
                if user_agent:
                    context_kwargs["user_agent"] = user_agent
                if hdrs:
                    context_kwargs["extra_http_headers"] = hdrs
                if config.RENDER_LOCALE:
                    context_kwargs["locale"] = config.RENDER_LOCALE
                if config.RENDER_TIMEZONE:
                    context_kwargs["timezone_id"] = config.RENDER_TIMEZONE
                context = await browser.new_context(**context_kwargs)
                if cookies:
                    await context.add_cookies(
                        [{"name": name, "value": value, "url": url} for name, value in cookies.items()]
                    )
                page = await context.new_page()
                goto_timeout = max(_remaining_ms(deadline), 1)
                response = await page.goto(url, wait_until="domcontentloaded", timeout=goto_timeout)
                if config.RENDER_WAIT_SECONDS > 0:
                    remaining_ms = _remaining_ms(deadline)
                    if remaining_ms > 0:
                        wait_ms = min(max(int(config.RENDER_WAIT_SECONDS * 1000), 1), remaining_ms)
                        try:
                            await page.wait_for_selector(_MAIN_SELECTOR, timeout=wait_ms)
                        except PlaywrightTimeoutError:
                            pass
                html = await page.content()
                final_url = page.url
                status_code = response.status if response is not None else 200
                content_type = "text/html"
                if response is not None:
                    content_type = response.headers.get("content-type") or "text/html"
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
            finally:
                await browser.close()
    except ArachneError:
        raise
    except Exception:
        logger.info("render failed url=%s", redact_url_userinfo(url))
        raise render_failed() from None
