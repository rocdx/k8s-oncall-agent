"""Shared config and connections for the victim app's API and worker."""

from __future__ import annotations

import logging
import os
import sys
import time

import psycopg
import redis

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    stream=sys.stdout,
)

DB_HOST = os.getenv("DB_HOST", "postgres")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME", "orders")
DB_USER = os.getenv("DB_USER", "orders")
DB_PASSWORD = os.getenv("DB_PASSWORD", "")
REDIS_HOST = os.getenv("REDIS_HOST", "redis")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
STARTUP_DB_RETRIES = int(os.getenv("STARTUP_DB_RETRIES", "5"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id SERIAL PRIMARY KEY,
    item TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def db_connect() -> psycopg.Connection:
    return psycopg.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        connect_timeout=3,
    )


def make_redis(socket_timeout: float = 2.0) -> redis.Redis:
    return redis.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        socket_timeout=socket_timeout,
        socket_connect_timeout=2,
    )


def wait_for_db(log: logging.Logger) -> None:
    """Block until Postgres answers and the table exists, or exit the process."""
    last_error: Exception | None = None
    for attempt in range(1, STARTUP_DB_RETRIES + 1):
        try:
            with db_connect() as conn:
                conn.execute(SCHEMA)
            log.info("connected to database host=%s db=%s", DB_HOST, DB_NAME)
            return
        except Exception as exc:
            last_error = exc
            log.warning(
                "database connection attempt %d/%d to host=%s failed: %s",
                attempt, STARTUP_DB_RETRIES, DB_HOST, str(exc).strip(),
            )
            time.sleep(2)
    log.error(
        "FATAL: could not connect to database host=%s after %d attempts: %s",
        DB_HOST, STARTUP_DB_RETRIES, str(last_error).strip(),
    )
    sys.exit(1)
