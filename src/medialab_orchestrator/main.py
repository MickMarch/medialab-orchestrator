"""Application entry point: FastAPI app, lifespan context, uvicorn launch helpers."""

import asyncio
import contextlib
import importlib.metadata
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from medialab_contracts import API_PREFIX, HEALTH_PATH
from slowapi.errors import RateLimitExceeded

from medialab_orchestrator.core.access import get_asker
from medialab_orchestrator.core.auth import verify_api_key
from medialab_orchestrator.core.config import config
from medialab_orchestrator.core.deps import build_context
from medialab_orchestrator.core.errors import AppException, ErrorCode
from medialab_orchestrator.core.limiter import limiter
from medialab_orchestrator.core.logger import app_logger
from medialab_orchestrator.core.middleware import FreshPageMiddleware, RequestLoggingMiddleware
from medialab_orchestrator.routers import (
    attention,
    bot_people,
    coming_up,
    credentials,
    discover,
    gateway,
    household,
    leftovers,
    library,
    notices,
    notifications,
    people,
    search,
    settings,
    shows,
    system,
    tidy,
    watchlist,
    webhooks,
)
from medialab_orchestrator.services import attention_desk
from medialab_orchestrator.services.dead_copies import DeadCopies


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Build the long-lived AppContext (store, clients, worker) at startup."""
    context = build_context()
    app.state.context = context
    app_logger.info("medialab-orchestrator context ready.")
    tasks: list[asyncio.Task[None]] = []
    if context.poller is not None:
        tasks.append(asyncio.create_task(context.poller.run()))
        app_logger.info("Health poll every %.0fs (0 pauses).", config.health_poll_interval_seconds)
    tasks.append(asyncio.create_task(context.follow_poller.run()))
    tasks.append(asyncio.create_task(context.follow_poller.run_added()))
    tasks.append(asyncio.create_task(context.follow_poller.run_spots()))
    tasks.append(asyncio.create_task(context.follow_poller.movies.run()))
    tasks.append(asyncio.create_task(context.releases.run()))
    tasks.append(asyncio.create_task(context.household.run()))
    tasks.append(asyncio.create_task(context.library_list.run()))
    tasks.append(asyncio.create_task(context.quick_adds.run()))
    if context.credentials is not None:
        tasks.append(asyncio.create_task(context.credentials.run()))
        app_logger.info("Credential health on the health poll cadence.")
    tasks.append(asyncio.create_task(attention_desk.run(context)))
    tasks.append(asyncio.create_task(DeadCopies(context).run()))
    app_logger.info("Follow poll every %ds (0 pauses).", config.follow_poll_interval_seconds)
    try:
        yield
    finally:
        await context.tidy.stop()
        context.library_list.stop()
        await context.options_search.stop()
        await context.group_answers.stop()
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


app: FastAPI = FastAPI(
    title="medialab-orchestrator API",
    version=importlib.metadata.version("medialab-orchestrator"),
    description=(
        "Front-door orchestrating gateway for the medialab media lifecycle. "
        "The Discord bot talks only to this service; it brokers search, download, "
        "status, and the post-download pipeline, fanning out to torrent-downloader "
        "and medialab-jellyfin. A SQLite job table spans the full lifecycle.\n\n"
        "All endpoints except `/api/v1/health` require an `X-API-Key` header, and "
        "`X-Medialab-Person` for whom the call is made."
    ),
    contact={"name": "Michael Marchand", "url": "https://github.com/MickMarch"},
    openapi_tags=[
        {"name": "System", "description": "Aggregated health."},
        {"name": "Search", "description": "Stateless TMDB / torrent search proxies."},
        {"name": "Discover", "description": "Trending and popular-by-genre titles from TMDB."},
        {"name": "Shows", "description": "A show's seasons and episodes with library state."},
        {"name": "Attention", "description": "What needs somebody, and dealing with it."},
        {"name": "Watchlist", "description": "One shared list of titles saved for later."},
        {"name": "Gateway", "description": "Download submission, transfers, jobs, storage."},
        {"name": "Notices", "description": "Media-ready Discord messages and their delivery."},
        {"name": "Household", "description": "Signing in, and who may do what."},
        {"name": "Webhooks", "description": "qBittorrent completion entry point."},
    ],
    lifespan=lifespan,
)
app.state.limiter = limiter


@app.exception_handler(RateLimitExceeded)
async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    retry_after: int = exc.limit.limit.GRANULARITY.seconds  # type: ignore[union-attr]
    response = JSONResponse(
        status_code=429,
        content={
            "status": "error",
            "code": ErrorCode.RATE_LIMITED.value,
            "detail": f"Rate limit exceeded. Retry after {retry_after} seconds.",
        },
    )
    response.headers["Retry-After"] = str(retry_after)
    return response


app.add_middleware(FreshPageMiddleware)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(AppException)
async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"status": "error", "code": exc.code.value, "detail": exc.detail},
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # Without what was sent: that can be a password.
    detail = "; ".join(
        f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
    )
    return JSONResponse(
        status_code=422,
        content={"status": "error", "code": ErrorCode.INVALID_INPUT.value, "detail": detail},
    )


# Health stays public. Everything else takes the gateway key, and says for whom.
app.include_router(system.router, prefix=API_PREFIX)
for module in (
    search,
    discover,
    people,
    leftovers,
    tidy,
    library,
    shows,
    watchlist,
    gateway,
    settings,
    webhooks,
    bot_people,
    notices,
    coming_up,
    attention,
    notifications,
    credentials,
    household,
):
    app.include_router(
        module.router,
        prefix=API_PREFIX,
        dependencies=[Depends(verify_api_key), Depends(get_asker)],
    )


def custom_openapi() -> dict:
    if app.openapi_schema:
        return app.openapi_schema
    from fastapi.openapi.utils import get_openapi

    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        contact=app.contact,
        tags=app.openapi_tags,
        routes=app.routes,
    )
    for path, methods in schema.get("paths", {}).items():
        for operation in methods.values():
            if path == HEALTH_PATH:
                operation["security"] = []
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]


def main() -> None:
    """Start the production uvicorn server."""
    app_logger.info("Starting medialab-orchestrator API Server...")
    uvicorn.run("medialab_orchestrator.main:app", host=config.api_host, port=config.api_port)


def dev() -> None:
    """Start the uvicorn server with hot-reload enabled for local development."""
    app_logger.info("Starting medialab-orchestrator API Server in DEV MODE...")
    uvicorn.run(
        "medialab_orchestrator.main:app",
        host=config.api_host,
        port=config.api_port,
        reload=True,
    )


if __name__ == "__main__":
    main()
