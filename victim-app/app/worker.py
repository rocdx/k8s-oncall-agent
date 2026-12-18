"""Worker: pulls order IDs off the Redis queue and marks them processed."""

from __future__ import annotations

import logging
import time

from app.common import db_connect, make_redis, wait_for_db

log = logging.getLogger("worker")


def main() -> None:
    wait_for_db(log)
    queue = make_redis(socket_timeout=10)
    log.info("worker started, waiting for jobs")
    while True:
        try:
            item = queue.brpop("jobs", timeout=5)
            if item is None:
                continue
            order_id = int(item[1])
            with db_connect() as conn:
                conn.execute(
                    "UPDATE orders SET status = 'processed' WHERE id = %s", (order_id,)
                )
            log.info("processed order id=%s", order_id)
        except Exception as exc:
            log.error("worker error: %s", str(exc).strip())
            time.sleep(2)


if __name__ == "__main__":
    main()