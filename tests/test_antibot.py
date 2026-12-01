"""Retries, UA rotation, and high-precision challenge detection."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.antibot import (
    UA_POOL,
    accept_for_ua,
    backoff_delay,
    headers_for_upstream,
    is_retryable,
    looks_like_challenge,
)
from app.config import CHROME_ACCEPT, DEFAULT_USER_AGENT, FIREFOX_ACCEPT, USER_AGENT
from app.errors import ArachneError, fetch_failed, timeout_error
from app.fetch import FetchedPage, ssrf_request_hook
from app.main import app
from tests.conftest import (
    CHALLENGE_ATTENTION_HTML,
    CHALLENGE_CF_HTML,
    CHALLENGE_DATADOME_HTML,
    SAMPLE_HTML,
    set_high_qps,
)


def test_challenge_markers_match_fixtures():
    assert looks_like_challenge(CHALLENGE_CF_HTML) is True
    assert looks_like_challenge(CHALLENGE_ATTENTION_HTML) is True
    assert looks_like_challenge(CHALLENGE_DATADOME_HTML) is True
    assert looks_like_challenge(SAMPLE_HTML) is False
    assert looks_like_challenge("") is False
    assert looks_like_challenge("Please wait while the article loads.") is False


def test_datadome_vendor_tokens_match_only_on_401_and_403():
    article = "<html><title>Markets</title><p>DataDome</p></html>"
    assert looks_like_challenge(article) is False
    assert looks_like_challenge(article, status_code=200) is False
    assert looks_like_challenge("datadome") is False
    assert looks_like_challenge("var dd=") is False
    assert looks_like_challenge("datadome", status_code=200) is False
    assert looks_like_challenge("var dd=", status_code=200) is False
    assert looks_like_challenge("datadome", status_code=404) is False
    assert looks_like_challenge("var dd=", status_code=404) is False
    assert looks_like_challenge("datadome", status_code=401) is True
    assert looks_like_challenge("var dd=", status_code=401) is True
    assert looks_like_challenge("datadome", status_code=403) is True
    assert looks_like_challenge("var dd=", status_code=403) is True


def test_retryable_only_timeout_and_connect():
    assert is_retryable(timeout_error()) is True
    assert is_retryable(fetch_failed("x", {"kind": "connect"})) is True
    assert is_retryable(fetch_failed("x", {"kind": "ssl"})) is False
    assert is_retryable(fetch_failed("x")) is False
    assert is_retryable(ArachneError("challenge_detected", "nope")) is False
    assert is_retryable(ArachneError("too_large", "nope")) is False


def test_backoff_uses_configured_delays(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.config.RETRY_BACKOFF_SECONDS", [0.5, 1.0])
    assert backoff_delay(0) == 0.5
    assert backoff_delay(1) == 1.0
    assert backoff_delay(2) == 1.0


def test_explicit_ua_wins_over_rotate(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.antibot.UA_POOL", ("RotateAgent/1.0",))
    monkeypatch.setattr("app.config.ACCEPT_LANGUAGE", "zh-CN,zh;q=0.9")
    headers = headers_for_upstream({"User-Agent": "Caller/9"}, "rotate")
    assert headers["User-Agent"] == "Caller/9"
    assert headers["Accept"] == CHROME_ACCEPT
    assert headers["Accept-Language"] == "zh-CN,zh;q=0.9"


def test_rotate_picks_from_pool_when_no_ua(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.antibot.UA_POOL", ("RotateAgent/1.0",))
    headers = headers_for_upstream({}, "rotate")
    assert headers["User-Agent"] == "RotateAgent/1.0"
    assert headers["Accept"] == CHROME_ACCEPT


def test_default_strategy_uses_configured_ua():
    from app.config import ACCEPT_LANGUAGE

    headers = headers_for_upstream({}, "default")
    assert headers["User-Agent"] == USER_AGENT
    assert headers["Accept"] == accept_for_ua(USER_AGENT)
    assert headers["Accept-Language"] == ACCEPT_LANGUAGE


def test_caller_accept_and_language_win():
    headers = headers_for_upstream(
        {"Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"},
        "default",
    )
    assert headers["Accept"] == "text/html"
    assert headers["Accept-Language"] == "en-US,en;q=0.9"
    assert headers["User-Agent"] == USER_AGENT


def test_accept_follows_rotated_ua(monkeypatch: pytest.MonkeyPatch):
    safari = UA_POOL[1]
    monkeypatch.setattr("app.antibot.UA_POOL", (safari,))
    headers = headers_for_upstream({}, "rotate")
    assert headers["User-Agent"] == safari
    assert headers["Accept"] == FIREFOX_ACCEPT


def test_accept_for_ua_checks_chrome_before_safari():
    assert "Chrome/" in DEFAULT_USER_AGENT and "Safari/" in DEFAULT_USER_AGENT
    assert accept_for_ua(DEFAULT_USER_AGENT) == CHROME_ACCEPT
    assert accept_for_ua(UA_POOL[1]) == FIREFOX_ACCEPT
    assert accept_for_ua(UA_POOL[2]) == FIREFOX_ACCEPT
    assert accept_for_ua(UA_POOL[3]) == FIREFOX_ACCEPT
    assert accept_for_ua("Caller/9") == CHROME_ACCEPT
    assert accept_for_ua("Mozilla firefox/160.0") == CHROME_ACCEPT


def test_ua_pool_is_four_desktop_slots():
    assert UA_POOL == (
        DEFAULT_USER_AGENT,
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.2 Safari/605.1.15",
        "Mozilla/5.0 (X11; Linux x86_64; rv:160.0) Gecko/20100101 Firefox/160.0",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:160.0) Gecko/20100101 Firefox/160.0",
    )
    assert "Mobile" not in " ".join(UA_POOL)


def test_blank_user_agent_and_accept_language_env_use_defaults(monkeypatch: pytest.MonkeyPatch):
    from app.config import DEFAULT_ACCEPT_LANGUAGE, _env_nonempty

    monkeypatch.delenv("ARACHNE_USER_AGENT", raising=False)
    assert _env_nonempty("ARACHNE_USER_AGENT", DEFAULT_USER_AGENT) == DEFAULT_USER_AGENT
    monkeypatch.setenv("ARACHNE_USER_AGENT", "")
    assert _env_nonempty("ARACHNE_USER_AGENT", DEFAULT_USER_AGENT) == DEFAULT_USER_AGENT
    monkeypatch.setenv("ARACHNE_USER_AGENT", "   ")
    assert _env_nonempty("ARACHNE_USER_AGENT", DEFAULT_USER_AGENT) == DEFAULT_USER_AGENT
    monkeypatch.setenv("ARACHNE_USER_AGENT", "MyAgent/1.0")
    assert _env_nonempty("ARACHNE_USER_AGENT", DEFAULT_USER_AGENT) == "MyAgent/1.0"

    monkeypatch.delenv("ARACHNE_ACCEPT_LANGUAGE", raising=False)
    assert _env_nonempty("ARACHNE_ACCEPT_LANGUAGE", DEFAULT_ACCEPT_LANGUAGE) == DEFAULT_ACCEPT_LANGUAGE
    monkeypatch.setenv("ARACHNE_ACCEPT_LANGUAGE", "  ")
    assert _env_nonempty("ARACHNE_ACCEPT_LANGUAGE", DEFAULT_ACCEPT_LANGUAGE) == DEFAULT_ACCEPT_LANGUAGE


def _client_with_handler(monkeypatch: pytest.MonkeyPatch, handler):
    def fake_create() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=True,
            event_hooks={"request": [ssrf_request_hook]},
        )

    monkeypatch.setattr("app.main.create_http_client", fake_create)
    return TestClient(app)


def test_timeout_is_retried_then_succeeds(public_dns, monkeypatch: pytest.MonkeyPatch):
    counts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        counts["n"] += 1
        if counts["n"] < 3:
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(
            200,
            content=SAMPLE_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    sleeps: list[float] = []

    async def record(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("app.antibot.asyncio.sleep", record)
    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 200
    assert counts["n"] == 3
    assert sleeps == [0.5, 1.0]


def test_connect_error_is_retried(public_dns, monkeypatch: pytest.MonkeyPatch):
    counts = {"n": 0}

    async def forbid_aia(_url: str):
        raise AssertionError("connect errors must not chase AIA")

    monkeypatch.setattr("app.fetch.recover_verify_context", forbid_aia)

    def handler(request: httpx.Request) -> httpx.Response:
        counts["n"] += 1
        raise httpx.ConnectError("connection refused", request=request)

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 502
    body = response.json()["error"]
    assert body["code"] == "fetch_failed"
    assert body["detail"]["kind"] == "connect"
    assert counts["n"] == 3


def test_ssl_chain_error_is_not_retried(public_dns, monkeypatch: pytest.MonkeyPatch):
    counts = {"n": 0, "aia": 0}

    async def no_recover(_url: str):
        counts["aia"] += 1
        return None

    monkeypatch.setattr("app.fetch.recover_verify_context", no_recover)

    def handler(request: httpx.Request) -> httpx.Response:
        counts["n"] += 1
        raise httpx.ConnectError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "unable to get local issuer certificate",
            request=request,
        )

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 502
    body = response.json()["error"]
    assert body["code"] == "fetch_failed"
    assert body["detail"]["kind"] == "ssl"
    assert "unable to get local issuer certificate" in body["detail"]["reason"]
    assert counts == {"n": 1, "aia": 1}


def test_http_404_is_not_retried(public_dns, monkeypatch: pytest.MonkeyPatch):
    counts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        counts["n"] += 1
        return httpx.Response(
            404,
            content=SAMPLE_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/missing"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "fetch_failed"
    assert counts["n"] == 1


def test_unauthorized_is_not_retried(public_dns, monkeypatch: pytest.MonkeyPatch):
    counts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        counts["n"] += 1
        return httpx.Response(
            403,
            content=SAMPLE_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "unauthorized_upstream"
    assert counts["n"] == 1


def test_challenge_200_html_is_403(public_dns, monkeypatch: pytest.MonkeyPatch):
    counts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        counts["n"] += 1
        return httpx.Response(
            200,
            content=CHALLENGE_CF_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "challenge_detected"
    assert response.json()["error"]["detail"]["status_code"] == 200
    assert counts["n"] == 1


def test_challenge_403_is_challenge_detected_not_unauthorized(public_dns, monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            content=CHALLENGE_ATTENTION_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "challenge_detected"
    assert response.json()["error"]["detail"]["status_code"] == 403


def _datadome_handler(status: int):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status,
            content=CHALLENGE_DATADOME_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    return handler


def test_datadome_401_is_challenge_detected(public_dns, monkeypatch: pytest.MonkeyPatch):
    with _client_with_handler(monkeypatch, _datadome_handler(401)) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 403
    body = response.json()["error"]
    assert body["code"] == "challenge_detected"
    assert body["detail"] == {"status_code": 401}


def test_datadome_403_is_challenge_detected(public_dns, monkeypatch: pytest.MonkeyPatch):
    with _client_with_handler(monkeypatch, _datadome_handler(403)) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 403
    body = response.json()["error"]
    assert body["code"] == "challenge_detected"
    assert body["detail"] == {"status_code": 403}


def test_401_without_challenge_stays_unauthorized(public_dns, monkeypatch: pytest.MonkeyPatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            content=SAMPLE_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post("/extract", json={"url": "https://example.com/"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "unauthorized_upstream"


def test_rotate_sends_pool_ua(public_dns, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.antibot.UA_POOL", ("RotateAgent/1.0",))
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["user-agent"] = request.headers.get("user-agent")
        return httpx.Response(
            200,
            content=SAMPLE_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post(
            "/extract",
            json={"url": "https://example.com/", "ua_strategy": "rotate"},
        )
    assert response.status_code == 200
    assert captured["user-agent"] == "RotateAgent/1.0"
    assert captured["user-agent"] in UA_POOL or captured["user-agent"] == "RotateAgent/1.0"


def test_caller_ua_wins_over_rotate_on_post(public_dns, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("app.antibot.UA_POOL", ("RotateAgent/1.0",))
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["user-agent"] = request.headers.get("user-agent")
        return httpx.Response(
            200,
            content=SAMPLE_HTML.encode("utf-8"),
            headers={"content-type": "text/html"},
            request=request,
        )

    with _client_with_handler(monkeypatch, handler) as client:
        set_high_qps(client)
        response = client.post(
            "/extract",
            json={
                "url": "https://example.com/",
                "ua_strategy": "rotate",
                "headers": {"User-Agent": "CallerAgent/9"},
            },
        )
    assert response.status_code == 200
    assert captured["user-agent"] == "CallerAgent/9"


def test_invalid_ua_strategy_is_bad_url(api_client: TestClient):
    response = api_client.post(
        "/extract",
        json={"url": "https://example.com/", "ua_strategy": "stealth"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_url"


@pytest.mark.asyncio
async def test_raise_if_challenge_skips_non_html_2xx():
    from app.antibot import raise_if_challenge

    page = FetchedPage(
        requested_url="https://example.com/a.png",
        final_url="https://example.com/a.png",
        status_code=200,
        content_type="image/png",
        body="just a moment cf-challenge",
    )
    raise_if_challenge(page)
