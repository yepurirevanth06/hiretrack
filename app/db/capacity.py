"""Does the connection pool fit in Postgres?

Every worker process opens its own pool, so the API can hold up to
workers x (pool_size + max_overflow) connections. Postgres refuses connection
number max_connections + 1 with "too many clients", and a few slots are
reserved for superusers. Some headroom is left for migrations, psql and
other services. If the pools can't fit, say so loudly at startup, with numbers
that would, instead of finding out at peak traffic.
"""

import logging
from dataclasses import dataclass

from sqlalchemy import Engine, text

from app.core.config import settings

log = logging.getLogger(__name__)

HEADROOM = 10  # connections kept free for migrations, psql, cron jobs


@dataclass(frozen=True)
class ConnectionBudget:
    workers: int
    per_worker: int  # pool_size + max_overflow
    max_connections: int
    reserved: int

    @property
    def needed(self) -> int:
        return self.workers * self.per_worker

    @property
    def available(self) -> int:
        return self.max_connections - self.reserved - HEADROOM

    @property
    def fits(self) -> bool:
        return self.needed <= self.available

    def advice(self) -> str:
        per_worker = max(self.available // max(self.workers, 1), 1)
        return (
            f"{self.workers} workers x {self.per_worker} connections = {self.needed}, "
            f"but Postgres has room for {self.available} "
            f"(max_connections {self.max_connections} - {self.reserved} reserved "
            f"- {HEADROOM} headroom). Set DB_POOL_SIZE + DB_MAX_OVERFLOW to at most "
            f"{per_worker} per worker, use fewer workers, or put PgBouncer in front."
        )


def connection_budget(
    engine: Engine, workers: int, per_worker: int
) -> ConnectionBudget:
    with engine.connect() as connection:
        max_connections = int(
            connection.execute(text("SHOW max_connections")).scalar_one()
        )
        reserved = int(
            connection.execute(text("SHOW superuser_reserved_connections")).scalar_one()
        )
    return ConnectionBudget(workers, per_worker, max_connections, reserved)


def check_connection_budget(engine: Engine) -> ConnectionBudget | None:
    """Run once per worker at startup. Never stops the app from starting."""
    try:
        budget = connection_budget(
            engine,
            settings.web_concurrency,
            settings.db_pool_size + settings.db_max_overflow,
        )
    except Exception:  # a failed check must never block startup
        log.warning("could not check the connection budget", exc_info=True)
        return None
    if not budget.fits:
        log.error("connection pools don't fit in Postgres: %s", budget.advice())
    return budget
