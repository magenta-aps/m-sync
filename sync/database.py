# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0

import hashlib
from datetime import timedelta

from sqlalchemy import ColumnElement, func, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from sync.config import Settings


def make_database_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url, connect_args={"connect_timeout": 5}
    )


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def check_database(engine: AsyncEngine) -> None:
    """Verify database connectivity, raising an exception if it is down."""
    async with engine.connect() as conn:
        _ = await conn.execute(text("SELECT 1"))


def make_lock_key(name: str) -> int:
    """Generates a stable signed 64-bit int from a string."""
    digest = hashlib.blake2b(name.encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def make_interval(hours: int = 0, secs: float = 0) -> ColumnElement[timedelta]:
    # this is a workaround for this issue: https://github.com/sqlalchemy/sqlalchemy/discussions/8474
    return func.make_interval(0, 0, 0, 0, hours, 0, secs)
