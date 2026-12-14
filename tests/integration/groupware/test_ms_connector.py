# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0


import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.functions import now
from tenacity import retry, stop_after_delay, wait_fixed

from sync.config import Settings
from sync.core import Core
from sync.groupware.microsoft_cloud.connector import MicrosoftCloudGroupware
from sync.groupware.microsoft_cloud.database import (
    create_schema_if_not_exists,
    users_table,
)
from sync.model import (
    MICROSOFT_CLOUD,
    CalendarEvent,
    DatetimeInterval,
    EventSource,
    FreeBusyStatus,
    GroupwareSystemName,
    User,
)
from sync.ms_graph import DeltaLink, MsGraph
from sync.protocols import GroupwareConnector
from tests.helpers import DummyDirectoryService, DummyGroupware, DummyMsGraph


@pytest.fixture
async def database(
    empty_db: async_sessionmaker[AsyncSession],
) -> async_sessionmaker[AsyncSession]:
    async with empty_db() as session:
        await create_schema_if_not_exists(session)
    return empty_db


_DUMMY = GroupwareSystemName("dummy")
_T0 = datetime(2020, 1, 1, tzinfo=UTC)
_WINDOW_END = _T0 + timedelta(days=1)


@pytest.fixture
async def user(ms_graph: MsGraph, ms_user: User) -> AsyncIterator[User]:
    """The test user on the real Microsoft calendar, with the events a test
    leaves in the window deleted after it."""

    yield ms_user
    for event_id in await _listed_ids(ms_graph, ms_user):
        await ms_graph.delete_event(ms_user.id, event_id)


@pytest.fixture
def mirror(
    ms_graph: MsGraph,
    database: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> MicrosoftCloudGroupware:
    core = Core()
    core.set_directory_service(DummyDirectoryService())
    return MicrosoftCloudGroupware(ms_graph, database, settings, core)


def _event(
    start: datetime,
    *,
    subject: str | None = None,
    original_id: str = "event-1",
    system: GroupwareSystemName = _DUMMY,
) -> CalendarEvent:
    return CalendarEvent(
        source=EventSource(system=system, original_id=original_id),
        interval=DatetimeInterval(start=start, end=start + timedelta(hours=1)),
        subject=subject,
        free_busy_status=FreeBusyStatus.BUSY,
    )


async def _list(ms_graph: MsGraph, user: User) -> list[tuple[str, CalendarEvent]]:
    events: list[tuple[str, CalendarEvent]] = []
    async for event in ms_graph.list_calendar_events(user.id, _T0, _WINDOW_END):
        if isinstance(event, DeltaLink):
            break
        events.append(event)
    return events


async def _listed_ids(ms_graph: MsGraph, user: User) -> list[str]:
    return [event_id for event_id, _ in await _list(ms_graph, user)]


async def _listed(ms_graph: MsGraph, user: User) -> list[CalendarEvent]:
    """The events in the window, in a fixed order, since Microsoft lists them
    in no particular one."""

    return _sorted([event for _, event in await _list(ms_graph, user)])


def _sorted(events: list[CalendarEvent]) -> list[CalendarEvent]:
    return sorted(events, key=lambda event: event.model_dump_json())


async def test_database_schema_creation(
    empty_db: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Calling `setup` should ensure the schema has been created."""

    core = Core()
    core.set_directory_service(DummyDirectoryService())
    connector = MicrosoftCloudGroupware(
        DummyMsGraph(),
        empty_db,
        settings,
        core,
    )

    await connector.setup()

    async with empty_db() as session:
        # then we check that the schema is what we expect by inserting a row
        _ = await session.execute(
            insert(users_table).values(
                id="user-1",
                status="active",
                updated_at=now(),
                sync_due_at=now(),
                lock_expires_at=now(),
                retry_count=0,
            )
        )


async def test_update_user_list(
    database: async_sessionmaker[AsyncSession], settings: Settings
):
    """Tests that users can be updated through the GroupwareConnector interface."""

    core = Core()
    core.set_directory_service(DummyDirectoryService())
    groupware: GroupwareConnector = MicrosoftCloudGroupware(
        DummyMsGraph(),
        database,
        settings,
        core,
    )

    await groupware.update_user_list({User(name="gneurshk", id="user-1")})

    async with database() as session:
        res = await session.execute(
            select(
                users_table.c.id,
                users_table.c.status,
            )
        )
        row = res.first()
        assert row is not None
        id_, status = row
        assert id_ == "user-1"
        assert status == "active"


async def test_full_sync_scheduled(
    ms_graph: MsGraph,
    ms_user: User,
    database: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Tests that a full-sync can be scheduled and reaches Core.

    Sets up an event on the real Microsoft calendar, then sets up a real Microsoft
    connector and a dummy "mirror" connector. When the Microsoft connector starts
    up (on an empty database), it should schedule a full sync almost immediately.

    We then check that Core has delivered the "create_event" to the dummy connector.
    """

    # an event native to Microsoft, within the window covered by full-syncs
    # (the past week through the next year)
    start = datetime.now(UTC) + timedelta(days=30)
    end = start + timedelta(hours=1)
    event = CalendarEvent(
        source=None,
        interval=DatetimeInterval(start=start, end=end),
        free_busy_status=FreeBusyStatus.BUSY,
    )
    event_id = await ms_graph.create_event(ms_user.id, event)
    directory = DummyDirectoryService()
    directory.group_ids["msync-microsoft_cloud-dummy"] = "group-1"
    directory.group_members["group-1"] = [ms_user]
    mirror = DummyGroupware(GroupwareSystemName("dummy"))
    core = Core()
    core.add_groupware(mirror)
    core.set_directory_service(directory)
    groupware = MicrosoftCloudGroupware(ms_graph, database, settings, core)

    # queueing the user makes the full-sync due almost immediately
    await groupware.update_user_list({ms_user})
    run_task = asyncio.create_task(groupware.run())

    @retry(
        wait=wait_fixed(0.5),
        stop=stop_after_delay(10),
        reraise=True,
    )
    async def assert_full_sync_reached_mirror() -> None:
        """The full-sync is asynchronous, so the assertions may fail just
        because it has not completed yet. Retrying them for a while gives it
        time to finish."""

        created = mirror.created_events.get(ms_user)
        assert created is not None, "the full-sync never reached the mirror"

        # the event is native to Microsoft, so the ID Microsoft assigned it
        # doubles as the original ID, and it round-trips through Microsoft
        # unchanged
        assert created == [
            CalendarEvent(
                source=EventSource(system=MICROSOFT_CLOUD, original_id=event_id),
                interval=event.interval,
                free_busy_status=FreeBusyStatus.BUSY,
            )
        ]

    try:
        await assert_full_sync_reached_mirror()
    finally:
        # `run` runs until it is cancelled, and re-raises the cancellation
        # once its outstanding sync jobs have been cancelled and awaited
        _ = run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task


async def test_delete_events_deletes_every_copy(
    mirror: MicrosoftCloudGroupware, ms_graph: MsGraph, user: User
) -> None:
    """Tests that a delete removes every copy of the source event, and leaves
    alone other events, also a copy from another system with the same original
    ID. A source with no copy is no error."""

    doomed = _event(_T0)
    kept = _event(_T0, original_id="kept")
    other_system = _event(_T0, system=GroupwareSystemName("other"))
    await mirror.create_events(user, [doomed, doomed, kept, other_system])

    missing = EventSource(system=_DUMMY, original_id="missing")
    await mirror.delete_events(user, [doomed.get_source(), missing])

    assert await _listed(ms_graph, user) == _sorted([kept, other_system])


async def test_update_events_overwrites_every_copy(
    mirror: MicrosoftCloudGroupware, ms_graph: MsGraph, user: User
) -> None:
    """Tests that an update overwrites every copy of an event and leaves alone
    a copy from another system with the same original ID. An update for an
    event with no copy is skipped."""

    event = _event(_T0, subject="old")
    other_system = _event(_T0, system=GroupwareSystemName("other"))
    await mirror.create_events(user, [event, event, other_system])

    updated = _event(_T0 + timedelta(hours=2), subject="new")
    missing = _event(_T0, original_id="missing")
    await mirror.update_events(user, [updated, missing])

    assert await _listed(ms_graph, user) == _sorted([updated, updated, other_system])


async def test_full_sync_to_microsoft_mirror(
    ms_graph: MsGraph,
    user: User,
    database: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Tests full syncs through `Core` with Microsoft as the mirror. The first
    creates the events, the next updates the changed one and deletes the one
    that is gone, while an event Microsoft owns is left alone."""

    directory = DummyDirectoryService()
    directory.group_ids["msync-dummy-microsoft_cloud"] = "group-1"
    directory.group_members["group-1"] = [user]
    core = Core()
    core.add_groupware(DummyGroupware(_DUMMY))
    core.add_groupware(MicrosoftCloudGroupware(ms_graph, database, settings, core))
    core.set_directory_service(directory)

    # Microsoft lists an event it owns with its own ID as the source
    owned_id = await ms_graph.create_event(
        user.id, _event(_T0).model_copy(update={"source": None})
    )
    owned = _event(_T0, original_id=owned_id, system=MICROSOFT_CLOUD)

    changed = _event(_T0, subject="old", original_id="changed")
    gone = _event(_T0, original_id="gone")
    await core.full_sync(_DUMMY, user, [changed, gone], _T0, _WINDOW_END)
    assert await _listed(ms_graph, user) == _sorted([owned, changed, gone])

    changed = changed.model_copy(update={"subject": "new"})
    await core.full_sync(_DUMMY, user, [changed], _T0, _WINDOW_END)
    assert await _listed(ms_graph, user) == _sorted([owned, changed])


async def test_mirror_round_trip(
    ms_graph: MsGraph,
    ms_user: User,
    database: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> None:
    """Tests create, get, update and delete of a borrowed event on the real
    Microsoft calendar, the way `Core` calls them during a full sync."""

    core = Core()
    core.set_directory_service(DummyDirectoryService())
    groupware = MicrosoftCloudGroupware(ms_graph, database, settings, core)
    t0 = datetime(2020, 1, 1, tzinfo=UTC)
    window_end = t0 + timedelta(days=1)
    event = _event(t0, subject="old", original_id=str(uuid4()))

    async def list_copies() -> list[CalendarEvent]:
        return [
            listed
            async for listed in groupware.get_events(ms_user, t0, window_end)
            if listed.source == event.source
        ]

    await groupware.create_events(ms_user, [event])
    try:
        assert await list_copies() == [event]

        updated = event.model_copy(update={"subject": "new"})
        await groupware.update_events(ms_user, [updated])
        assert await list_copies() == [updated]
    finally:
        await groupware.delete_events(ms_user, [event.get_source()])

    assert await list_copies() == []
