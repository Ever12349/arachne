"""Result files under ARACHNE_RESULT_LOG_DIR. No live network."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import config
from app.cache import ResultCache
from app.errors import ArachneError, timeout_error
from app.fetch import FetchedPage
from app.limits import FixedWindowRateLimiter, Stats
from app.logging_setup import request_id_var
from app.profiles.models import SuggestEvidence, SuggestResponse
from app.profiles.schema import SiteProfile
from app.result_log import (
    detail_for_log,
    prepare_result_log,
    safe_log_host,
    title_for_log,
    write_result_file,
)
from app.service import run_extract, run_suggest
from tests.conftest import EMPTY_HTML, SAMPLE_HTML

REPO = Path(__file__).resolve().parents[1]
URL = "https://www.example.com/article"
_MAIN_SENTENCE = "unique enough for trafilatura"


def _page(url: str, body: str, *, final_url: str | None = None, status_code: int = 200) -> FetchedPage:
    return FetchedPage(
        requested_url=url,
        final_url=final_url or url,
        status_code=status_code,
        content_type="text/html; charset=utf-8",
        body=body,
    )


def _patch_fetch(monkeypatch: pytest.MonkeyPatch, page: FetchedPage) -> dict[str, int]:
    calls = {"n": 0}

    async def fake_fetch(*_args, **_kwargs):
        calls["n"] += 1
        return page

    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    return calls


async def _run(url: str = URL, *, cache: ResultCache | None = None, **kwargs):
    if cache is None:
        cache = ResultCache()
    return await run_extract(
        url=url,
        client=None,  # type: ignore[arg-type]
        cache=cache,
        limiter=FixedWindowRateLimiter(qps=10_000),
        semaphore=asyncio.Semaphore(2),
        stats=Stats(),
        **kwargs,
    )


async def _drain() -> None:
    await asyncio.sleep(0)
    pending = [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "arachne-result-log" and not task.done()
    ]
    if pending:
        await asyncio.gather(*pending)


def _json_files() -> list[Path]:
    raw = config.RESULT_LOG_DIR
    if raw is None or not str(raw).strip():
        return []
    root = Path(str(raw).strip())
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*.json") if path.is_file())


def _wait_json(count: int, timeout: float = 3.0) -> list[Path]:
    deadline = time.monotonic() + timeout
    found: list[Path] = []
    while time.monotonic() < deadline:
        found = _json_files()
        if len(found) >= count:
            return found
        time.sleep(0.02)
    return found


def _load(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    assert "\n" not in raw[:-1]
    assert raw[:-1] == json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"))
    return json.loads(raw)


def _blank_record(**overrides):
    payload = dict(
        requested_url=URL,
        final_url=URL,
        http_status=200,
        upstream_status=200,
        cache="miss",
        latency_ms=1.25,
        error_code=None,
        session="abc",
        profile="-",
        auto_render=0,
        session_persist="0",
        render_used=False,
        render_attempted=0,
        first_error=None,
        render_error=None,
        response_body={"title": "T"},
    )
    payload.update(overrides)
    return prepare_result_log(**payload)


def test_result_log_dir_default_and_empty_env():
    script = "from app.config import RESULT_LOG_DIR; print(repr(RESULT_LOG_DIR))"
    env = os.environ.copy()
    env.pop("ARACHNE_RESULT_LOG_DIR", None)
    out = subprocess.check_output(
        [sys.executable, "-c", script],
        env=env,
        text=True,
        cwd=REPO,
    )
    assert out.strip() == "'./data/logs'"
    for blank in ("", "   ", "\t"):
        env["ARACHNE_RESULT_LOG_DIR"] = blank
        out = subprocess.check_output(
            [sys.executable, "-c", script],
            env=env,
            text=True,
            cwd=REPO,
        )
        assert out.strip() == "None"
    env["ARACHNE_RESULT_LOG_DIR"] = "/tmp/arachne-result-logs"
    out = subprocess.check_output(
        [sys.executable, "-c", script],
        env=env,
        text=True,
        cwd=REPO,
    )
    assert out.strip() == "'/tmp/arachne-result-logs'"


def test_safe_log_host_idna_ipv6_and_length():
    assert safe_log_host("https://例子.测试/a") == "例子.测试".encode("idna").decode("ascii")
    assert safe_log_host("http://[2001:db8::1]/a") == "2001-db8--1"
    long_host = ".".join(["a" * 20] * 4)
    assert len(long_host) > 64
    assert safe_log_host(f"https://{long_host}/") == long_host[:64]
    assert safe_log_host("not a url") == "unknown"
    assert safe_log_host("") == "unknown"
    encoded = title_for_log("a" * 200)
    assert len(encoded) == 120
    assert encoded.endswith("…")
    detail = detail_for_log({"x": "y" * 600})
    assert len(detail) == 500
    assert detail.endswith("…")


def test_userinfo_redacted_in_envelope_and_absent_from_filename():
    url = "https://alice:s3cret@example.com/private?x=1#f"
    pending = _blank_record(
        requested_url=url,
        final_url="https://alice:s3cret@cdn.example.com/landed",
    )
    assert pending is not None
    assert pending.record["requested_url"] == "https://***:***@example.com/private?x=1#f"
    assert pending.record["final_url"] == "https://***:***@cdn.example.com/landed"
    blob = json.dumps(pending.record)
    assert "s3cret" not in blob
    assert "alice" not in blob
    assert "s3cret" not in pending.path.name
    assert "alice" not in str(pending.path)
    assert re.fullmatch(r"\d{6}-example\.com-[0-9a-f]{8}\.json", pending.path.name)

    bad = "https://alice:s3cret@[:::1]/secret"
    assert safe_log_host(bad) == "unknown"
    assert "s3cret" not in safe_log_host(bad)
    pending_bad = _blank_record(requested_url=bad, final_url=bad)
    assert pending_bad is not None
    assert pending_bad.path.name.split("-", 1)[1].startswith("unknown-")
    assert "s3cret" not in pending_bad.path.name
    assert "s3cret" not in json.dumps(pending_bad.record)
    assert pending_bad.record["requested_url"].startswith("https://***:***@")


def test_writer_is_compact_utf8_mode_600(tmp_path: Path):
    path = tmp_path / "2026-01-02" / "f.json"
    record = {"title": "中文 title", "n": 1}
    write_result_file(path, record)
    raw = path.read_bytes()
    assert raw.endswith(b"\n")
    assert "中文 title".encode() in raw
    assert b"\\u" not in raw
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_success_stderr_has_log_json_title_and_no_main_text(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("app.config.RESULT_LOG_DIR", "./data/logs")
    _patch_fetch(monkeypatch, _page(URL, SAMPLE_HTML))
    caplog.set_level(logging.INFO, logger="arachne")
    token = request_id_var.set("req-log-1")
    try:
        result = await _run()
    finally:
        request_id_var.reset(token)
    await _drain()

    files = _json_files()
    assert len(files) == 1
    data = _load(files[0])
    assert data["response"] == result.response.model_dump(mode="json")
    assert data["request_id"] == "req-log-1"
    assert data["job_id"] is None
    assert data["index"] is None
    assert data["cache"] == "miss"
    assert data["http_status"] == 200
    assert data["upstream_status"] == 200
    assert data["error_code"] is None
    assert data["final_url"] == result.response.url
    assert data["profile"] == "-"
    assert data["auto_render"] == 0
    assert data["render_used"] == 0
    assert data["render_attempted"] == 0
    assert data["first_error"] is None
    assert data["render_error"] is None
    assert data["session_persist"] == "0"
    assert isinstance(data["ts"], str)
    assert re.search(r"[+-]\d{2}:\d{2}$", data["ts"])
    assert _MAIN_SENTENCE in data["response"]["main_text"]
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", files[0].parent.name)
    assert re.fullmatch(r"\d{6}-www\.example\.com-[0-9a-f]{8}\.json", files[0].name)

    text = caplog.text
    assert 'title="OG Title"' in text
    assert "log=data/logs/" in text
    assert "log=/" not in text
    assert _MAIN_SENTENCE not in text
    assert "main_text_chars=" in text
    assert "main_text=" not in text.replace("main_text_chars=", "")
    assert "other.test" not in text
    assert f"links={len(result.response.links)}" in text
    assert "images=0" in text
    assert "truncated=0" in text
    assert "http_status=200" in text
    assert isinstance(data["fetch_ms"], float)
    assert isinstance(data["extract_ms"], float)
    assert data["render_launch_ms"] is None
    assert data["render_goto_ms"] is None
    assert data["render_wait_ms"] is None
    names = list(data)
    stage_at = names.index("latency_ms")
    assert names[stage_at + 1 : stage_at + 6] == [
        "fetch_ms",
        "extract_ms",
        "render_launch_ms",
        "render_goto_ms",
        "render_wait_ms",
    ]
    assert names[stage_at + 6] == "error_code"
    assert re.search(
        r"qps_wait_ms=\d+\.\d{2} fetch_ms=\d+\.\d{2} extract_ms=\d+\.\d{2} "
        r"render_launch_ms=- render_goto_ms=- render_wait_ms=- auto_render=0",
        text,
    )
    from app.logging_setup import JsonFormatter

    payload = json.loads(JsonFormatter().format(next(record for record in caplog.records if "fetch_ms=" in record.getMessage())))
    assert "fetch_ms=" in payload["message"]
    assert "fetch_ms" not in payload
    assert set(payload) <= {"ts", "level", "logger", "message", "request_id", "exc_info"}


@pytest.mark.asyncio
async def test_empty_env_disables_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    monkeypatch.setattr("app.config.RESULT_LOG_DIR", None)
    _patch_fetch(monkeypatch, _page(URL, SAMPLE_HTML))
    caplog.set_level(logging.INFO, logger="arachne")
    result = await _run()
    await _drain()
    assert result.response.title
    assert _json_files() == []
    assert "log=" not in caplog.text

    monkeypatch.setattr("app.config.RESULT_LOG_DIR", "   ")
    await _run()
    await _drain()
    assert _json_files() == []
    assert "log=" not in caplog.text


@pytest.mark.asyncio
async def test_cache_hit_writes_file_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    calls = _patch_fetch(monkeypatch, _page(URL, SAMPLE_HTML))
    cache = ResultCache()
    caplog.set_level(logging.INFO, logger="arachne")
    first = await _run(cache=cache)
    await _drain()
    second = await _run(cache=cache, max_chars=12)
    await _drain()

    assert calls["n"] == 1
    assert second.response.truncated is True
    assert len(second.response.main_text) == 12
    assert len(first.response.main_text) > 12
    bodies = [_load(path) for path in _json_files()]
    assert len(bodies) == 2
    hit = next(body for body in bodies if body["cache"] == "hit")
    miss = next(body for body in bodies if body["cache"] == "miss")
    assert hit["response"] == second.response.model_dump(mode="json")
    assert miss["response"]["truncated"] is False
    assert len(miss["response"]["main_text"]) > 12
    assert "cache=hit" in caplog.text
    for name in ("fetch_ms", "extract_ms", "render_launch_ms", "render_goto_ms", "render_wait_ms"):
        assert hit[name] is None
    assert isinstance(miss["fetch_ms"], float)
    assert isinstance(miss["extract_ms"], float)
    assert miss["render_launch_ms"] is None
    assert isinstance(hit["latency_ms"], float)
    hit_line = next(line for line in caplog.text.splitlines() if "cache=hit" in line)
    assert "fetch_ms=-" in hit_line
    assert "extract_ms=-" in hit_line
    assert "render_launch_ms=-" in hit_line
    assert "render_goto_ms=-" in hit_line
    assert "render_wait_ms=-" in hit_line
    assert re.search(r"latency_ms=\d+\.\d{2}", hit_line)


@pytest.mark.asyncio
async def test_error_file_response_is_exact_error_object(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    landed = "https://example.com/landed"
    _patch_fetch(monkeypatch, _page(URL, EMPTY_HTML, final_url=landed))
    caplog.set_level(logging.INFO, logger="arachne")
    with pytest.raises(ArachneError) as exc:
        await _run()
    await _drain()

    assert exc.value.code == "extract_empty"
    data = _load(_json_files()[0])
    assert data["response"] == {
        "error": {
            "code": exc.value.code,
            "message": exc.value.message,
            "detail": exc.value.detail,
        }
    }
    assert data["http_status"] == 422
    assert data["error_code"] == "extract_empty"
    assert data["final_url"] == landed
    assert data["upstream_status"] == 200
    assert data["cache"] == "miss"
    text = caplog.text
    assert "status_code=200" in text
    assert "http_status=422" in text
    assert 'message="Could not extract title or main text"' in text
    assert "detail={}" in text
    assert f"final_url={landed}" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "content_type", "body", "code"),
    [
        (403, "text/html; charset=utf-8", "<html>denied</html>", "unauthorized_upstream"),
        (500, "text/html; charset=utf-8", "<html>broken</html>", "fetch_failed"),
        (200, "text/html; charset=utf-8", "<html>Just a moment</html>", "challenge_detected"),
        (200, "application/pdf", "%PDF-1.4", "unsupported_content"),
    ],
)
async def test_rejected_page_keeps_final_url_and_status(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    content_type: str,
    body: str,
    code: str,
):
    landed = "https://example.com/landed"
    monkeypatch.setattr("app.render.playwright_available", lambda: False)
    _patch_fetch(
        monkeypatch,
        FetchedPage(
            requested_url=URL,
            final_url=landed,
            status_code=status,
            content_type=content_type,
            body=body,
        ),
    )
    caplog.set_level(logging.INFO, logger="arachne")
    with pytest.raises(ArachneError) as exc:
        await _run()
    await _drain()

    assert exc.value.code == code
    files = _json_files()
    assert len(files) == 1
    data = _load(files[0])
    assert data["final_url"] == landed
    assert data["upstream_status"] == status
    assert data["response"] == {
        "error": {
            "code": exc.value.code,
            "message": exc.value.message,
            "detail": exc.value.detail,
        }
    }
    text = caplog.text
    assert f"final_url={landed}" in text
    assert f"status_code={status}" in text
    assert "final_url=-" not in text
    assert "status_code=-" not in text


@pytest.mark.asyncio
async def test_timeout_without_page_leaves_final_url_null(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    async def fake_fetch(*_args, **_kwargs):
        raise timeout_error()

    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    caplog.set_level(logging.INFO, logger="arachne")
    with pytest.raises(ArachneError) as exc:
        await _run()
    await _drain()

    assert exc.value.code == "timeout"
    data = _load(_json_files()[0])
    assert data["final_url"] is None
    assert data["upstream_status"] is None
    assert data["response"] == {
        "error": {
            "code": exc.value.code,
            "message": exc.value.message,
            "detail": exc.value.detail,
        }
    }
    assert "final_url=-" in caplog.text
    assert "status_code=-" in caplog.text


@pytest.mark.asyncio
async def test_bad_url_writes_no_file(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.INFO, logger="arachne")
    with pytest.raises(ArachneError) as exc:
        await _run("https://alice:s3cret@example.com/private?x=1")
    await _drain()
    assert exc.value.code == "bad_url"
    assert _json_files() == []
    assert "s3cret" not in caplog.text
    assert "log=" not in caplog.text
    assert "http_status=400" in caplog.text


def test_validation_400_writes_no_file(api_client: TestClient):
    response = api_client.post("/extract", json={})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_url"
    assert _json_files() == []


def test_job_item_file_has_job_id_index_and_dash_request_id(api_client: TestClient):
    created = api_client.post(
        "/jobs",
        json={"items": [{"url": "https://example.com/job-item"}]},
        headers={"X-Request-Id": "from-the-http-request"},
    )
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    deadline = time.monotonic() + 5.0
    job = None
    while time.monotonic() < deadline:
        response = api_client.get(f"/jobs/{job_id}")
        assert response.status_code == 200
        job = response.json()
        if job["status"] in {"completed", "cancelled"}:
            break
        time.sleep(0.02)
    assert job is not None and job["status"] == "completed"
    files = _wait_json(1)
    assert len(files) == 1
    data = _load(files[0])
    assert data["job_id"] == job_id
    assert data["index"] == 0
    assert data["request_id"] == "-"
    assert data["response"] == job["items"][0]["result"]
    assert "succeeded_count" not in data["response"]
    assert "from-the-http-request" not in json.dumps(data)


@pytest.mark.asyncio
async def test_write_failure_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    def boom(_path, _record):
        raise OSError("disk full")

    monkeypatch.setattr("app.result_log.write_result_file", boom)
    _patch_fetch(monkeypatch, _page(URL, SAMPLE_HTML))
    caplog.set_level(logging.INFO, logger="arachne")
    result = await _run()
    await _drain()
    assert result.response.title == "OG Title"
    assert "result log write failed" in caplog.text
    assert _json_files() == []


@pytest.mark.asyncio
async def test_suggest_writes_no_file(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    async def fake_fetch(*_args, **_kwargs):
        return _page(URL, SAMPLE_HTML)

    async def fake_suggest(_html, *, url, strategy="heuristic"):
        return SuggestResponse(
            profile=SiteProfile(id="example-com", version="1", hosts=["example.com"]),
            evidence=SuggestEvidence(
                strategy_used="heuristic",
                title_preview="Sample",
                main_preview="text",
            ),
        )

    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    monkeypatch.setattr("app.service.suggest_from_html", fake_suggest)
    caplog.set_level(logging.INFO, logger="arachne")
    await run_suggest(
        url=URL,
        client=None,  # type: ignore[arg-type]
        limiter=FixedWindowRateLimiter(qps=10_000),
        semaphore=asyncio.Semaphore(1),
        stats=Stats(),
    )
    await _drain()
    assert _json_files() == []
    assert "suggest " in caplog.text
    assert "log=" not in caplog.text
    assert "fetch_ms=" not in caplog.text
    assert "extract_ms=" not in caplog.text
    assert "render_launch_ms=" not in caplog.text
    assert "render_goto_ms=" not in caplog.text
    assert "render_wait_ms=" not in caplog.text


@pytest.mark.asyncio
async def test_cancel_writes_nothing_and_keeps_stderr_line(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    async def fake_fetch(*_args, **_kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr("app.service.fetch_with_retries", fake_fetch)
    caplog.set_level(logging.INFO, logger="arachne")
    with pytest.raises(asyncio.CancelledError):
        await _run()
    await _drain()
    text = caplog.text
    assert "extract url=" in text
    assert "cache=-" in text or "cache=miss" in text
    assert "log=" not in text
    assert "final_url=" not in text
    assert "http_status=" not in text
    assert "title=" not in text
    assert _json_files() == []
