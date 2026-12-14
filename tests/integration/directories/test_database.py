# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sync.directories.database import (
    acquire_refresh_job,
    commit_refresh_job,
    create_tables_if_not_exists,
    refresh_lock_table,
    release_refresh_job,
)

_LONG_AGO = datetime(year=2020, month=1, day=1, tzinfo=UTC)
_FUTURE = datetime.now(tz=UTC) + timedelta(days=1)
_TOLERANCE = timedelta(seconds=5)


@pytest.fixture
async def database(
    empty_db: async_sessionmaker[AsyncSession],
) -> async_sessionmaker[AsyncSession]:
    await create_tables_if_not_exists(empty_db)
    return empty_db


async def test_database_schema(database: async_sessionmaker[AsyncSession]) -> None:
    """Tests that the initial table creation contains exactly one row with the
    expected columns."""

    async with database() as session:
        res = await session.execute(
            select(
                refresh_lock_table.c.due_at,
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.lock_expires_at,
            )
        )
        row = res.one()
        assert row is not None
        _due_at, locked_by, _lock_expires_at = row
        assert locked_by is None


async def test_setup_seeds_exactly_one_row(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """Setting up the database again must not add another row to the table.

    Every worker runs setup on startup, so a fresh row on every call would
    accumulate one row per restart."""

    await create_tables_if_not_exists(database)

    async with database() as session:
        count = await session.scalar(
            select(func.count()).select_from(refresh_lock_table)
        )

    assert count == 1


async def test_acquire_refresh_job(database: async_sessionmaker[AsyncSession]) -> None:
    lock = await acquire_refresh_job(
        database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
    )

    assert lock is not None
    assert lock.released == False

    async with database() as session:
        res = await session.execute(
            select(
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.lock_expires_at,
            )
        )
        row = res.one()
        assert row is not None
        locked_by, lock_expires_at = row
        assert locked_by == lock.lock_id
        assert lock_expires_at > datetime.now(UTC)


async def test_acquire_refresh_job_expired(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """Tests that a locked job can be acquired if the lock has expired."""

    async with database() as session:
        _ = await session.execute(
            refresh_lock_table.update().values(
                due_at=_LONG_AGO,
                locked_by=uuid.uuid4(),
                lock_expires_at=_LONG_AGO,
            )
        )
        await session.commit()

        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )

        assert lock is not None

        res = await session.execute(
            select(
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.lock_expires_at,
            )
        )
        row = res.one()
        assert row is not None
        locked_by, lock_expires_at = row
        assert locked_by == lock.lock_id
        assert lock_expires_at > datetime.now(UTC)


async def test_acquire_refresh_job_fails_if_not_due(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """Tests that a lock can't be acquired if the job is not due."""

    async with database() as session:
        _ = await session.execute(refresh_lock_table.update().values(due_at=_FUTURE))
        await session.commit()

        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )

        assert lock is None


async def test_acquire_refresh_job_fails_if_locked(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """Tests that a lock can't be acquired if it is already locked."""

    async with database() as session:
        _ = await session.execute(
            refresh_lock_table.update().values(
                due_at=_LONG_AGO,
                locked_by=uuid.uuid4(),
                lock_expires_at=_FUTURE,
            )
        )
        await session.commit()

        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )

        assert lock is None


async def test_commit_refresh_job(database: async_sessionmaker[AsyncSession]) -> None:
    """Tests that committing a job unlocks it and schedules the next job."""

    async with database() as session:
        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )
        assert lock is not None

        await commit_refresh_job(database, lock, period=timedelta(hours=1))

        res = await session.execute(
            select(
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.due_at,
                refresh_lock_table.c.lock_expires_at,
            )
        )
        row = res.one()
        assert row is not None
        locked_by, due_at, lock_expires_at = row
        assert locked_by is None

        # the next job is scheduled one period from now
        expected_due_at = datetime.now(UTC) + timedelta(hours=1)
        assert abs(due_at - expected_due_at) < _TOLERANCE
        assert abs(lock_expires_at - datetime.now(UTC)) < _TOLERANCE
        assert lock.released == True


async def test_commit_refresh_job_lost_lock(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """Tests that committing a job after the lock has been stolen by another
    worker does nothing."""

    async with database() as session:
        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )
        assert lock is not None

        # simulate another worker taking over the lock
        other_lock = uuid.uuid4()
        _ = await session.execute(
            refresh_lock_table.update().values(locked_by=other_lock)
        )
        await session.commit()

        await commit_refresh_job(database, lock, period=timedelta(hours=1))

        res = await session.execute(
            select(
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.due_at,
            )
        )
        row = res.one()
        assert row is not None
        locked_by, due_at = row
        assert locked_by == other_lock

        # the commit did not apply, so the schedule from the acquire remains
        expected_due_at = datetime.now(UTC) + timedelta(minutes=1)
        assert abs(due_at - expected_due_at) < _TOLERANCE


async def test_commit_refresh_job_released(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """Tests that committing a job after it has been released does nothing."""

    async with database() as session:
        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )
        assert lock is not None

        await release_refresh_job(database, lock)
        await commit_refresh_job(database, lock, period=timedelta(hours=1))

        res = await session.execute(
            select(
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.due_at,
            )
        )
        row = res.one()
        assert row is not None
        locked_by, due_at = row
        assert locked_by is None

        # the commit did not apply, so the schedule from the acquire remains
        expected_due_at = datetime.now(UTC) + timedelta(minutes=1)
        assert abs(due_at - expected_due_at) < _TOLERANCE


async def test_release_refresh_job(database: async_sessionmaker[AsyncSession]) -> None:
    """Tests that releasing a lock does nothing beside releasing the lock."""

    async with database() as session:
        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )
        assert lock is not None

        await release_refresh_job(database, lock)

        res = await session.execute(
            select(
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.due_at,
                refresh_lock_table.c.lock_expires_at,
            )
        )
        row = res.one()
        assert row is not None
        locked_by, due_at, lock_expires_at = row
        assert locked_by is None

        # the schedule and expiry from the acquire are left untouched
        expected_due_at = datetime.now(UTC) + timedelta(minutes=1)
        assert abs(due_at - expected_due_at) < _TOLERANCE
        assert lock_expires_at > datetime.now(UTC)
        assert lock.released == True


async def test_release_refresh_job_lost_lock(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """Tests that releasing a lock after the lock has been stolen by another
    worker does nothing."""

    async with database() as session:
        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )
        assert lock is not None

        # simulate another worker taking over the lock
        other_lock = uuid.uuid4()
        _ = await session.execute(
            refresh_lock_table.update().values(locked_by=other_lock)
        )
        await session.commit()

        await release_refresh_job(database, lock)

        res = await session.execute(
            select(
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.due_at,
            )
        )
        row = res.one()
        assert row is not None
        locked_by, due_at = row
        assert locked_by == other_lock

        # the release did not apply, so the schedule from the acquire remains
        expected_due_at = datetime.now(UTC) + timedelta(minutes=1)
        assert abs(due_at - expected_due_at) < _TOLERANCE


async def test_release_refresh_job_twice(
    database: async_sessionmaker[AsyncSession],
) -> None:
    """Tests that a double-release does nothing on the second release."""

    async with database() as session:
        lock = await acquire_refresh_job(
            database, backoff=timedelta(minutes=1), timeout=timedelta(minutes=2)
        )
        assert lock is not None

        await release_refresh_job(database, lock)
        await release_refresh_job(database, lock)

        res = await session.execute(
            select(
                refresh_lock_table.c.locked_by,
                refresh_lock_table.c.due_at,
            )
        )
        row = res.one()
        assert row is not None
        locked_by, due_at = row
        assert locked_by is None

        # the schedule from the acquire remains
        expected_due_at = datetime.now(UTC) + timedelta(minutes=1)
        assert abs(due_at - expected_due_at) < _TOLERANCE
