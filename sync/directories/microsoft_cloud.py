# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0

import asyncio
from datetime import datetime, timedelta

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sync.core import Core
from sync.directories.database import (
    acquire_refresh_job,
    commit_refresh_job,
    create_tables_if_not_exists,
    get_refresh_due_at,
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
    _groups_cache: list[Group] | None = None
    _members_cache: dict[str, list[User]] | None = None

    def __init__(
        self, client: MsGraph, database: async_sessionmaker[AsyncSession], core: Core
    ) -> None:
        self._client = client
        self._database = database
        self._core = core

    async def setup(self) -> None:
        await create_tables_if_not_exists(self._database)

    async def run(self) -> None:
        last_due_at: datetime | None = None
        while True:
            lock = await acquire_refresh_job(
                self._database, backoff=timedelta(seconds=5), timeout=timedelta(hours=1)
            )
            if lock is None:
                due_at = await get_refresh_due_at(self._database)
                if last_due_at is not None and due_at != last_due_at:
                    # a changed schedule means another worker is performing or
                    # has performed a refresh, so our caches may be stale
                    logger.debug("refresh scheduled by another worker, dropping caches")
                    self._invalidate_cache()
                last_due_at = due_at
                await asyncio.sleep(5)
                continue
            # we are performing the refresh ourselves, so any cached data will
            # be replaced during the refresh below
            last_due_at = None
            try:
                logger.info("refreshing user list")
                self._invalidate_cache()
                await self._core.update_user_list()
                await commit_refresh_job(
                    self._database, lock, period=timedelta(minutes=1)
                )
            except Exception:
                logger.exception("refresh job failed")
            finally:
                await release_refresh_job(self._database, lock)

    async def list_groups(self) -> list[Group]:
        if self._groups_cache is not None:
            return self._groups_cache
        res = [group async for group in self._client.list_groups(GROUP_PREFIX)]
        self._groups_cache = res
        return res

    async def list_group_members(self, group: Group) -> list[User]:
        if (
            self._members_cache is not None
            and (res := self._members_cache.get(group.name)) is not None
        ):
            return res

        group_id = await self._resolve_group_name_to_id(group.name)
        if group_id is None:
            raise GroupNotFoundError(group.name)

        res = [user async for user in self._client.list_group_members(group_id)]
        if self._members_cache is None:
            self._members_cache = {}
        self._members_cache[group.name] = res
        return res

    # FIXME: should probably share the cache itself, since there are potential
    #   race conditions where multiple workers have different versions of the
    #   cache. See this comment: https://git.magenta.dk/digitalsuveraenitet/m-sync/-/merge_requests/56#note_477352
    def _invalidate_cache(self) -> None:
        self._groups_cache = None
        self._members_cache = None

    async def _resolve_group_name_to_id(self, group_name: str) -> str | None:
        # by using the full group_name as the prefix filter, we should usually
        # get a single result, but it is possible that multiple results are
        # returned, so we also check for an exact match
        async for group in self._client.list_groups(prefix=group_name):
            if group.name.lower() == group_name.lower():
                return group.id
