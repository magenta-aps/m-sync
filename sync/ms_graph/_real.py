# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0

"""Utilities for talking with Microsoft Cloud Services"""

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Protocol, Self, override

import structlog
from azure.identity.aio import ClientSecretCredential
from kiota_abstractions.base_request_configuration import RequestConfiguration
from msgraph.generated.groups.groups_request_builder import (  # pyright: ignore[reportMissingTypeStubs]
    GroupsRequestBuilder,
)
from msgraph.generated.models.event import (  # pyright: ignore[reportMissingTypeStubs]
    Event as _GraphEvent,
)
from msgraph.generated.models.free_busy_status import (  # pyright: ignore[reportMissingTypeStubs]
    FreeBusyStatus as _GraphFreeBusyStatus,
)
from msgraph.generated.models.sensitivity import (  # pyright: ignore[reportMissingTypeStubs]
    Sensitivity as _GraphSensitivity,
)
from msgraph.generated.models.single_value_legacy_extended_property import (  # pyright: ignore[reportMissingTypeStubs]
    SingleValueLegacyExtendedProperty,
)
from msgraph.generated.users.item.calendar_view.delta.delta_request_builder import (  # pyright: ignore[reportMissingTypeStubs]
    DeltaRequestBuilder as _CalendarDeltaRequestBuilder,
)
from msgraph.graph_service_client import GraphServiceClient

from sync.ms_graph.time import (
    GraphInterval,
    graph_interval_to_interval,
    interval_to_graph_interval,
)

from ..config import Settings
from ..model import (
    MICROSOFT_CLOUD,
    CalendarEvent,
    EventSource,
    FreeBusyStatus,
    Group,
    GroupwareSystemName,
    User,
)
from ._base import DeltaLink, MsGraph

_PROPERTY_SET = "{0d426e9f-98c4-428e-a9da-c2de0ec9aeba}"
"""Names our own set of extended properties. It must not change, or the copies
already made could no longer be found."""

_SOURCE_PROPERTY_ID = f"String {_PROPERTY_SET} Name msyncSource"
"""A named extended property that holds the source of a borrowed event, as
written by `_format_source`."""


logger = structlog.stdlib.get_logger()


class MsGraphMisbehavingError(Exception):
    pass


class _Page[T](Protocol):
    """One page of a paginated query response."""

    @property
    def value(self) -> Sequence[T] | None: ...

    @property
    def odata_next_link(self) -> str | None: ...


class PaginatedRequestBuilder[T, Q](Protocol):
    async def get(
        self, request_configuration: RequestConfiguration[Q] | None = None
    ) -> _Page[T] | None: ...

    def with_url(self, raw_url: str) -> Self: ...


async def paginate[T, Q](
    builder: PaginatedRequestBuilder[T, Q],
    request_configuration: RequestConfiguration[Q] | None = None,
) -> AsyncIterator[T | DeltaLink]:
    """Helper to traverse paginated queries.

    It yields a sequence of values, and may optionally yield a single final
    DeltaLink object, which can be used for change tracking on queries that
    support it."""

    while True:
        response = await builder.get(request_configuration)
        if response is None:
            return
        for value in response.value or []:
            yield value
        next_link = response.odata_next_link
        if next_link is None:
            # not all page types returned by Microsoft's SDK have this property,
            # so we check for it dynamically
            delta_link: str | None = getattr(response, "odata_delta_link", None)

            if delta_link is not None:
                yield DeltaLink(delta_link)
            return
        builder = builder.with_url(next_link)


class RealMsGraph(MsGraph):
    _sdk_client: GraphServiceClient

    def __init__(self, settings: Settings) -> None:
        """Connects and authenticates to Microsoft Cloud through its Graph API, returning
        a client object you can make queries through. This object automatically refreshes
        the connections and auth tokens."""

        assert settings.microsoft_cloud is not None, (
            "missing Microsoft Cloud configuration"
        )
        credentials = ClientSecretCredential(
            tenant_id=settings.microsoft_cloud.tenant_id,
            client_id=settings.microsoft_cloud.client_id,
            client_secret=settings.microsoft_cloud.client_secret.get_secret_value(),
        )
        self._sdk_client = GraphServiceClient(credentials)

    @override
    async def list_groups(self, prefix: str) -> AsyncIterator[Group]:
        escaped_prefix = prefix.replace("'", "''")
        query_params = GroupsRequestBuilder.GroupsRequestBuilderGetQueryParameters(
            filter=f"startsWith(displayName, '{escaped_prefix}')"
        )
        config = RequestConfiguration(query_parameters=query_params)
        groups = (
            group
            async for group in paginate(self._sdk_client.groups, config)
            if not isinstance(group, DeltaLink)
            if group.display_name is not None
        )
        async for group in groups:
            name = group.display_name
            assert name is not None
            name = name.lower()
            if not name.startswith(prefix):
                continue
            yield Group(name=name, id=group.id)

    @override
    async def list_group_members(self, group_id: str) -> AsyncIterator[User]:
        builder = self._sdk_client.groups.by_group_id(group_id).members
        members = (
            member
            async for member in paginate(builder)
            if not isinstance(member, DeltaLink)
        )
        async for member in members:
            display_name = getattr(member, "display_name", None)
            mail = getattr(member, "mail", None)
            assert member.id is not None
            if not isinstance(display_name, str):
                logger.warning("user does not have a display name", id=member.id)
                display_name = None
            yield User(
                name=display_name,
                id=member.id,
                mail=mail if isinstance(mail, str) else None,
            )

    @override
    async def list_calendar_events(
        self,
        user_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> AsyncIterator[tuple[str, CalendarEvent] | DeltaLink]:
        """Lists calendar events in the given time window, as
        (Microsoft event ID, event) pairs.

        For events owned by Microsoft, the Microsoft event ID is also the
        original ID that other systems use to refer to the event, see
        `CalendarEvent.source`."""

        assert window_start.tzinfo is not None, "window_start is missing a timezone"
        assert window_end.tzinfo is not None, "window_end is missing a timezone"

        # counterintuitively, the delta endpoint is used for full-sync, because
        # it returns the entire history if you don't pass a delta_link
        builder = self._sdk_client.users.by_user_id(user_id).calendar_view.delta
        request_configuration = RequestConfiguration(
            query_parameters=_CalendarDeltaRequestBuilder.DeltaRequestBuilderGetQueryParameters(
                start_date_time=window_start.isoformat(),
                end_date_time=window_end.isoformat(),
                # XXX: Graph rejects expanding extended properties without a
                #   filter specifying which property to expand.
                expand=[
                    f"singleValueExtendedProperties($filter=id eq '{_SOURCE_PROPERTY_ID}')"
                ],
            )
        )

        async for event in paginate(builder, request_configuration):
            if isinstance(event, DeltaLink):
                # the DeltaLink is always the final element in the iterator
                yield event
                return

            if event.id is None:
                logger.error("graph event with no ID", user_id=user_id)
                continue

            if (graph_interval := _extract_event_interval(event)) is None:
                continue
            interval = graph_interval_to_interval(graph_interval)

            # an event with no source property is owned by Microsoft itself, so
            # the ID Microsoft assigned to the event serves as the original ID
            # for other systems
            source = _extract_event_source(event) or EventSource(
                system=MICROSOFT_CLOUD, original_id=event.id
            )

            if event.show_as is not None:
                free_busy = _graph_free_busy_to_msync_free_busy(event.show_as)
            else:
                logger.warning("graph event with no free/busy infromation")
                free_busy = FreeBusyStatus.UNKNOWN

            # TODO: we do not yet handle recurring events, We should ideally
            #   transform recurring events into a series of calendar events,
            #   but perhaps it should be Core's responsibility?
            yield (
                event.id,
                CalendarEvent(
                    source=source,
                    interval=interval,
                    # only the subject of a normal event leaves Microsoft. The
                    # subject of a private, personal or confidential event
                    # stays there. So does the subject of an event without a
                    # sensitivity
                    subject=(
                        event.subject
                        if event.sensitivity is _GraphSensitivity.Normal
                        else None
                    ),
                    free_busy_status=free_busy,
                ),
            )

    @override
    async def create_event(
        self,
        user_id: str,
        event: CalendarEvent,
    ) -> str:
        """Creates an event on the user's calendar.

        If the event's `source` field is set, it will be added to the Microsoft
        calendar in an extended property. This lets you distinguish between an event
        owned by Microsoft and one that is borrowed."""

        interval = interval_to_graph_interval(event.interval)
        graph_event = _GraphEvent(
            subject=event.subject,
            is_all_day=interval.is_all_day,
            show_as=_msync_free_busy_to_graph_free_busy(event.free_busy_status),
            start=interval.start,
            end=interval.end,
            single_value_extended_properties=[
                SingleValueLegacyExtendedProperty(
                    id=_SOURCE_PROPERTY_ID, value=_format_source(event.source)
                ),
            ]
            if event.source is not None
            else None,
        )
        event_handle = await self._sdk_client.users.by_user_id(user_id).events.post(
            graph_event
        )

        # these edge cases should never happen in practice
        if event_handle is None:
            raise MsGraphMisbehavingError("graph did not return an event handle")
        if event_handle.id is None:
            raise MsGraphMisbehavingError(
                "graph returned an event handle, but the ID is None"
            )

        return event_handle.id

    @override
    async def delete_event(self, user_id: str, event_id: str) -> None:
        await (
            self._sdk_client.users.by_user_id(user_id)
            .events.by_event_id(event_id)
            .delete()
        )


def _format_source(source: EventSource) -> str:
    # a system name is only letters, digits and underscores, as in the names of
    # the sync groups, so the two parts can always be told apart
    return f"{source.system}:{source.original_id}"


def _msync_free_busy_to_graph_free_busy(status: FreeBusyStatus) -> _GraphFreeBusyStatus:
    match status:
        case FreeBusyStatus.FREE:
            return _GraphFreeBusyStatus.Free
        case FreeBusyStatus.BUSY:
            return _GraphFreeBusyStatus.Busy
        case FreeBusyStatus.TENTATIVE:
            return _GraphFreeBusyStatus.Tentative
        case FreeBusyStatus.UNKNOWN:
            return _GraphFreeBusyStatus.Unknown


def _graph_free_busy_to_msync_free_busy(status: _GraphFreeBusyStatus) -> FreeBusyStatus:
    match status:
        case (
            _GraphFreeBusyStatus.Busy
            | _GraphFreeBusyStatus.Oof
            | _GraphFreeBusyStatus.WorkingElsewhere
        ):
            return FreeBusyStatus.BUSY
        case _GraphFreeBusyStatus.Tentative:
            return FreeBusyStatus.TENTATIVE
        case _GraphFreeBusyStatus.Free:
            return FreeBusyStatus.FREE
        case _GraphFreeBusyStatus.Unknown:
            return FreeBusyStatus.UNKNOWN


def _extract_event_interval(event: _GraphEvent) -> GraphInterval | None:
    if (start := event.start) is None:
        logger.error("graph event with no start time")
        return None
    if (end := event.end) is None:
        logger.error("graph event with no end time")
        return None
    return GraphInterval(
        start, end, event.is_all_day if event.is_all_day is not None else False
    )


def _extract_event_source(event: _GraphEvent) -> EventSource | None:
    """The original source of an event, if the event has one."""

    value = next(
        (
            prop.value
            for prop in event.single_value_extended_properties or []
            if prop.id == _SOURCE_PROPERTY_ID
        ),
        None,
    )
    if value is None:
        return None
    system, original_id = value.split(":", 1)
    return EventSource(system=GroupwareSystemName(system), original_id=original_id)
