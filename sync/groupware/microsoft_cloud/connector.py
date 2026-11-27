# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0


import asyncio
from asyncio import CancelledError, Event, Semaphore, TaskGroup
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Final

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.routing import Mount

from sync.core import Core

from ...config import MicrosoftCloudSettings, Settings
from ...model import (
    CalendarEvent,
    EventSource,
    GroupwareSystemName,
    User,
)
from ...ms_graph import DeltaLink, MsGraph
from .database import (
    UserLock,
    acquire_user_job,
    commit_user_job,
    create_schema_if_not_exists,
    release_user_job,
    update_user_status,
)

logger = structlog.stdlib.get_logger()

# the maximum number of asynchronous sync jobs that can be ongoing at once
_MAX_ACTIVE_JOBS: Final = 100

# the maximum amount of time we can wait inside the scheduling loop, before
# continuing to the next iteration
_SCHEDULER_POLL_PERIOD: Final = timedelta(seconds=2)

# how long to wait between succesful delta syncs
_DELTA_SYNC_PERIOD: Final = timedelta(seconds=5)


class MicrosoftCloudGroupware:
    _client: MsGraph
    _database: async_sessionmaker[AsyncSession]
    _settings: MicrosoftCloudSettings
    _core: Core

    def __init__(
        self,
        client: MsGraph,
        database: async_sessionmaker[AsyncSession],
        settings: Settings,
        core: Core,
    ) -> None:
        self._client = client
        self._database = database
        assert settings.microsoft_cloud is not None
        self._settings = settings.microsoft_cloud
        self._core = core

    async def setup(self) -> None:
        async with self._database() as session:
            await create_schema_if_not_exists(session)

    async def run(self, stop: Event | None = None) -> None:
        logger.info("started connector")
        semaphore = Semaphore(_MAX_ACTIVE_JOBS)
        async with TaskGroup() as tg:
            while stop is None or not stop.is_set():
                # checking if the semaphore is locked lets us re-check the stop
                # signal instead of hanging indefinitely. Checking before
                # acquiring is fine, because this async task cannot be suspended
                # between this call to .locked() and the subsequent call to .acquire()
                if semaphore.locked():
                    logger.debug("max number of jobs reached")
                    await asyncio.sleep(_SCHEDULER_POLL_PERIOD.total_seconds())
                    continue
                _ = await semaphore.acquire()
                # the job acquires its own lock, so a job cancelled before it
                # starts cannot strand one. See `_sync_job`.
                _ = tg.create_task(self._sync_job(semaphore))
        logger.info("stop signal received")

    async def _sync_job(self, semaphore: Semaphore) -> None:
        """Acquire and run one user's job, releasing its lock on every outcome.

        The lock is acquired here rather than in `run`, so that it is only ever
        held by a task that has already started. A task cancelled before its
        first step never runs its body, so a lock acquired in `run` and handed
        to such a task would be stranded until it expires.
        """

        try:
            async with self._database() as session:
                lock = await acquire_user_job(session, timeout=timedelta(hours=1))
                await session.commit()
            if lock is None:
                # nothing to sync right now, so let the scheduler come back later
                await asyncio.sleep(_SCHEDULER_POLL_PERIOD.total_seconds())
                return
            try:
                if _full_sync_due(lock, self._settings):
                    await self._full_sync(lock)
                else:
                    await self._delta_sync(lock)
            except CancelledError:
                # re-raise CancelledError to implement clean shutdowns
                async with self._database() as session:
                    await release_user_job(session, lock)
                    await session.commit()
                raise
            except Exception:
                logger.exception(
                    "sync job failed, aborting it",
                    user_id=lock.user.id,
                )
                async with self._database() as session:
                    await release_user_job(session, lock)
                    await session.commit()
        finally:
            semaphore.release()

    def get_groupware_system_name(self) -> GroupwareSystemName:
        return GroupwareSystemName("microsoft_cloud")

    def get_webhooks_mount(self) -> Mount:
        return Mount("/ms_cloud", routes=[])

    def get_events(
        self,
        user: User,
        window_start: datetime,
        window_end: datetime,
    ) -> AsyncIterator[CalendarEvent]:
        _ = user
        _ = window_start
        _ = window_end
        raise NotImplementedError

    async def update_user_list(self, users: set[User]) -> None:
        async with self._database() as session:
            await update_user_status(session, users)
            await session.commit()

    async def create_events(self, user: User, events: list[CalendarEvent]) -> None:
        _ = user
        _ = events
        raise NotImplementedError

    async def delete_events(self, user: User, events: list[EventSource]) -> None:
        _ = user
        _ = events
        raise NotImplementedError

    async def update_events(self, user: User, updates: list[CalendarEvent]) -> None:
        _ = user
        _ = updates
        raise NotImplementedError

    async def _full_sync(self, lock: UserLock):
        logger.debug(
            "performing full sync",
            user_id=lock.user.id,
            lock_id=lock.lock_id,
        )

        now = datetime.now(UTC)
        window_start = now - timedelta(days=7)
        window_end = now + timedelta(days=30 * 4)  # 4 months
        delta_link = None
        events: list[CalendarEvent] = []
        async for item in self._client.list_calendar_events(
            user_id=lock.user.id,
            window_start=window_start,
            window_end=window_end,
        ):
            if isinstance(item, DeltaLink):
                delta_link = item
                break
            _, event = item
            events.append(event)
        assert delta_link is not None

        await self._core.full_sync(
            self.get_groupware_system_name(),
            lock.user,
            events,
            window_start,
            window_end,
        )

        async with self._database() as session:
            await commit_user_job(
                session,
                lock,
                new_delta_link=delta_link,
                polling_period=self._settings.full_sync_period,
                full_sync=True,
            )
            await session.commit()

    async def _delta_sync(self, lock: UserLock):
        logger.debug(
            "performing delta sync",
            user_id=lock.user.id,
            lock_id=lock.lock_id,
        )
        # TODO: actual implementation here
        async with self._database() as session:
            await release_user_job(session, lock)
            await session.commit()


def _full_sync_due(lock: UserLock, settings: MicrosoftCloudSettings) -> bool:
    # TODO: if thundering herd ever becomes a problem, we can pick a random number
    #   for each user, which is updated only when a full sync is performed, and
    #   we use that to pick the full sync period randomly
    return (
        lock.delta_link is None
        or lock.last_full_sync + settings.full_sync_period <= datetime.now(UTC)
    )
