"""Arachne: URL → structured JSON extract. Auto-render and auto sessions stay server-side."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

import httpx
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import config
from app.auth import assert_auth_configured, enforce_auth
from app.cache import ResultCache
from app.db import create_db_engine, init_db, session_factory
from app.errors import ArachneError, http_status_for, not_ready
from app.fetch import create_http_client
from app.jobs.router import router as jobs_router
from app.jobs.store import JobStore
from app.jobs.worker import JobWorker
from app.limits import FixedWindowRateLimiter, Stats, extract_semaphore
from app.threads import shutdown_cpu_pool, start_cpu_pool
from app.logging_setup import REQUEST_ID_HEADER, request_id_var, resolve_request_id, setup_logging
from app.metrics import METRICS_CONTENT_TYPE, render_metrics
from app.models import ErrorResponse, ExtractRequest, ExtractResponse, StatsResponse
from app.profiles.loader import ProfileRegistry
from app.profiles.router import router as profiles_router
from app.render import shutdown_browser
from app.service import ExtractResult, run_extract

setup_logging()
logger = logging.getLogger("arachne")

ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    400: {"model": ErrorResponse, "description": "bad_url | session_invalid | profile_invalid"},
    401: {"model": ErrorResponse, "description": "unauthorized"},
    403: {"model": ErrorResponse, "description": "challenge_detected | forbidden | egress_blocked"},
    409: {"model": ErrorResponse, "description": "profile_exists"},
    422: {"model": ErrorResponse, "description": "unsupported_content | extract_empty | too_large"},
    429: {"model": ErrorResponse, "description": "rate_limited"},
    404: {"model": ErrorResponse, "description": "job_not_found"},
    500: {"model": ErrorResponse, "description": "internal"},
    501: {"model": ErrorResponse, "description": "render_unavailable | llm_unavailable"},
    502: {"model": ErrorResponse, "description": "fetch_failed | unauthorized_upstream | render_failed | llm_failed"},
    503: {"model": ErrorResponse, "description": "not_ready"},
    504: {"model": ErrorResponse, "description": "timeout"},
}

RENDER_HEADER = "X-Arachne-Render"
EXTRACT_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        "model": ExtractResponse,
        "headers": {
            RENDER_HEADER: {
                "description": (
                    "Set to 1 when the body came from Playwright, including a cache "
                    "hit of a rendered page. Omitted for httpx successes and for errors."
                ),
                "schema": {"type": "string", "enum": ["1"]},
            }
        },
    },
    **ERROR_RESPONSES,
}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    assert_auth_configured()
    engine = create_db_engine()
    await init_db(engine)
    app.state.db_engine = engine
    async with create_http_client() as client:
        app.state.http_client = client
        app.state.extract_cache = ResultCache(maxsize=config.CACHE_MAXSIZE, ttl=config.CACHE_TTL_SECONDS)
        app.state.rate_limiter = FixedWindowRateLimiter(
            qps=config.QPS,
            mode=config.QPS_MODE,
            wait_seconds=config.QPS_WAIT_SECONDS,
        )
        app.state.extract_semaphore = extract_semaphore(config.MAX_CONCURRENCY)
        app.state.stats = Stats()
        app.state.cpu_pool = start_cpu_pool()
        app.state.profile_registry = ProfileRegistry.from_config()
        store = JobStore(session_factory(engine))
        app.state.job_store = store
        worker = JobWorker(app, store)
        app.state.job_worker = worker
        await worker.start()
        for job_id in await store.recover_incomplete():
            await worker.enqueue(job_id)
        cleanup_task: asyncio.Task[None] | None = None
        if config.JOB_DB_TTL_SECONDS > 0:
            interval = float(min(60, max(1, config.JOB_DB_TTL_SECONDS)))
            cleanup_task = asyncio.create_task(store.run_cleanup_loop(interval), name="arachne-job-ttl")
        try:
            yield
        finally:
            if cleanup_task is not None:
                cleanup_task.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup_task
            await worker.stop()
            await shutdown_browser()
            await shutdown_cpu_pool()
            await engine.dispose()


app = FastAPI(
    title="arachne",
    version="0.13.2",
    description=(
        "AI-agent service: URL → structured page JSON. Primary API is POST /extract; "
        "jobs reuse the same fetch. There is no /browse endpoint. "
        "Access: httpx first; on a soft-wall code in ARACHNE_AUTO_RENDER_ON "
        "(default challenge, unauthorized, and empty), at most one Playwright retry when "
        "ARACHNE_AUTO_RENDER is on and Playwright is installed. render:true skips httpx. "
        "Incomplete TLS chains on the httpx path are recovered once from AIA; "
        "optional ./data/ca-bundle.pem adds trust anchors and verification stays on. "
        "CAPTCHA and login walls need a human; no bypass tooling. "
        "Single-instance intranet sidecar with optional API-key auth, SQLite jobs, "
        "profile suggest, queued QPS (ARACHNE_QPS / ARACHNE_QPS_MODE), "
        "optional ARACHNE_HTTP_PROXY, and Fernet auto-<host> sessions "
        "(ARACHNE_SESSION_PERSIST, ARACHNE_SESSION_KEY)."
    ),
    lifespan=lifespan,
    dependencies=[Depends(enforce_auth)],
)


@app.middleware("http")
async def request_id_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
    token = request_id_var.set(request_id)
    try:
        response = await call_next(request)
    finally:
        request_id_var.reset(token)
    response.headers[REQUEST_ID_HEADER] = request_id
    return response


def get_http_client(request: Request) -> httpx.AsyncClient:
    return request.app.state.http_client


@app.exception_handler(ArachneError)
async def arachne_error_handler(_request: Request, exc: ArachneError) -> JSONResponse:
    return JSONResponse(
        status_code=http_status_for(exc.code),
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "detail": exc.detail,
            }
        },
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={
            "error": {
                "code": "bad_url",
                "message": "Invalid request",
                "detail": {"errors": jsonable_encoder(exc.errors())},
            }
        },
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


async def _assert_ready(request: Request) -> None:
    worker = getattr(request.app.state, "job_worker", None)
    if worker is None or not worker.is_alive():
        raise not_ready("Job worker is not running")
    engine = getattr(request.app.state, "db_engine", None)
    if engine is None:
        raise not_ready("Database is not ready")
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        raise not_ready("Database is not ready") from exc


@app.get(
    "/ready",
    responses={503: {"model": ErrorResponse, "description": "not_ready"}},
)
async def ready(request: Request) -> dict[str, str]:
    await _assert_ready(request)
    return {"status": "ok"}


@app.get("/stats", response_model=StatsResponse)
async def stats(request: Request) -> StatsResponse:
    return StatsResponse.model_validate(request.app.state.stats.snapshot())


@app.get("/metrics")
async def metrics() -> Response:
    return Response(content=render_metrics(), media_type=METRICS_CONTENT_TYPE)


def _apply_render_header(response: Response, render_used: bool) -> None:
    if render_used:
        response.headers[RENDER_HEADER] = "1"


async def _run_extract(
    request: Request,
    url: str,
    client: httpx.AsyncClient,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    max_chars: int | None = None,
    session_id: str | None = None,
    ua_strategy: str = "default",
    render: bool = False,
    site_profile: str | None = None,
) -> ExtractResult:
    state = request.app.state
    return await run_extract(
        url=url,
        client=client,
        headers=headers,
        cookies=cookies,
        max_chars=max_chars,
        session_id=session_id,
        ua_strategy=ua_strategy,
        render=render,
        site_profile=site_profile,
        profiles=state.profile_registry,
        cache=state.extract_cache,
        limiter=state.rate_limiter,
        semaphore=state.extract_semaphore,
        stats=state.stats,
    )


@app.get("/extract", response_model=ExtractResponse, responses=EXTRACT_RESPONSES)
async def extract_get(
    request: Request,
    response: Response,
    url: str = Query(..., description="http(s) page URL to fetch and extract"),
    max_chars: int | None = Query(
        default=None,
        description="Optional main_text cap; clamped to [1, MAIN_TEXT_MAX_CHARS]",
    ),
    client: httpx.AsyncClient = Depends(get_http_client),
) -> ExtractResponse:
    result = await _run_extract(request, url, client, max_chars=max_chars)
    _apply_render_header(response, result.render_used)
    return result.response


@app.post(
    "/extract",
    response_model=ExtractResponse,
    responses=EXTRACT_RESPONSES,
    summary="Extract one URL into a structured page",
    description=(
        "Primary caller API. render omitted or false: httpx, then at most one "
        "Playwright retry when the error is in ARACHNE_AUTO_RENDER_ON. "
        "render true: Playwright only (skips httpx)."
    ),
)
async def extract_post(
    request: Request,
    body: ExtractRequest,
    response: Response,
    client: httpx.AsyncClient = Depends(get_http_client),
) -> ExtractResponse:
    result = await _run_extract(
        request,
        body.url,
        client,
        headers=body.headers,
        cookies=body.cookies,
        max_chars=body.max_chars,
        session_id=body.session_id,
        ua_strategy=body.ua_strategy,
        render=body.render,
        site_profile=body.site_profile,
    )
    _apply_render_header(response, result.render_used)
    return result.response


app.include_router(jobs_router)
app.include_router(profiles_router)
