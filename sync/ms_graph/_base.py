# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0


from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import override

from ..model import CalendarEvent, EventSource, Group, User


@dataclass(frozen=True)
class DeltaLink:
    url: str

    @override
    def __str__(self) -> str:
        return self.url


class MsGraph(ABC):
    @abstractmethod
    def list_groups(self, prefix: str) -> AsyncIterator[Group]: ...

    @abstractmethod
    def list_group_members(self, group_id: str) -> AsyncIterator[User]: ...

    @abstractmethod
    async def create_event(
        self,
        user_id: str,
        event: CalendarEvent,
    ) -> str: ...

    @abstractmethod
    def list_calendar_events(
        self,
        user_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> AsyncIterator[tuple[str, CalendarEvent] | DeltaLink]: ...

    @abstractmethod
    async def delete_event(self, user_id: str, event_id: str) -> None:
        """Deletes an event. An event that is already gone is left alone."""

    @abstractmethod
    async def update_event(
        self,
        user_id: str,
        event_id: str,
        event: CalendarEvent,
    ) -> None:
        """Overwrites the contents of an event. Its source is left as it is.
        An event that is already gone is left alone."""

    @abstractmethod
    async def find_event_ids(self, user_id: str, source: EventSource) -> list[str]:
        """The Microsoft IDs of the user's events that were created as copies
        of the given source event. Usually one, but nothing stops a copy from
        being made twice."""
