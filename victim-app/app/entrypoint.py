"""Container startup: wait for the database, then hand the process over to uvicorn."""

import logging
import os

from app.common import wait_for_db

log = logging.getLogger("entrypoint")


def main() -> None:
    wait_for_db(log)
    port = os.getenv("PORT", "8000")
    os.execvp(
        "uvicorn",
        ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", port, "--no-access-log"],
    )


if __name__ == "__main__":
    main()