# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0


import asyncio
from asyncio import TaskGroup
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

    async def run(self) -> None:
        """Runs the connector's scheduling loop indefinitely.

        If you need cancellation, wrap this call in a task."""
        logger.info("started connector")
        async with TaskGroup() as tg:
            for idx in range(_MAX_ACTIVE_JOBS):
                _ = tg.create_task(self._worker(idx))

    async def _worker(self, idx: int) -> None:
        logger.debug("started worker", idx=idx)
        while True:
            if not await self._sync_job():
                # if there were no jobs to run, we sleep a little, so we don't
                # spam the database on an empty queue
                await asyncio.sleep(_SCHEDULER_POLL_PERIOD.total_seconds())

    async def _sync_job(self) -> bool:
        """Acquire and run one user's job, returning a boolean for whether a job was needed at all."""

        lock = await acquire_user_job(self._database, timeout=timedelta(hours=1))
        if lock is None:
            return False

        try:
            if _full_sync_due(lock, self._settings):
                await self._full_sync(lock)
            else:
                await self._delta_sync(lock)
        except Exception:
            logger.exception("sync job failed", user_id=lock.user.id)
        finally:
            await release_user_job(self._database, lock)

        # this means we _did_ run the job, regardless of whether it succeeded
        return True

    def get_groupware_system_name(self) -> GroupwareSystemName:
        return GroupwareSystemName("microsoft_cloud")

    def get_webhooks_mount(self) -> Mount:
        return Mount("/ms_cloud", routes=[])

    async def get_events(
        self,
        user: User,
        window_start: datetime,
        window_end: datetime,
    ) -> AsyncIterator[CalendarEvent]:
        """Every event in the user's calendar that overlaps the window, both
        the ones Microsoft owns and the ones copied from other systems."""

        async for item in self._client.list_calendar_events(
            user_id=user.id,
            window_start=window_start,
            window_end=window_end,
        ):
            if isinstance(item, DeltaLink):
                continue
            _, event = item
            yield event

    async def update_user_list(self, users: set[User]) -> None:
        async with self._database() as session:
            await update_user_status(session, users)
            await session.commit()

    async def create_events(self, user: User, events: list[CalendarEvent]) -> None:
        """Copy each event into the user's calendar, keeping its source so
        later deletes and updates can find the copy."""

        for event in events:
            _ = await self._client.create_event(user.id, event)

    async def delete_events(self, user: User, events: list[EventSource]) -> None:
        """Delete every copy of each source event from the user's calendar. A
        source event with no copy is left alone."""

        for source in events:
            for event_id in await self._find_copies(user, source):
                await self._client.delete_event(user.id, event_id)

    async def update_events(self, user: User, updates: list[CalendarEvent]) -> None:
        """Overwrite every copy of each event in the user's calendar. An event
        with no copy is left for the next full sync to create."""

        for event in updates:
            for event_id in await self._find_copies(user, event.get_source()):
                await self._client.update_event(user.id, event_id, event)

    async def _find_copies(self, user: User, source: EventSource) -> list[str]:
        event_ids = await self._client.find_event_ids(user.id, source)
        if not event_ids:
            logger.info(
                "no copy of event",
                user_id=user.id,
                system=source.system,
                original_id=source.original_id,
            )
        return event_ids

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

        await commit_user_job(
            self._database,
            lock,
            new_delta_link=delta_link,
            polling_period=self._settings.full_sync_period,
            full_sync=True,
        )

    async def _delta_sync(self, lock: UserLock):
        logger.debug(
            "performing delta sync",
            user_id=lock.user.id,
            lock_id=lock.lock_id,
        )
        # TODO: actual implementation here
        await release_user_job(self._database, lock)


def _full_sync_due(lock: UserLock, settings: MicrosoftCloudSettings) -> bool:
    # TODO: if thundering herd ever becomes a problem, we can pick a random number
    #   for each user, which is updated only when a full sync is performed, and
    #   we use that to pick the full sync period randomly
    return (
        lock.delta_link is None
        or lock.last_full_sync + settings.full_sync_period <= datetime.now(UTC)
    )
