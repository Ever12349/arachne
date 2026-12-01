"""Defensive antibot: timeout/connect retries, UA rotation, challenge-page detection."""

from __future__ import annotations

import asyncio
import logging
import random

import httpx

from app import config
from app.errors import FETCH_FAILED, TIMEOUT, ArachneError, challenge_detected
from app.fetch import FetchedPage, fetch_url, is_html_content_type

logger = logging.getLogger("arachne")

# High-precision markers (lowercase). Prefer CF/challenge tokens over generic "please wait".
CHALLENGE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "cf-challenge",
    "_cf_chl",
    "attention required",
    "challenge-platform",
    "cf-browser-verification",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "why have i been blocked",
    "managed challenge",
    "please enable js and disable any ad blocker",
)

# Vendor tokens that also appear in ordinary articles. 401/403 only.
STATUS_CHALLENGE_MARKERS = ("datadome", "var dd=")

# Small static pool for ua_strategy=rotate. Same generation, desktop only.
# Explicit User-Agent from caller/session still wins.
UA_POOL: tuple[str, ...] = (
    config.DEFAULT_USER_AGENT,
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.2 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:160.0) Gecko/20100101 Firefox/160.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:160.0) Gecko/20100101 Firefox/160.0",
)


def looks_like_challenge(body: str, status_code: int | None = None) -> bool:
    if not body:
        return False
    lowered = body.lower()
    if any(marker in lowered for marker in CHALLENGE_MARKERS):
        return True
    if status_code in (401, 403):
        return any(marker in lowered for marker in STATUS_CHALLENGE_MARKERS)
    return False


def raise_if_challenge(page: FetchedPage) -> None:
    """Challenge detection runs after fetch. 4xx that are not 401/403 stay fetch_failed."""
    if page.status_code in {401, 403}:
        if looks_like_challenge(page.body, status_code=page.status_code):
            raise challenge_detected(
                "Upstream returned a bot challenge page",
                {"status_code": page.status_code},
            )
        return
    if 200 <= page.status_code < 300 and is_html_content_type(page.content_type):
        if looks_like_challenge(page.body, status_code=page.status_code):
            raise challenge_detected(
                "Upstream returned a bot challenge page",
                {"status_code": page.status_code},
            )


def is_retryable(exc: ArachneError) -> bool:
    if exc.code == TIMEOUT:
        return True
    return exc.code == FETCH_FAILED and exc.detail.get("kind") == "connect"


def backoff_delay(retry_index: int) -> float:
    """`retry_index` is 0 for the first retry (after the initial attempt)."""
    delays = config.RETRY_BACKOFF_SECONDS or [0.5, 1.0]
    if retry_index < len(delays):
        return delays[retry_index]
    return delays[-1]


def pick_rotated_ua() -> str:
    return random.choice(UA_POOL)


def accept_for_ua(user_agent: str) -> str:
    """Document Accept for the User-Agent that will actually be sent.

    Substring checks are case-sensitive. ``Chrome/`` is first because a Chrome
    UA also contains ``Safari/``.
    """
    if "Chrome/" in user_agent:
        return config.CHROME_ACCEPT
    if "Firefox/" in user_agent:
        return config.FIREFOX_ACCEPT
    if "Version/" in user_agent and "Safari/" in user_agent:
        return config.FIREFOX_ACCEPT
    return config.CHROME_ACCEPT


def headers_for_upstream(headers: dict[str, str], ua_strategy: str) -> dict[str, str]:
    """Choose UA, then fill Accept and Accept-Language when the caller did not.

    Caller/session User-Agent wins over rotate and the default UA. Accept follows
    that chosen UA. Caller/session Accept and Accept-Language always win.
    """
    out = dict(headers)
    if "User-Agent" not in out:
        if ua_strategy == "rotate":
            out["User-Agent"] = pick_rotated_ua()
        else:
            out["User-Agent"] = config.USER_AGENT
    if "Accept" not in out:
        out["Accept"] = accept_for_ua(out.get("User-Agent", ""))
    if "Accept-Language" not in out:
        out["Accept-Language"] = config.ACCEPT_LANGUAGE
    return out


async def fetch_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
) -> FetchedPage:
    """Retry only timeout/connect errors. Never retry 4xx or challenge pages."""
    attempts = max(int(config.MAX_RETRIES), 0) + 1
    last_error: ArachneError | None = None
    for i in range(attempts):
        try:
            return await fetch_url(client, url, headers=headers, cookies=cookies)
        except ArachneError as exc:
            last_error = exc
            if not is_retryable(exc) or i >= attempts - 1:
                raise
            delay = backoff_delay(i)
            logger.info("fetch retry attempt=%s delay_s=%s error_code=%s", i + 2, delay, exc.code)
            await asyncio.sleep(delay)
    assert last_error is not None
    raise last_error
