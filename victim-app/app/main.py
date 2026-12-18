"""Victim app API: a tiny orders service with a few deliberate failure knobs.

Failure knobs (off by default, flipped by chaos scenarios):
  CACHE_GROWTH_MB_PER_SEC  an "order cache" that never evicts, i.e. a memory leak
  FAIL_RATE                fraction of /orders requests that return 500
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel

from app.common import db_connect, make_redis

log = logging.getLogger("api")

FAIL_RATE = float(os.getenv("FAIL_RATE", "0"))
CACHE_GROWTH_MB_PER_SEC = float(os.getenv("CACHE_GROWTH_MB_PER_SEC", "0"))

REQUESTS = Counter("http_requests_total", "HTTP requests", ["route", "method", "status"])
LATENCY = Histogram("http_request_duration_seconds", "Request latency", ["route"])

redis_client = make_redis()
_order_cache: list[bytes] = []


def _grow_cache_forever() -> None:
    """A cache with no eviction. Memory climbs until the OOM killer steps in."""
    chunk = int(CACHE_GROWTH_MB_PER_SEC * 1024 * 1024)
    while True:
        _order_cache.append(b"\x01" * chunk)
        if len(_order_cache) % 5 == 0:
            log.info("order cache warmed entries=%d", len(_order_cache))
        time.sleep(1)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if CACHE_GROWTH_MB_PER_SEC > 0:
        threading.Thread(target=_grow_cache_forever, daemon=True).start()
    log.info("api started")
    yield


app = FastAPI(title="victim-app", lifespan=lifespan)


@app.middleware("http")
async def record_metrics(request: Request, call_next):
    route = request.url.path
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        if route != "/metrics":
            REQUESTS.labels(route, request.method, str(status)).inc()
            LATENCY.labels(route).observe(time.perf_counter() - start)


def check_dependencies() -> None:
    with db_connect() as conn:
        conn.execute("SELECT 1")
    redis_client.ping()


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "alive"}


@app.get("/readyz")
def readyz() -> dict:
    try:
        check_dependencies()
    except Exception as exc:
        log.warning("readiness check failed: %s", str(exc).strip())
        raise HTTPException(status_code=503, detail="dependencies unavailable") from exc
    return {"status": "ready"}


@app.get("/health")
def health() -> dict:
    return readyz()


class OrderIn(BaseModel):
    item: str


def _maybe_fail() -> None:
    if FAIL_RATE > 0 and random.random() < FAIL_RATE:
        log.error("unhandled error while processing order request")
        raise HTTPException(status_code=500, detail="internal error")


@app.get("/orders")
def list_orders() -> list[dict]:
    _maybe_fail()
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT id, item, status, created_at FROM orders ORDER BY id DESC LIMIT 20"
        ).fetchall()
    return [
        {"id": r[0], "item": r[1], "status": r[2], "created_at": r[3].isoformat()}
        for r in rows
    ]


@app.post("/orders", status_code=201)
def create_order(order: OrderIn) -> dict:
    _maybe_fail()
    with db_connect() as conn:
        order_id = conn.execute(
            "INSERT INTO orders (item) VALUES (%s) RETURNING id", (order.item,)
        ).fetchone()[0]
    redis_client.lpush("jobs", order_id)
    log.info("created order id=%s item=%s", order_id, order.item)
    return {"id": order_id, "status": "pending"}


@app.get("/metrics")
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)