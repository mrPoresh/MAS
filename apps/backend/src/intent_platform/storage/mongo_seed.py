from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, cast

from pydantic import BaseModel

from intent_platform.storage.business_codec import business_document_payload
from intent_platform.storage.business_models import (
    BonusRecord,
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    PayoutRecord,
    PromotionRecord,
)
from intent_platform.storage.fixtures import (
    BusinessSeedCatalog,
    deterministic_business_seed,
)
from intent_platform.storage.identity import UserRecord, user_document_payload

DEFAULT_MONGO_URI = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
DEFAULT_MONGO_DATABASE = "intent_platform"


class MongoSeedDriverUnavailable(RuntimeError):
    """The optional Mongo provider is not installed."""

    def __init__(self) -> None:
        super().__init__(
            "PyMongo is required to seed MongoDB; install the project with the 'mongo' extra"
        )


class _Collection(Protocol):
    def replace_one(
        self,
        selector: Mapping[str, object],
        replacement: Mapping[str, object],
        *,
        upsert: bool,
        session: object | None,
    ) -> object: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class _Session(Protocol):
    def __enter__(self) -> _Session: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> bool | None: ...

    def start_transaction(self) -> AbstractContextManager[object]: ...


class _Client(Protocol):
    def __getitem__(self, name: str) -> _Database: ...

    def start_session(self) -> _Session: ...

    def close(self) -> None: ...


_ClientFactory = Callable[..., _Client]


@dataclass(frozen=True, slots=True)
class CollectionSeedSummary:
    collection: str
    documents: int


@dataclass(frozen=True, slots=True)
class MongoSeedSummary:
    database: str
    tenants: int
    collections: tuple[CollectionSeedSummary, ...]
    catalog_fingerprint: str

    @property
    def documents(self) -> int:
        return sum(item.documents for item in self.collections)

    def render(self) -> str:
        counts = ", ".join(f"{item.collection}={item.documents}" for item in self.collections)
        return (
            "Mongo seed complete: "
            f"database={self.database} tenants={self.tenants} "
            f"documents={self.documents} fingerprint={self.catalog_fingerprint}; "
            f"{counts}"
        )


@dataclass(frozen=True, slots=True)
class _CollectionPlan:
    collection: str
    seed_attribute: str
    identity_field: str


_COLLECTION_PLANS = (
    _CollectionPlan("users", "users", "user_id"),
    _CollectionPlan("promotions", "promotions", "promotion_id"),
    _CollectionPlan("bonuses", "bonuses", "bonus_id"),
    _CollectionPlan("payouts", "payouts", "payout_id"),
    _CollectionPlan("document_statuses", "documents", "document_id"),
    _CollectionPlan("conversations", "conversations", "conversation_id"),
    _CollectionPlan("messages", "messages", "message_id"),
)
_BUSINESS_RECORD_TYPES = (
    BonusRecord,
    PromotionRecord,
    PayoutRecord,
    DocumentRecord,
    ConversationRecord,
    BusinessMessageRecord,
)


def seed_business_catalog(
    mongo_database: _Database,
    *,
    database_name: str = DEFAULT_MONGO_DATABASE,
    catalog: BusinessSeedCatalog | None = None,
    session: object | None = None,
) -> MongoSeedSummary:
    """Replace every deterministic fixture by its tenant-scoped natural key."""

    if not database_name.strip():
        raise ValueError("database_name must be a non-empty string")
    active_catalog = catalog or deterministic_business_seed()
    summaries: list[CollectionSeedSummary] = []

    for plan in _COLLECTION_PLANS:
        collection = mongo_database[plan.collection]
        document_count = 0
        for tenant in active_catalog.tenants:
            records = cast(tuple[BaseModel, ...], getattr(tenant, plan.seed_attribute))
            for record in records:
                identity = record_field(record, plan.identity_field)
                tenant_id = record_field(record, "tenant_id")
                selector = {
                    "tenant_id": tenant_id,
                    plan.identity_field: identity,
                }
                replacement = _record_document(
                    record,
                    identity_field=plan.identity_field,
                    identity=identity,
                    tenant_id=tenant_id,
                    is_user=plan.collection == "users",
                )
                collection.replace_one(
                    selector,
                    replacement,
                    upsert=True,
                    session=session,
                )
                document_count += 1
        summaries.append(CollectionSeedSummary(plan.collection, document_count))

    return MongoSeedSummary(
        database=database_name,
        tenants=len(active_catalog.tenants),
        collections=tuple(summaries),
        catalog_fingerprint=active_catalog.canonical_fingerprint(),
    )


def seed_mongo(
    *,
    uri: str = DEFAULT_MONGO_URI,
    database_name: str = DEFAULT_MONGO_DATABASE,
    catalog: BusinessSeedCatalog | None = None,
    client_factory: _ClientFactory | None = None,
) -> MongoSeedSummary:
    """Seed the complete catalog atomically in exactly one Mongo transaction."""

    if not uri.strip():
        raise ValueError("uri must be a non-empty string")
    if not database_name.strip():
        raise ValueError("database_name must be a non-empty string")

    factory = client_factory or _load_client_factory()
    client = factory(uri, tz_aware=True)
    try:
        with client.start_session() as session, session.start_transaction():
            return seed_business_catalog(
                client[database_name],
                database_name=database_name,
                catalog=catalog,
                session=session,
            )
    finally:
        client.close()


def record_field(record: BaseModel, field_name: str) -> str:
    value = getattr(record, field_name, None)
    if not isinstance(value, str) or not value:
        raise ValueError(f"seed record requires a non-empty {field_name}")
    return value


def _record_document(
    record: BaseModel,
    *,
    identity_field: str,
    identity: str,
    tenant_id: str,
    is_user: bool,
) -> dict[str, object]:
    if is_user:
        if not isinstance(record, UserRecord):
            raise TypeError("users seed collection requires UserRecord values")
        payload = user_document_payload(record)
    else:
        if not isinstance(record, _BUSINESS_RECORD_TYPES):
            raise TypeError("business seed collection requires a supported business record")
        payload = business_document_payload(record)
    encoded = _mongo_value(payload)
    if not isinstance(encoded, dict):
        raise TypeError("seed record must encode to a Mongo document")
    encoded["_id"] = {"tenant_id": tenant_id, identity_field: identity}
    return encoded


def _mongo_value(value: object) -> object:
    if isinstance(value, Decimal):
        return _decimal128(value)
    if isinstance(value, Mapping):
        document: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("Mongo document keys must be strings")
            document[key] = _mongo_value(item)
        return document
    if isinstance(value, (tuple, list)):
        return [_mongo_value(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool, datetime)):
        return value
    raise TypeError(f"unsupported Mongo seed value: {type(value).__name__}")


def _decimal128(value: Decimal) -> object:
    try:
        from bson.decimal128 import Decimal128
    except (ImportError, ModuleNotFoundError) as exc:
        raise MongoSeedDriverUnavailable() from exc
    return Decimal128(value)


def _load_client_factory() -> _ClientFactory:
    try:
        from pymongo import MongoClient
    except (ImportError, ModuleNotFoundError) as exc:
        raise MongoSeedDriverUnavailable() from exc
    return cast(_ClientFactory, MongoClient)


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Seed deterministic Phase 1 Mongo data.")
    parser.add_argument(
        "--uri",
        default=os.environ.get("MAS_MONGO_URI", DEFAULT_MONGO_URI),
        help="MongoDB URI (default: MAS_MONGO_URI or local replica on port 27018)",
    )
    parser.add_argument(
        "--database",
        default=os.environ.get("MAS_MONGO_DATABASE", DEFAULT_MONGO_DATABASE),
        help="MongoDB database (default: MAS_MONGO_DATABASE or intent_platform)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _argument_parser().parse_args(argv)
    summary = seed_mongo(uri=arguments.uri, database_name=arguments.database)
    print(summary.render())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
