"""FastAPI app entry point."""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sse_starlette.sse import EventSourceResponse

from agent.pipeline import refine_with_schema, run_pipeline, run_pipeline_sync
from config import ALLOWED_ORIGINS, MAX_QUERY_CHARS
from models.schema import InferredSchema, RefineRequest
from utils.cache import CacheDB
from utils.limits import SpendingGuard, refuse_other_websites, visitor_of
from utils.llm import LimitReached, ServiceFailed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s: %(message)s")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    cache = CacheDB()
    await cache.init()
    app.state.cache = cache
    logger.info("Cache initialized")
    guard = SpendingGuard()
    await guard.init()
    app.state.guard = guard
    try:
        yield
    finally:
        await guard.close()
        await cache.close()


app = FastAPI(title="Agentic Search Engine", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.exception_handler(LimitReached)
async def limit_reached(_: Request, exc: LimitReached) -> JSONResponse:
    return JSONResponse(
        {"detail": str(exc)}, status_code=429, headers={"Retry-After": str(exc.retry_after)}
    )


@app.exception_handler(ServiceFailed)
async def service_failed(_: Request, exc: ServiceFailed) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=503)


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/api/search", dependencies=[Depends(refuse_other_websites)])
async def search_stream(
    request: Request,
    q: str = Query(..., description="Topic query", max_length=MAX_QUERY_CHARS),
):
    """SSE endpoint that streams status, partial, and final result events."""
    if not q.strip():
        raise HTTPException(400, "q is required")
    return EventSourceResponse(_guarded_stream(q.strip(), visitor_of(request)))


async def _guarded_stream(query: str, visitor: str) -> AsyncIterator[dict]:
    try:
        async with app.state.guard.run(visitor) as cost:
            async for event in run_pipeline(query, app.state.cache, cost):
                yield event
    except LimitReached as e:
        # The browser's EventSource cannot read an error response, so send an event instead.
        yield {"event": "error", "data": json.dumps({"message": str(e)})}


@app.get("/api/search/sync", dependencies=[Depends(refuse_other_websites)])
async def search_sync(
    request: Request,
    q: str = Query(..., description="Topic query", max_length=MAX_QUERY_CHARS),
):
    """Non-streaming version: returns the full result as JSON. Useful for benchmarks."""
    if not q.strip():
        raise HTTPException(400, "q is required")
    async with app.state.guard.run(visitor_of(request)) as cost:
        result = await run_pipeline_sync(q.strip(), app.state.cache, cost)
    return result.model_dump()


@app.post("/api/search/refine", dependencies=[Depends(refuse_other_websites)])
async def refine(request: Request, payload: RefineRequest):
    """Re-run extraction with a user-modified schema. Uses cached scrapes."""
    if not payload.query.strip():
        raise HTTPException(400, "query is required")
    if not payload.columns:
        raise HTTPException(400, "columns must be non-empty")
    schema = InferredSchema(
        entity_type=payload.entity_type or "entity",
        columns=payload.columns,
        column_descriptions=payload.column_descriptions or {c: "" for c in payload.columns},
    )
    async with app.state.guard.run(visitor_of(request)) as cost:
        result = await refine_with_schema(payload.query.strip(), schema, app.state.cache, cost)
    return result.model_dump()
