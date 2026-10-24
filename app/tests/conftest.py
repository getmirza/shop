import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Mapping

import httpx
import pytest
import pytest_asyncio
from beanie import init_beanie
from fastapi_mongo_base import models
from fastapi_mongo_base.utils import basic

from server.config import Settings
from server.server import app as fastapi_app


@pytest.fixture(scope="session", autouse=True)
def setup_debugpy() -> None:
    if os.getenv("DEBUGPY", "False").lower() in ("true", "1", "yes"):
        import debugpy  # ruff: ignore[debugger]

        debugpy.listen(("127.0.0.1", 3020))  # ruff: ignore[debugger]
        logging.info("Waiting for debugpy client")
        debugpy.wait_for_client()  # ruff: ignore[debugger]


def _patch_mongomock_aggregate_to_be_awaitable() -> None:
    """Make mongomock_motor's aggregate() awaitable, matching beanie 2.1+."""
    from mongomock_motor import AsyncMongoMockCollection

    if getattr(AsyncMongoMockCollection.aggregate, "_workspace_patched", False):
        return  # idempotent guard, in case this fixture re-runs

    original_aggregate = AsyncMongoMockCollection.aggregate

    async def aggregate(self: object, *args: object, **kwargs: object) -> object:  # ruff: ignore[unused-async]
        return original_aggregate(self, *args, **kwargs)

    aggregate._workspace_patched = True
    AsyncMongoMockCollection.aggregate = aggregate


def _real_mongo_uri() -> str | None:
    """A throwaway MongoDB to run the suite against instead of mongomock."""
    if os.getenv("SHOP_TEST_REAL_MONGO", "").lower() in {"1", "true", "yes"}:
        return os.getenv("MONGO_TEST_URI")
    return None


@pytest.fixture(scope="session")
def mongo_client() -> Generator[object]:
    real_uri = _real_mongo_uri()
    if real_uri:
        from pymongo import AsyncMongoClient

        yield AsyncMongoClient(real_uri)
        return
    from mongomock_motor import AsyncMongoMockClient

    _patch_mongomock_aggregate_to_be_awaitable()
    yield AsyncMongoMockClient()


# Async setup function to initialize the database with Beanie
async def init_db(mongo_client: object) -> None:
    if _real_mongo_uri():
        name = f"shop_test_{os.getpid()}"
        await mongo_client.drop_database(name)  # type: ignore[attr-defined]
        await init_beanie(
            database=mongo_client.get_database(name),  # type: ignore[attr-defined]
            document_models=basic.get_all_subclasses(models.BaseEntity),
        )
        return
    database = mongo_client.get_database("test_db")  # type: ignore

    original_list_collection_names = database.list_collection_names

    async def list_collection_names(
        session: object | None = None,
        comment: object | None = None,
        **kwargs: object,
    ) -> list[str]:
        """Compatibility wrapper for older mongomock_motor versions."""
        del comment  # mongomock_motor does not accept this kwarg
        filter_value = kwargs.pop("filter", None)
        filter_data = (
            {key: value for key, value in filter_value.items() if isinstance(key, str)}
            if isinstance(filter_value, Mapping)
            else None
        )
        kwargs.pop("authorizedCollections", None)
        kwargs.pop("nameOnly", None)
        call_kwargs: dict[str, object] = {}
        if session is not None:
            call_kwargs["session"] = session
        if filter_data is not None:
            call_kwargs["filter"] = filter_data
        return await original_list_collection_names(**call_kwargs)

    database.list_collection_names: Callable[..., Awaitable[list[str]]] = (
        list_collection_names
    )

    await init_beanie(
        database=database,  # type: ignore
        document_models=basic.get_all_subclasses(models.BaseEntity),
    )


@pytest_asyncio.fixture(scope="session", autouse=True)
async def db(mongo_client: object) -> AsyncGenerator[None]:
    Settings.config_logger()
    logging.info("Initializing database")
    await init_db(mongo_client)
    logging.info("Database initialized")
    yield
    logging.info("Cleaning up database")


@pytest_asyncio.fixture(scope="session")
async def client() -> AsyncGenerator[httpx.AsyncClient]:
    """Fixture to provide an AsyncClient for FastAPI app."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app),
        base_url=f"https://test.uln.me{Settings.base_path}",
    ) as ac:
        yield ac


@pytest_asyncio.fixture(scope="session")
async def authenticated_client(
    client: httpx.AsyncClient,
) -> AsyncGenerator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=fastapi_app),
        base_url=client.base_url,
        headers={"x-api-key": os.getenv("API_KEY")},
    ) as ac:
        yield ac
