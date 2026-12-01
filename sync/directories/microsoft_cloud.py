# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sync.core import Core
from sync.directories.database import (
    acquire_refresh_job,
    commit_refresh_job,
    create_tables_if_not_exists,
    release_refresh_job,
)

from ..model import Group, User
from ..ms_graph import MsGraph

logger = structlog.stdlib.get_logger()

# Only groups with this prefix are relevant to the sync, everything else is ignored.
GROUP_PREFIX = "msync-"


class GroupNotFoundError(Exception):
    pass


class MicrosoftCloudDirectory:
    _client: MsGraph
    _database: async_sessionmaker[AsyncSession]
    _core: Core

    def __init__(
        self, client: MsGraph, database: async_sessionmaker[AsyncSession], core: Core
    ) -> None:
        self._client = client
        self._database = database
        self._core = core

    async def setup(self) -> None:
        await create_tables_if_not_exists(self._database)

    async def run(self) -> None:
        while True:
            lock = await acquire_refresh_job(
                self._database, backoff=timedelta(seconds=5), timeout=timedelta(hours=1)
            )
            if lock is None:
                await asyncio.sleep(5)
                continue
            try:
                logger.info("refreshing user list")
                await self._core.update_user_list()
                await commit_refresh_job(
                    self._database, lock, period=timedelta(minutes=1)
                )
            except Exception:
                logger.exception("refresh job failed")
            finally:
                await release_refresh_job(self._database, lock)

    def list_groups(self) -> AsyncIterator[Group]:
        return self._client.list_groups(GROUP_PREFIX)

    async def list_group_members(self, group: Group) -> AsyncIterator[User]:
        group_id = await self._resolve_group_name_to_id(group.name)
        if group_id is None:
            raise GroupNotFoundError(group.name)

        async for user in self._client.list_group_members(group_id):
            yield user

    async def _resolve_group_name_to_id(self, group_name: str) -> str | None:
        # by using the full group_name as the prefix filter, we should usually
        # get a single result, but it is possible that multiple results are
        # returned, so we also check for an exact match
        async for group in self._client.list_groups(prefix=group_name):
            if group.name.lower() == group_name.lower():
                return group.id
