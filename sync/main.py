# SPDX-FileCopyrightText: 2026 Magenta ApS <info@magenta.dk>
# SPDX-License-Identifier: MPL-2.0

import asyncio
from collections.abc import AsyncGenerator, Iterator, Sequence
from contextlib import asynccontextmanager
from typing import TypedDict

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.applications import Starlette
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Route

from sync.config import DirectoryServiceName, LogLevel, Settings, get_settings
from sync.directories.microsoft_cloud import MicrosoftCloudDirectory
from sync.groupware.microsoft_cloud.connector import MicrosoftCloudGroupware
from sync.groupware.nextcloud.client import RealNextcloudClient
from sync.groupware.nextcloud.connector import NextcloudGroupware

from .core import Core
from .database import check_database, make_database_engine, make_sessionmaker
from .ms_graph import RealMsGraph
from .protocols import DirectoryServiceConnector, GroupwareConnector

logger = structlog.stdlib.get_logger()


class AppState(TypedDict):
    """Type hints for the Starlette state dict."""

    db: AsyncEngine
    core: Core


Request = StarletteRequest[AppState]


def main() -> Starlette:
    """Construct the Starlette application based on configuration."""

    settings = get_settings()
    _configure_logging(settings.log_level)
    database_engine = make_database_engine(settings)
    core = Core()
    directory_service = _make_dir_service_connector(settings, database_engine, core)
    groupware = list(_make_groupware_connectors(settings, database_engine, core))
    core.set_directory_service(directory_service)
    core.add_groupware(*groupware)

    return make_app(settings, database_engine, core, directory_service, groupware)


def make_app(
    _settings: Settings,
    database_engine: AsyncEngine,
    core: Core,
    directory_service: DirectoryServiceConnector,
    groupware: Sequence[GroupwareConnector],
) -> Starlette:
    """Construct the Starlette web application. Components are injected as arguments
    to allow tests to pass in mocked implementations."""

    routes: list[BaseRoute] = []
    for connector in groupware:
        if mount := connector.get_webhooks_mount():
            routes.append(mount)
    routes.append(Route("/health", _health))
    routes.append(Route("/health/database", _database_health))

    return Starlette(
        routes=routes,
        lifespan=lambda app: _make_app_lifetime(
            app, core, directory_service, groupware, database_engine
        ),
    )


@asynccontextmanager
async def _make_app_lifetime(
    _app: Starlette,
    core: Core,
    directory_service: DirectoryServiceConnector,
    groupware: Sequence[GroupwareConnector],
    database_engine: AsyncEngine,
) -> AsyncGenerator[AppState]:
    for connector in groupware:
        await connector.setup()
    await directory_service.setup()
    try:
        async with asyncio.TaskGroup() as tg:
            tasks = [tg.create_task(connector.run()) for connector in groupware]
            tasks.append(tg.create_task(directory_service.run()))
            yield {"db": database_engine, "core": core}
            for task in tasks:
                _ = task.cancel()
    finally:
        _ = await database_engine.dispose()


def _configure_logging(log_level: LogLevel) -> None:
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(log_level.value)
    )


def _make_dir_service_connector(
    settings: Settings, database_engine: AsyncEngine, core: Core
) -> DirectoryServiceConnector:
    match settings.directory_service:
        case DirectoryServiceName.DUMMY:
            raise NotImplementedError
        case DirectoryServiceName.MICROSOFT_CLOUD:
            sessionmaker = make_sessionmaker(database_engine)
            return MicrosoftCloudDirectory(RealMsGraph(settings), sessionmaker, core)


def _make_groupware_connectors(
    settings: Settings, database_engine: AsyncEngine, core: Core
) -> Iterator[GroupwareConnector]:
    if settings.microsoft_cloud is not None:
        client = RealMsGraph(settings)
        sessionmaker = make_sessionmaker(database_engine)
        yield MicrosoftCloudGroupware(client, sessionmaker, settings, core)
    if settings.nextcloud is not None:
        nextcloud_client = RealNextcloudClient(settings.nextcloud)
        yield NextcloudGroupware(nextcloud_client, settings.nextcloud)


async def _health(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


async def _database_health(request: Request) -> JSONResponse:
    db = request.state["db"]
    try:
        await check_database(db)
    except Exception:
        logger.warning("database health check failed", exc_info=True)
        return JSONResponse({"status": "unavailable"}, status_code=503)
    return JSONResponse({"status": "ok"})
