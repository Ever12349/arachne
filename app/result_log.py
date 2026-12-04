"""One JSON file per extract that actually ran. Stderr stays a one-line summary.

Files live under `ARACHNE_RESULT_LOG_DIR` (default `./data/logs`). An explicit
empty value disables them. Nothing here deletes old files.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import secrets
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app import config
from app.logging_setup import job_id_var, job_index_var, request_id_var
from app.proxy_util import redact_url_userinfo
from app.threads import run_in_cpu_pool

logger = logging.getLogger("arachne")

_TITLE_LOG_LIMIT = 120
_DETAIL_LOG_LIMIT = 500
_HOST_LIMIT = 64
_CUT_MARK = "…"
_UNSAFE_HOST = re.compile(r"[^A-Za-z0-9._-]")
_TASK_NAME = "arachne-result-log"


@dataclass(frozen=True)
class PendingResultLog:
    """Filename plus a snapshot of the envelope, ready to write after the stderr line."""

    path: Path
    token: str
    record: dict[str, Any]


def cut_log_text(text: str, limit: int) -> str:
    """Keep `text` within `limit` characters, ending with a visible cut marker."""
    if len(text) <= limit:
        return text
    if limit <= len(_CUT_MARK):
        return _CUT_MARK[:limit]
    return text[: limit - len(_CUT_MARK)] + _CUT_MARK


def title_for_log(title: str) -> str:
    """JSON string for stderr, cut at 120 characters."""
    return cut_log_text(json.dumps(title, ensure_ascii=False), _TITLE_LOG_LIMIT)


def message_for_log(message: str) -> str:
    """JSON string for an error message. Not truncated."""
    return json.dumps(message, ensure_ascii=False)


def detail_for_log(detail: dict[str, Any]) -> str:
    """Compact JSON for stderr, cut at 500 characters."""
    encoded = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
    return cut_log_text(encoded, _DETAIL_LOG_LIMIT)


def safe_log_host(url: str) -> str:
    """Filename host from the requested URL. Userinfo never appears in the result.

    Redact first, then take `urlsplit` hostname (so a bad port cannot fall back
    to the raw authority). IDNA, then IPv6 colons become dashes. Characters
    outside `[A-Za-z0-9._-]` are dropped. Empty or invalid becomes `unknown`.
    """
    redacted = redact_url_userinfo(url or "")
    host = ""
    try:
        host = urlsplit(redacted).hostname or ""
    except ValueError:
        host = ""
    if host:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            host = ""
    host = _UNSAFE_HOST.sub("", host.replace(":", "-"))
    host = host[:_HOST_LIMIT]
    return host or "unknown"


def result_log_path(directory: str | Path, url: str, *, now: datetime) -> Path:
    """`{dir}/YYYY-MM-DD/{HHMMSS}-{host}-{8hex}.json` for this local datetime."""
    day = now.strftime("%Y-%m-%d")
    name = f"{now.strftime('%H%M%S')}-{safe_log_host(url)}-{secrets.token_hex(4)}.json"
    return Path(directory).expanduser() / day / name


def path_for_log(path: Path) -> str:
    """cwd-relative path when the file is under cwd, with a leading `./` dropped.

    Otherwise the absolute path.
    """
    try:
        resolved = path.resolve()
        relative = resolved.relative_to(Path.cwd().resolve())
    except (OSError, ValueError):
        try:
            return str(path.resolve())
        except OSError:
            return str(path)
    text = relative.as_posix()
    if text.startswith("./"):
        text = text[2:]
    return text


def _log_dir() -> str | None:
    raw = config.RESULT_LOG_DIR
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    return text


def _envelope_ms(value: float | None) -> float | None:
    """JSON number for a stage that ran, or null when it did not. Floats, not ints."""
    if value is None:
        return None
    return float(value)


def prepare_result_log(
    *,
    requested_url: str,
    final_url: str | None,
    http_status: int,
    upstream_status: int | None,
    cache: str | None,
    latency_ms: float,
    error_code: str | None,
    session: str,
    profile: str,
    auto_render: int,
    session_persist: str,
    render_used: bool,
    render_attempted: int,
    first_error: str | None,
    render_error: str | None,
    response_body: dict[str, Any],
    now: datetime | None = None,
    fetch_ms: float | None = None,
    extract_ms: float | None = None,
    render_launch_ms: float | None = None,
    render_goto_ms: float | None = None,
    render_wait_ms: float | None = None,
) -> PendingResultLog | None:
    """Snapshot the envelope. None when the file store is disabled."""
    directory = _log_dir()
    if directory is None:
        return None
    moment = now if now is not None else datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.astimezone()
    final = (final_url or "").strip()
    path = result_log_path(directory, requested_url, now=moment)
    record: dict[str, Any] = {
        "ts": moment.isoformat(),
        "request_id": request_id_var.get(),
        "job_id": job_id_var.get(),
        "index": job_index_var.get(),
        "requested_url": redact_url_userinfo(requested_url or ""),
        "final_url": redact_url_userinfo(final) if final else None,
        "http_status": http_status,
        "upstream_status": upstream_status,
        "cache": cache or "-",
        "latency_ms": latency_ms,
        "fetch_ms": _envelope_ms(fetch_ms),
        "extract_ms": _envelope_ms(extract_ms),
        "render_launch_ms": _envelope_ms(render_launch_ms),
        "render_goto_ms": _envelope_ms(render_goto_ms),
        "render_wait_ms": _envelope_ms(render_wait_ms),
        "error_code": error_code,
        "session": session or "-",
        "profile": profile or "-",
        "auto_render": 1 if auto_render else 0,
        "session_persist": session_persist,
        "render_used": 1 if render_used else 0,
        "render_attempted": 1 if render_attempted else 0,
        "first_error": first_error or None,
        "render_error": render_error or None,
        "response": copy.deepcopy(response_body),
    }
    return PendingResultLog(path=path, token=path_for_log(path), record=record)


def write_result_file(path: Path, record: dict[str, Any]) -> None:
    """mkdir, same-directory mkstemp, replace. No fsync. Mode 0o600 from mkstemp."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".result.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


async def _write_result_file(path: Path, record: dict[str, Any]) -> None:
    try:
        await run_in_cpu_pool(write_result_file, path, record)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "result log write failed path=%s error=%s",
            path_for_log(path),
            type(exc).__name__,
        )


def start_result_log_write(pending: PendingResultLog) -> None:
    """Schedule the disk write. Caller must not await it."""
    task = asyncio.get_running_loop().create_task(
        _write_result_file(pending.path, pending.record),
        name=_TASK_NAME,
    )
    # Retrieve a leftover failure so shutdown does not report an unhandled task.
    task.add_done_callback(_retrieve_task_error)


def _retrieve_task_error(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    with suppress(Exception):
        task.exception()
