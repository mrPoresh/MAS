from __future__ import annotations

import os
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
from typing import Never
from unittest.mock import patch

from fastapi.testclient import TestClient
from intent_platform.api.runtime import create_runtime_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.ingress import (
    IngressConflictError,
    IngressDisposition,
    IngressRejectedError,
    IngressUnavailableError,
)
from intent_platform.application.mongo_ingress_service import (
    MongoIngressApplicationService,
)
from intent_platform.domain.context import InboundEnvelope
from intent_platform.observability import get_flow_recorder
from intent_platform.storage.errors import (
    DuplicateUserEmail,
    IdentityRepositoryError,
    InactiveUser,
    MongoDriverUnavailable,
    RepositoryContractError,
    UserNotFound,
)
from intent_platform.storage.identity import UserRecord
from intent_platform.storage.ingress_models import (
    ConversationBindingConflict,
    InboundPersistRequest,
    IngressConcurrencyError,
    IngressIdempotencyConflict,
    IngressPersistenceError,
    IngressPersistResult,
    IngressReceiptRecord,
    MalformedIngressStorage,
    MongoTransactionRequired,
    TrustedIdentityPin,
    fingerprint_trusted_email,
)
from pydantic import SecretStr

NOW = datetime(2026, 8, 17, 15, 0, tzinfo=UTC)
TOKEN = "runtime-test-token"


def _user(*, tenant_id: str = "tenant-a") -> UserRecord:
    return UserRecord(
        tenant_id=tenant_id,
        user_id="user-1",
        email="trusted@example.test",
        country="PL",
        roles=("vip",),
        turnover=Decimal("100.00"),
        total_deposit=Decimal("25.00"),
        revision=2,
        created_at=NOW,
        updated_at=NOW,
    )


def _envelope(
    *,
    trusted_email: str | None = "trusted@example.test",
    source_language: str = "pl-PL",
    conversation_key: str = "external-conversation-1",
    message_text: str = "Kiedy otrzymam wypłatę?",
    idempotency_key: str = "idempotency-1",
) -> InboundEnvelope:
    return InboundEnvelope(
        tenant_id="tenant-a",
        source="local-api",
        source_language=source_language,
        source_event_id="event-1",
        conversation_key=conversation_key,
        trusted_lookup_email=trusted_email,
        message_text=message_text,
        received_at=NOW,
        idempotency_key=idempotency_key,
    )


def _persist_result(*, replayed: bool = False) -> IngressPersistResult:
    return IngressPersistResult(
        tenant_id="tenant-a",
        receipt_id="receipt-stable",
        conversation_id="conversation-stable",
        message_id="message-stable",
        assembly_event_id="assembly-event-stable",
        conversation_revision=1,
        message_sequence=1,
        replayed=replayed,
    )


def _receipt() -> IngressReceiptRecord:
    envelope = _envelope()
    identity = TrustedIdentityPin.from_trusted_email(
        user_id="user-1",
        email="trusted@example.test",
    )
    request = InboundPersistRequest(
        source=envelope.source,
        source_event_id=envelope.source_event_id,
        conversation_key=envelope.conversation_key,
        identity=identity,
        source_language=envelope.source_language,
        message_text=envelope.message_text,
        received_at=envelope.received_at,
        idempotency_key=envelope.idempotency_key,
    )
    return IngressReceiptRecord(
        tenant_id="tenant-a",
        receipt_id="receipt-stable",
        source=envelope.source,
        source_event_id=envelope.source_event_id,
        idempotency_key=envelope.idempotency_key,
        request_fingerprint=request.idempotency_fingerprint(),
        conversation_id="conversation-stable",
        message_id="message-stable",
        assembly_event_id="assembly-event-stable",
        conversation_revision=1,
        message_sequence=1,
        identity=identity,
        received_at=NOW,
        persisted_at=NOW,
    )


class _IdentityRepository:
    def __init__(
        self,
        *,
        tenant_id: str,
        user: UserRecord | None = None,
        error: Exception | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self.user = user or _user(tenant_id=tenant_id)
        self.error = error
        self.lookups: list[str] = []

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def get_active_by_email(self, email: str) -> UserRecord:
        self.lookups.append(email)
        if self.error is not None:
            raise self.error
        return self.user


class _IngressRepository:
    def __init__(
        self,
        *,
        tenant_id: str,
        receipt: IngressReceiptRecord | None = None,
        result: IngressPersistResult | None = None,
        error: Exception | None = None,
        observer: Callable[[InboundPersistRequest], None] | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self.receipt = receipt
        self.result = result or _persist_result()
        self.error = error
        self.observer = observer
        self.receipt_lookups: list[tuple[object, object]] = []
        self.requests: list[InboundPersistRequest] = []

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def get_receipt(
        self,
        *,
        source: object,
        source_event_id: object,
    ) -> IngressReceiptRecord | None:
        self.receipt_lookups.append((source, source_event_id))
        return self.receipt

    def persist(self, request: InboundPersistRequest) -> IngressPersistResult:
        self.requests.append(request)
        if self.observer is not None:
            self.observer(request)
        if self.error is not None:
            raise self.error
        return self.result


def _service(
    identity_repository: _IdentityRepository,
    ingress_repository: _IngressRepository,
) -> MongoIngressApplicationService:
    return MongoIngressApplicationService(
        identity_repository_factory=lambda tenant_id: _scoped_identity(
            identity_repository,
            tenant_id,
        ),
        ingress_repository_factory=lambda tenant_id: _scoped_ingress(
            ingress_repository,
            tenant_id,
        ),
    )


def _scoped_identity(
    repository: _IdentityRepository,
    requested_tenant_id: str,
) -> _IdentityRepository:
    if requested_tenant_id != "tenant-a":
        raise AssertionError("unexpected identity tenant")
    return repository


def _scoped_ingress(
    repository: _IngressRepository,
    requested_tenant_id: str,
) -> _IngressRepository:
    if requested_tenant_id != "tenant-a":
        raise AssertionError("unexpected ingress tenant")
    return repository


class MongoIngressApplicationServiceTests(unittest.TestCase):
    def test_accept_resolves_identity_and_builds_pii_safe_persist_request(self) -> None:
        identity_repository = _IdentityRepository(tenant_id="tenant-a")
        ingress_repository = _IngressRepository(tenant_id="tenant-a")

        result = _service(identity_repository, ingress_repository).accept(_envelope())

        self.assertEqual(IngressDisposition.ACCEPTED, result.disposition)
        self.assertEqual("receipt-stable", result.receipt_id)
        self.assertEqual(["trusted@example.test"], identity_repository.lookups)
        self.assertEqual(1, len(ingress_repository.requests))
        request = ingress_repository.requests[0]
        self.assertEqual("local-api", request.source)
        self.assertEqual("pl-PL", request.source_language)
        self.assertEqual("event-1", request.source_event_id)
        self.assertEqual("external-conversation-1", request.conversation_key)
        self.assertEqual("user-1", request.identity.user_id)
        self.assertEqual(
            fingerprint_trusted_email("trusted@example.test"),
            request.identity.email_fingerprint,
        )
        self.assertNotIn("trusted@example.test", request.model_dump_json())

    def test_replayed_persist_result_returns_exact_stable_identifiers(self) -> None:
        identity_repository = _IdentityRepository(
            tenant_id="tenant-a",
            error=InactiveUser("tenant-a", "user-1"),
        )
        ingress_repository = _IngressRepository(
            tenant_id="tenant-a",
            receipt=_receipt(),
            result=_persist_result(replayed=True),
        )

        result = _service(identity_repository, ingress_repository).accept(_envelope())

        self.assertEqual(IngressDisposition.DEDUPLICATED, result.disposition)
        self.assertEqual("receipt-stable", result.receipt_id)
        self.assertEqual("message-stable", result.message_id)
        self.assertEqual("conversation-stable", result.conversation_id)
        self.assertEqual([], identity_repository.lookups)
        self.assertEqual(_receipt().identity, ingress_repository.requests[0].identity)

    def test_exact_replay_survives_inactive_or_missing_mutable_identity(self) -> None:
        failures = (
            InactiveUser("tenant-a", "user-1"),
            UserNotFound("tenant-a", "email", "trusted@example.test"),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                identity_repository = _IdentityRepository(
                    tenant_id="tenant-a",
                    error=failure,
                )
                ingress_repository = _IngressRepository(
                    tenant_id="tenant-a",
                    receipt=_receipt(),
                    result=_persist_result(replayed=True),
                )

                result = _service(identity_repository, ingress_repository).accept(_envelope())

                self.assertEqual(IngressDisposition.DEDUPLICATED, result.disposition)
                self.assertEqual("receipt-stable", result.receipt_id)
                self.assertEqual("message-stable", result.message_id)
                self.assertEqual("conversation-stable", result.conversation_id)
                self.assertEqual([], identity_repository.lookups)
                self.assertEqual(1, len(ingress_repository.requests))

    def test_changed_replay_semantics_cannot_reuse_stored_identity(self) -> None:
        changed_envelopes = (
            _envelope(trusted_email="attacker@example.test"),
            _envelope(message_text="changed body"),
            _envelope(idempotency_key="idempotency-changed"),
            _envelope(source_language="de-DE"),
            _envelope(conversation_key="another-conversation"),
        )
        for envelope in changed_envelopes:
            with self.subTest(envelope=envelope):
                identity_repository = _IdentityRepository(tenant_id="tenant-a")
                ingress_repository = _IngressRepository(
                    tenant_id="tenant-a",
                    receipt=_receipt(),
                    result=_persist_result(replayed=True),
                )

                with self.assertRaises(IngressConflictError):
                    _service(identity_repository, ingress_repository).accept(envelope)

                self.assertEqual([], identity_repository.lookups)
                self.assertEqual([], ingress_repository.requests)

    def test_missing_trusted_email_is_rejected_before_repository_creation(self) -> None:
        factory_calls: list[str] = []

        def unexpected_factory(tenant_id: str) -> Never:
            factory_calls.append(tenant_id)
            raise AssertionError("repository factory must not be called")

        service = MongoIngressApplicationService(
            identity_repository_factory=unexpected_factory,
            ingress_repository_factory=unexpected_factory,
        )

        with self.assertRaises(IngressRejectedError):
            service.accept(_envelope(trusted_email=None))
        self.assertEqual([], factory_calls)

    def test_identity_failures_map_to_safe_application_errors(self) -> None:
        cases = (
            (
                UserNotFound("tenant-a", "email", "trusted@example.test"),
                IngressRejectedError,
            ),
            (InactiveUser("tenant-a", "user-1"), IngressRejectedError),
            (
                DuplicateUserEmail("tenant-a", "trusted@example.test"),
                IngressConflictError,
            ),
            (RepositoryContractError("corrupt user document"), IngressUnavailableError),
            (MongoDriverUnavailable(), IngressUnavailableError),
        )
        for failure, expected_error in cases:
            with self.subTest(failure=type(failure).__name__):
                identity_repository = _IdentityRepository(
                    tenant_id="tenant-a",
                    error=failure,
                )
                ingress_repository = _IngressRepository(tenant_id="tenant-a")
                with self.assertRaises(expected_error):
                    _service(identity_repository, ingress_repository).accept(_envelope())
                self.assertEqual([], ingress_repository.requests)

    def test_persistence_and_provider_failures_map_fail_closed(self) -> None:
        cases = (
            (IngressIdempotencyConflict("tenant-a"), IngressConflictError),
            (
                ConversationBindingConflict(
                    "tenant-a",
                    "local-api",
                    "external-conversation-1",
                ),
                IngressConflictError,
            ),
            (
                IngressConcurrencyError("tenant-a", "conversation-stable"),
                IngressConflictError,
            ),
            (MongoTransactionRequired(), IngressUnavailableError),
            (MalformedIngressStorage("corrupt receipt"), IngressUnavailableError),
            (IngressPersistenceError("provider detail"), IngressUnavailableError),
            (
                IdentityRepositoryError("ingress provider is unavailable"),
                IngressUnavailableError,
            ),
        )
        for failure, expected_error in cases:
            with self.subTest(failure=type(failure).__name__):
                identity_repository = _IdentityRepository(tenant_id="tenant-a")
                ingress_repository = _IngressRepository(
                    tenant_id="tenant-a",
                    error=failure,
                )
                with self.assertRaises(expected_error):
                    _service(identity_repository, ingress_repository).accept(_envelope())

    def test_repository_scope_mismatch_is_a_conflict(self) -> None:
        identity_repository = _IdentityRepository(tenant_id="tenant-b")
        ingress_repository = _IngressRepository(tenant_id="tenant-a")

        with self.assertRaises(IngressConflictError):
            _service(identity_repository, ingress_repository).accept(_envelope())

    def test_preflight_receipt_cannot_cross_tenant_scope(self) -> None:
        identity_repository = _IdentityRepository(tenant_id="tenant-a")
        cross_tenant_receipt = _receipt().model_copy(
            update={"tenant_id": "tenant-b"},
        )
        ingress_repository = _IngressRepository(
            tenant_id="tenant-a",
            receipt=cross_tenant_receipt,
            result=_persist_result(replayed=True),
        )

        with self.assertRaises(IngressConflictError):
            _service(identity_repository, ingress_repository).accept(_envelope())

        self.assertEqual([], identity_repository.lookups)
        self.assertEqual([], ingress_repository.requests)


class _RuntimeDatabase:
    def __init__(self) -> None:
        self.users_collection = object()

    def __getitem__(self, name: str) -> object:
        if name != "users":
            raise AssertionError(f"unexpected collection {name}")
        return self.users_collection


class _RuntimeClient:
    def __init__(self) -> None:
        self.database = _RuntimeDatabase()
        self.database_names: list[str] = []
        self.close_calls = 0

    def __getitem__(self, name: str) -> _RuntimeDatabase:
        self.database_names.append(name)
        return self.database

    def close(self) -> None:
        self.close_calls += 1


class RuntimeCompositionTests(unittest.TestCase):
    def test_runtime_uses_one_shared_client_and_lifespan_closes_it(self) -> None:
        runtime_client = _RuntimeClient()
        client_calls: list[tuple[str, dict[str, object]]] = []
        identity_constructions: list[tuple[object, str]] = []
        ingress_constructions: list[tuple[object, object, str, bool]] = []
        persist_requests: list[InboundPersistRequest] = []

        def client_factory(uri: str, **kwargs: object) -> _RuntimeClient:
            client_calls.append((uri, kwargs))
            return runtime_client

        def identity_constructor(
            collection: object,
            *,
            tenant_id: str,
        ) -> _IdentityRepository:
            identity_constructions.append((collection, tenant_id))
            return _IdentityRepository(tenant_id=tenant_id)

        def ingress_constructor(
            database: object,
            *,
            client: object,
            tenant_id: str,
            owns_client: bool,
        ) -> _IngressRepository:
            ingress_constructions.append((database, client, tenant_id, owns_client))
            return _IngressRepository(
                tenant_id=tenant_id,
                observer=persist_requests.append,
            )

        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": SecretStr(TOKEN),
                "mongo_uri": SecretStr("mongodb://runtime-host:27018/"),
                "mongo_database": "runtime_database",
            }
        )
        with (
            patch(
                "intent_platform.api.runtime.MongoUserIdentityRepository",
                new=identity_constructor,
            ),
            patch(
                "intent_platform.api.runtime.MongoIngressRepository",
                new=ingress_constructor,
            ),
        ):
            app = create_runtime_app(
                settings=settings,
                mongo_client_factory=client_factory,
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/ingress/messages",
                    headers={
                        "Authorization": f"Bearer {TOKEN}",
                        "X-MAS-Tenant-ID": "tenant-a",
                        "X-MAS-Trusted-Email": "trusted@example.test",
                        "X-MAS-Source-Language": "pl-PL",
                    },
                    json={
                        "source_event_id": "event-1",
                        "conversation_key": "external-conversation-1",
                        "idempotency_key": "idempotency-1",
                        "message_text": "Kiedy otrzymam wypłatę?",
                    },
                )
                self.assertEqual(0, runtime_client.close_calls)

        self.assertEqual(202, response.status_code)
        self.assertEqual("accepted", response.json()["disposition"])
        self.assertEqual(
            [
                (
                    "mongodb://runtime-host:27018/",
                    {
                        "tz_aware": True,
                        "connectTimeoutMS": 5_000,
                        "serverSelectionTimeoutMS": 5_000,
                        "socketTimeoutMS": 5_000,
                        "timeoutMS": 5_000,
                    },
                )
            ],
            client_calls,
        )
        self.assertEqual(["runtime_database"], runtime_client.database_names)
        self.assertEqual(
            [(runtime_client.database.users_collection, "tenant-a")],
            identity_constructions,
        )
        self.assertEqual(
            [(runtime_client.database, runtime_client, "tenant-a", False)],
            ingress_constructions,
        )
        self.assertEqual(1, len(persist_requests))
        self.assertEqual(1, runtime_client.close_calls)

    def test_uvicorn_factory_shape_loads_env_without_emitting_secrets(self) -> None:
        runtime_client = _RuntimeClient()
        secret_token = "runtime-local-token-with-at-least-32-characters"
        secret_uri = "mongodb://runtime-user:runtime-password@runtime-host:27018/"

        def client_factory(uri: str, **kwargs: object) -> _RuntimeClient:
            self.assertEqual(secret_uri, uri)
            self.assertTrue(kwargs["tz_aware"])
            self.assertEqual(5_000, kwargs["timeoutMS"])
            return runtime_client

        output = StringIO()
        environment = {
            "MAS_ENV": "local",
            "MAS_TENANTS": "tenant-a,tenant-b",
            "MAS_LOCAL_INGRESS_TOKEN": secret_token,
            "MAS_MONGO_URI": secret_uri,
            "MAS_MONGO_DATABASE": "runtime_database",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch(
                "intent_platform.api.runtime._load_mongo_client_factory",
                return_value=client_factory,
            ),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            app = create_runtime_app()
            with TestClient(app) as client:
                response = client.get("/health/live")

        self.assertEqual(200, response.status_code)
        self.assertEqual(1, runtime_client.close_calls)
        self.assertNotIn(secret_token, output.getvalue())
        self.assertNotIn(secret_uri, output.getvalue())
        self.assertNotIn("runtime-password", output.getvalue())

    def test_runtime_initialization_failure_hides_secret_uri(self) -> None:
        secret_uri = "mongodb://runtime-user:runtime-password@runtime-host:27018/"
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": SecretStr(TOKEN),
                "mongo_uri": SecretStr(secret_uri),
            }
        )

        def failing_factory(uri: str, **kwargs: object) -> _RuntimeClient:
            raise OSError(f"failed to connect with {uri}; options={kwargs}")

        with self.assertRaisesRegex(
            RuntimeError,
            "MongoDB runtime initialization failed",
        ) as caught:
            create_runtime_app(
                settings=settings,
                mongo_client_factory=failing_factory,
            )
        self.assertNotIn(secret_uri, str(caught.exception))
        self.assertNotIn("runtime-password", str(caught.exception))

    def test_runtime_initialization_failure_closes_optional_telemetry(self) -> None:
        class Exporter:
            def __init__(self) -> None:
                self.close_calls = 0

            def export(self, event: object) -> None:
                del event

            def close(self) -> None:
                self.close_calls += 1

        exporter = Exporter()

        def failing_factory(uri: str, **kwargs: object) -> Never:
            del uri, kwargs
            raise OSError("unavailable")

        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a",),
                "local_ingress_token": SecretStr(TOKEN),
                "otlp_http_endpoint": "http://127.0.0.1:4318",
            }
        )

        with (
            patch(
                "intent_platform.api.runtime.OtlpHttpFlowExporter",
                return_value=exporter,
            ),
            self.assertRaisesRegex(RuntimeError, "MongoDB runtime initialization failed"),
        ):
            create_runtime_app(
                settings=settings,
                mongo_client_factory=failing_factory,
            )

        self.assertEqual(1, exporter.close_calls)
        self.assertIsNone(get_flow_recorder())


if __name__ == "__main__":
    unittest.main()
