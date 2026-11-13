from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.settings import get_settings

_pool: ConnectionPool[Connection[Any]] | None = None


def open_pool() -> None:
    global _pool
    settings = get_settings()
    _pool = ConnectionPool(
        conninfo=settings.database_url,
        min_size=1,
        max_size=10,
        kwargs={"row_factory": dict_row, "prepare_threshold": None},
        open=False,
    )
    _pool.open(wait=True)


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


def get_pool() -> ConnectionPool[Connection[Any]]:
    if _pool is None:
        raise RuntimeError("Database connection pool is not open")
    return _pool


@contextmanager
def tenant_transaction(
    business_id: str,
    auth_user_id: str,
) -> Iterator[Connection[Any]]:
    claims = json.dumps({
        "sub": auth_user_id,
        "tenant_id": business_id,
        "role": "authenticated",
    })
    with get_pool().connection() as connection:
        with connection.transaction():
            connection.execute("SET LOCAL ROLE authenticated")
            connection.execute(
                "SELECT set_config('request.jwt.claims', %s, true)",
                (claims,),
            )
            yield connection
