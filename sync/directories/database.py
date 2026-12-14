# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0


import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from textwrap import dedent
from typing import Final, final

import structlog
from sqlalchemy import (
    Column,
    DateTime,
    Integer,
    MetaData,
    Table,
    TypedColumns,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import UUID, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.schema import CreateSchema
from sqlalchemy.sql.functions import now

from sync.database import make_interval, make_lock_key

logger = structlog.stdlib.get_logger()

_metadata = MetaData(schema="directory_service")

# The table always contains exactly one row, identified by this fixed ID.
_JOB_ID: Final = 0


@final
class RefreshLockColumns(TypedColumns):
    job_id = Column(
        Integer,
        primary_key=True,
        comment=dedent(
            """\
            Fixed ID of the single refresh job. The table always contains
            exactly one row.
            """
        ),
    )
    due_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=now(),
        comment=dedent(
            """\
            When the next refresh is due. Acquiring the job pushes it one
            backoff into the future, and committing it one period.
            """
        ),
    )
    locked_by = Column(
        UUID(as_uuid=True),
        comment=dedent(
            """\
            Lease token of the worker currently refreshing, if any. A worker
            only writes results if it still owns the lock.
            """
        ),
    )
    lock_expires_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=now(),
        comment=dedent(
            """\
            Time at which the lock may be reacquired, allowing recovery if a
            worker crashed or became unresponsive while holding it.
            """
        ),
    )


refresh_lock_table = Table(
    "refresh_lock",
    _metadata,
    RefreshLockColumns,
    comment=dedent(
        """\
        A single row, shared by all workers, so that only one worker performs
        each refresh at a time.
        """
    ),
)


async def create_tables_if_not_exists(db: async_sessionmaker[AsyncSession]) -> None:
    """Create the schema and tables if they do not already exist."""

    async with db() as session:
        # advisory lock prevents multiple workers racing to create the schema
        lock_key = make_lock_key("directory_service")
        _ = await session.execute(select(func.pg_advisory_xact_lock(lock_key)))
        _ = await session.execute(CreateSchema("directory_service", if_not_exists=True))
        await session.run_sync(
            lambda session: _metadata.create_all(
                bind=session.connection(), checkfirst=True
            )
        )
        # make sure the row exists, leaving an existing schedule untouched
        _ = await session.execute(
            insert(refresh_lock_table)
            .values(job_id=_JOB_ID)
            .on_conflict_do_nothing(index_elements=[refresh_lock_table.c.job_id])
        )
        await session.commit()


@dataclass
class RefreshLock:
    """A handle to an active refresh job."""

    lock_id: uuid.UUID
    released: bool


async def get_refresh_due_at(db: async_sessionmaker[AsyncSession]) -> datetime | None:
    """Read when the next refresh is due, or `None` if the table has not been
    set up yet.

    Workers that do not acquire the job use this to detect when another worker
    has scheduled a refresh."""
    async with db() as session:
        return await session.scalar(select(refresh_lock_table.c.due_at))


async def acquire_refresh_job(
    db: async_sessionmaker[AsyncSession],
    backoff: timedelta,
    timeout: timedelta,
) -> RefreshLock | None:
    """Claim a refresh job, if it is due and not already being performed.

    Returns `None` if the job is not due yet, or if another worker holds it
    (including when that worker has crashed, until its lock expires)."""

    job_is_due = refresh_lock_table.c.due_at <= now()
    job_is_not_locked = refresh_lock_table.c.locked_by.is_(None) | (
        refresh_lock_table.c.lock_expires_at <= now()
    )

    lock_id = uuid.uuid4()

    async with db() as session:
        res = await session.execute(
            update(refresh_lock_table)
            .where(
                refresh_lock_table.c.job_id == _JOB_ID,
                job_is_due & job_is_not_locked,
            )
            .values(
                due_at=now() + make_interval(secs=backoff.total_seconds()),
                locked_by=lock_id,
                lock_expires_at=now() + make_interval(secs=timeout.total_seconds()),
            )
            .returning(refresh_lock_table.c.locked_by)
        )

        maybe_row = res.first()
        if maybe_row is None:
            return None
        (locked_by,) = maybe_row
        assert locked_by == lock_id, "sanity check"
        lock = RefreshLock(lock_id=lock_id, released=False)
        await session.commit()
    return lock


async def commit_refresh_job(
    db: async_sessionmaker[AsyncSession], lock: RefreshLock, *, period: timedelta
) -> None:
    """Unlock the job, scheduling the next refresh one period from now.

    If the lock has expired, this does nothing, as another worker already took
    the lock."""

    # this is just to avoid an unnecessary query, the query itself is already idempotent
    if lock.released:
        logger.debug("committing a released job does nothing")
        return

    async with db() as session:
        _ = await session.execute(
            update(refresh_lock_table)
            .where(
                refresh_lock_table.c.locked_by == lock.lock_id,
            )
            .values(
                due_at=now() + make_interval(secs=period.total_seconds()),
                locked_by=None,
                lock_expires_at=now(),
            )
        )
        await session.commit()

    lock.released = True


async def release_refresh_job(
    db: async_sessionmaker[AsyncSession], lock: RefreshLock
) -> None:
    """Release the lock without changing the schedule, so the job can be
    retried on a later iteration."""

    # this is just to avoid an unnecessary query, the query itself is already idempotent
    if lock.released:
        logger.debug("releasing an already released job does nothing")
        return

    async with db() as session:
        _ = await session.execute(
            update(refresh_lock_table)
            .where(
                refresh_lock_table.c.locked_by == lock.lock_id,
            )
            .values(locked_by=None)
        )
        await session.commit()

    lock.released = True
