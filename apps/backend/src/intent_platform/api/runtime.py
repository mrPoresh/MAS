from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any, Protocol, cast

from fastapi import FastAPI

from intent_platform.application.mongo_ingress_service import (
    ActiveUserLookup,
    IngressPersistence,
    MongoIngressApplicationService,
)
from intent_platform.storage.mongo_identity import MongoUserIdentityRepository
from intent_platform.storage.mongo_ingress import MongoIngressRepository

from .app import create_app
from .settings import AppSettings


class _SharedMongoDatabase(Protocol):
    def __getitem__(self, name: str) -> object: ...


class _SharedMongoClient(Protocol):
    def __getitem__(self, name: str) -> _SharedMongoDatabase: ...

    def close(self) -> None: ...


MongoClientFactory = Callable[..., _SharedMongoClient]


def create_runtime_app(
    *,
    settings: AppSettings | None = None,
    mongo_client_factory: MongoClientFactory | None = None,
) -> FastAPI:
    """Compose one shared Mongo client and close it through FastAPI lifespan."""

    active_settings = settings or AppSettings()
    factory = mongo_client_factory or _load_mongo_client_factory()
    client: _SharedMongoClient | None = None
    try:
        client = factory(active_settings.mongo_uri.get_secret_value(), tz_aware=True)
        database = client[active_settings.mongo_database]
    except Exception:
        if client is not None:
            client.close()
        raise RuntimeError("MongoDB runtime initialization failed") from None

    shared_client = client

    def identity_repository_factory(tenant_id: str) -> ActiveUserLookup:
        repository = MongoUserIdentityRepository(
            cast(Any, database["users"]),
            tenant_id=tenant_id,
        )
        return cast(ActiveUserLookup, repository)

    def ingress_repository_factory(tenant_id: str) -> IngressPersistence:
        repository = MongoIngressRepository(
            cast(Any, database),
            client=cast(Any, shared_client),
            tenant_id=tenant_id,
            owns_client=False,
        )
        return cast(IngressPersistence, repository)

    service = MongoIngressApplicationService(
        identity_repository_factory=identity_repository_factory,
        ingress_repository_factory=ingress_repository_factory,
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        del application
        try:
            yield
        finally:
            shared_client.close()

    try:
        return create_app(
            settings=active_settings,
            ingress_service=service,
            lifespan=lifespan,
        )
    except Exception:
        shared_client.close()
        raise


def _load_mongo_client_factory() -> MongoClientFactory:
    try:
        from pymongo import MongoClient
    except (ImportError, ModuleNotFoundError) as exc:
        raise RuntimeError(
            "PyMongo is required for the runtime API; install the 'mongo' extra"
        ) from exc
    return cast(MongoClientFactory, MongoClient)
