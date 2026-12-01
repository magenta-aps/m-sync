# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import override
from uuid import uuid4

import structlog
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.routing import Mount

from sync.model import (
    MICROSOFT_CLOUD,
    CalendarEvent,
    EventSource,
    Group,
    GroupwareSystemName,
    User,
)
from sync.ms_graph import DeltaLink, MsGraph

logger = structlog.stdlib.get_logger()


class DummyDirectoryService:
    # map name -> id
    group_ids: dict[str, str]

    # map id -> members
    group_members: dict[str, list[User]]

    def __init__(self):
        self.group_ids = {}
        self.group_members = {}

    async def setup(self) -> None:
        logger.info("dummy directory service has nothing to set up")

    async def run(self) -> None:
        logger.info("dummy directory service has nothing to run")

    async def list_groups(self) -> AsyncIterator[Group]:
        for k, v in self.group_ids.items():
            yield Group(name=k, id=v)

    async def list_group_members(
        self,
        group: Group,
    ) -> AsyncIterator[User]:
        assert group.id is not None
        members = self.group_members[group.id]
        for member in members:
            yield member


@dataclass(frozen=True)
class DummyGroupware:
    name: GroupwareSystemName
    get_events_returns: dict[User, list[CalendarEvent]] = field(default_factory=dict)
    created_events: dict[User, list[CalendarEvent]] = field(default_factory=dict)
    deleted_events: dict[User, list[EventSource]] = field(default_factory=dict)
    updated_events: dict[User, list[CalendarEvent]] = field(default_factory=dict)

    async def setup(self) -> None:
        """There is nothing to set up for the dummy."""

    async def run(self) -> None:
        raise NotImplementedError

    def get_groupware_system_name(self) -> GroupwareSystemName:
        return self.name

    def get_webhooks_mount(self) -> Mount | None:
        raise NotImplementedError

    async def get_events(
        self,
        user: User,
        window_start: datetime,
        window_end: datetime,
    ) -> AsyncIterator[CalendarEvent]:
        events = self.get_events_returns.get(user)
        if events is None:
            return
        for event in events:
            # like a real connector querying its backing system, only yield
            # events that overlap the sync window
            start = event.interval.start_datetime()
            end = event.interval.end_datetime()
            if start < window_end and end > window_start:
                yield event

    async def update_user_list(self, users: set[User]) -> None:
        logger.info("received update user list", users=users)

    async def create_events(self, user: User, events: list[CalendarEvent]) -> None:
        if user not in self.created_events:
            self.created_events[user] = events
        else:
            self.created_events[user].extend(events)

    async def delete_events(self, user: User, events: list[EventSource]) -> None:
        if user not in self.deleted_events:
            self.deleted_events[user] = events
        else:
            self.deleted_events[user].extend(events)

    async def update_events(self, user: User, updates: list[CalendarEvent]) -> None:
        if user not in self.updated_events:
            self.updated_events[user] = updates
        else:
            self.updated_events[user].extend(updates)


class DummyMsGraph(MsGraph):
    """Fake implementation of MsGraph for testing purposes."""

    # map name -> id
    group_ids: dict[str, str]

    # map id -> members
    group_members: dict[str, list[User]]

    # map user_id -> calendar events, keyed by the ID Microsoft would assign
    calendar_events: dict[str, list[tuple[str, CalendarEvent]]]

    def __init__(self):
        self.group_ids = {}
        self.group_members = {}
        self.calendar_events = {}

    @override
    async def list_groups(self, prefix: str) -> AsyncIterator[Group]:
        for k, v in self.group_ids.items():
            if not k.lower().startswith(prefix.lower()):
                continue
            yield Group(name=k, id=v)

    @override
    async def list_group_members(
        self,
        group_id: str,
    ) -> AsyncIterator[User]:
        members = self.group_members[group_id]
        for member in members:
            yield member

    @override
    async def list_calendar_events(
        self,
        user_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> AsyncIterator[tuple[str, CalendarEvent] | DeltaLink]:
        for event_id, event in self.calendar_events.get(user_id, []):
            start = event.interval.start_datetime()
            end = event.interval.end_datetime()
            if start < window_end and end > window_start:
                yield (event_id, event)
        # since DeltaLink is used to signal the end of the listing, we have to
        # return a fake one
        yield DeltaLink("https://example.com/delta-1234")

    @override
    async def create_event(
        self,
        user_id: str,
        event: CalendarEvent,
    ) -> str:
        event_id = str(uuid4())
        if event.source is None:
            # like Microsoft, an event it owns is listed with its own ID
            source = EventSource(system=MICROSOFT_CLOUD, original_id=event_id)
            event = event.model_copy(update={"source": source})
        self.calendar_events.setdefault(user_id, []).append((event_id, event))
        return event_id

    @override
    async def delete_event(self, user_id: str, event_id: str) -> None:
        events = self.calendar_events.get(user_id, [])
        self.calendar_events[user_id] = [
            (id_, event) for id_, event in events if id_ != event_id
        ]

    @override
    async def update_event(
        self,
        user_id: str,
        event_id: str,
        event: CalendarEvent,
    ) -> None:
        events = self.calendar_events.get(user_id, [])
        for i, (id_, old_event) in enumerate(events):
            if id_ == event_id:
                # like Microsoft, the source of the event is kept as it is
                events[i] = (id_, event.model_copy(update={"source": old_event.source}))

    @override
    async def find_event_ids(self, user_id: str, source: EventSource) -> list[str]:
        return [
            id_
            for id_, event in self.calendar_events.get(user_id, [])
            # like Microsoft, an event it owns has no source to find
            if event.source == source and source.system != MICROSOFT_CLOUD
        ]


@asynccontextmanager
async def async_test_client(app: Starlette) -> AsyncGenerator[AsyncClient]:
    """Makes it possible to run a test client in an async test.

    This is normally not possible using a plain `starlette.testclient.TestClient`,
    see: https://starlette.dev/testclient/#asynchronous-tests
    """

    async with LifespanManager(app) as manager:
        transport = ASGITransport(app=manager.app)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            yield client
