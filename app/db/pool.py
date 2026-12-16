"""psycopg3 connection pools with explicit limits.

Two pools, two roles:
  * the read-write pool (role app_rw) backs the service layer;
  * the read-only pool (role app_ro, SELECT-only) is for the read-only query
    tool. Its sessions default to read-only transactions.

Every pooled connection is pinned to UTC and has a statement timeout.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

__all__ = ["PoolSettings", "get_pool", "get_ro_pool", "close_pools"]


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    value = int(raw)
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


@dataclass(frozen=True)
class PoolSettings:
    conninfo: str
    min_size: int = 1
    max_size: int = 10
    timeout: float = 10.0          # seconds to wait for a free connection
    max_idle: float = 300.0        # close idle connections after this many seconds
    max_lifetime: float = 1800.0   # recycle connections after this many seconds
    statement_timeout_ms: int = 5000
    read_only: bool = False
    name: str = "scheduler"

    def __post_init__(self) -> None:
        if not self.conninfo:
            raise ValueError("conninfo is required")
        if not 0 <= self.min_size <= self.max_size or self.max_size < 1:
            raise ValueError("pool sizes must satisfy 0 <= min_size <= max_size and max_size >= 1")

    @classmethod
    def from_env(cls, *, read_only: bool = False) -> "PoolSettings":
        var = "DATABASE_URL_RO" if read_only else "DATABASE_URL"
        conninfo = os.environ.get(var)
        if not conninfo:
            raise RuntimeError(f"{var} is not set")
        return cls(
            conninfo=conninfo,
            min_size=_env_int("DB_POOL_MIN_SIZE", 1),
            max_size=_env_int("DB_POOL_MAX_SIZE", 10, minimum=1),
            timeout=float(_env_int("DB_POOL_TIMEOUT", 10, minimum=1)),
            max_idle=float(_env_int("DB_POOL_MAX_IDLE", 300, minimum=1)),
            max_lifetime=float(_env_int("DB_POOL_MAX_LIFETIME", 1800, minimum=60)),
            statement_timeout_ms=_env_int("DB_STATEMENT_TIMEOUT_MS", 5000, minimum=1),
            read_only=read_only,
            name="scheduler-ro" if read_only else "scheduler-rw",
        )

    def connect_kwargs(self) -> dict:
        # Server settings travel as libpq startup options, so no SQL is built.
        options = f"-c timezone=UTC -c statement_timeout={int(self.statement_timeout_ms)}"
        if self.read_only:
            options += " -c default_transaction_read_only=on"
        return {
            "row_factory": dict_row,
            "options": options,
            "application_name": self.name,
            "connect_timeout": 5,
        }


def build_pool(settings: PoolSettings) -> ConnectionPool:
    pool = ConnectionPool(
        conninfo=settings.conninfo,
        kwargs=settings.connect_kwargs(),
        min_size=settings.min_size,
        max_size=settings.max_size,
        timeout=settings.timeout,
        max_idle=settings.max_idle,
        max_lifetime=settings.max_lifetime,
        check=ConnectionPool.check_connection,  # drop dead connections on checkout
        name=settings.name,
        open=False,
    )
    pool.open(wait=True, timeout=settings.timeout)
    return pool


_lock = threading.Lock()
_pools: dict[str, ConnectionPool] = {}


def _get(kind: str, read_only: bool) -> ConnectionPool:
    pool = _pools.get(kind)
    if pool is not None:
        return pool
    with _lock:
        if kind not in _pools:
            _pools[kind] = build_pool(PoolSettings.from_env(read_only=read_only))
        return _pools[kind]


def get_pool() -> ConnectionPool:
    """The shared read-write pool (role app_rw)."""
    return _get("rw", read_only=False)


def get_ro_pool() -> ConnectionPool:
    """The shared read-only pool (role app_ro)."""
    return _get("ro", read_only=True)


def close_pools() -> None:
    with _lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()
