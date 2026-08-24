from __future__ import annotations

import json
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.ingress import (
    IngressConflictError,
    IngressDisposition,
    IngressRejectedError,
    IngressResult,
    IngressServiceError,
    IngressUnavailableError,
)
from intent_platform.domain.context import InboundEnvelope
from pydantic import SecretStr, ValidationError

TOKEN = "unit-test-local-ingress-token"
NOW = datetime(2026, 8, 17, 14, 30, tzinfo=UTC)
MONGO_SECRET = "mongodb://mongo-user:mongo-password@localhost:27018/"
GPT_SECRET = "sk-test-secret-that-must-not-leak"


class _RecordingIngressService:
    def __init__(self) -> None:
        self.calls: list[InboundEnvelope] = []
        self._accepted: dict[str, tuple[InboundEnvelope, IngressResult]] = {}
        self.error: IngressServiceError | None = None

    def accept(self, envelope: InboundEnvelope) -> IngressResult:
        self.calls.append(envelope)
        if self.error is not None:
            raise self.error
        previous = self._accepted.get(envelope.idempotency_key)
        if previous is not None:
            previous_envelope, previous_result = previous
            if _idempotent_request_identity(previous_envelope) != _idempotent_request_identity(
                envelope
            ):
                raise IngressConflictError("idempotency key was reused for changed content")
            return IngressResult(
                disposition=IngressDisposition.DEDUPLICATED,
                receipt_id=previous_result.receipt_id,
                message_id=previous_result.message_id,
                conversation_id=previous_result.conversation_id,
            )
        result = IngressResult(
            disposition=IngressDisposition.ACCEPTED,
            receipt_id=f"receipt-{envelope.source_event_id}",
            message_id=f"message-{envelope.source_event_id}",
            conversation_id=f"conversation-{envelope.conversation_key}",
        )
        self._accepted[envelope.idempotency_key] = (envelope, result)
        return result


def _idempotent_request_identity(envelope: InboundEnvelope) -> tuple[str | None, ...]:
    return (
        envelope.tenant_id,
        envelope.source,
        envelope.source_language,
        envelope.source_event_id,
        envelope.conversation_key,
        envelope.trusted_lookup_email,
        envelope.message_text,
    )


def _settings(**updates: object) -> AppSettings:
    values: dict[str, object] = {
        "env": RuntimeEnvironment.TEST,
        "tenants": ("tenant-a", "tenant-b"),
        "mongo_uri": SecretStr(MONGO_SECRET),
        "mongo_database": "intent_platform_test",
        "openai_api_key": SecretStr(GPT_SECRET),
        "local_ingress_token": SecretStr(TOKEN),
        "ingress_source": "local-api",
        "ingress_max_request_bytes": 196_608,
    }
    values.update(updates)
    return AppSettings.model_validate(values)


def _headers(**updates: str) -> dict[str, str]:
    values = {
        "Authorization": f"Bearer {TOKEN}",
        "X-MAS-Tenant-ID": "tenant-a",
        "X-MAS-Trusted-Email": "trusted@example.test",
        "X-MAS-Source-Language": "pl-PL",
    }
    values.update(updates)
    return values


def _payload(**updates: object) -> dict[str, object]:
    values: dict[str, object] = {
        "source_event_id": "event-1",
        "conversation_key": "external-conversation-1",
        "idempotency_key": "idempotency-1",
        "message_text": "Kiedy otrzymam wypłatę?",
    }
    values.update(updates)
    return values


class IngressApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _RecordingIngressService()
        self.app = create_app(
            settings=_settings(),
            ingress_service=self.service,
            clock=lambda: NOW,
        )
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.client.close()

    def test_body_cannot_spoof_authenticated_or_server_owned_context(self) -> None:
        spoofed = _payload(
            tenant_id="tenant-attacker",
            trusted_lookup_email="attacker@example.test",
            source_language="de",
            permissions=["admin"],
            received_at="1999-01-01T00:00:00Z",
        )

        rejected = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(),
            json=spoofed,
        )

        self.assertEqual(422, rejected.status_code)
        self.assertEqual("request_validation_failed", rejected.json()["code"])
        self.assertEqual([], self.service.calls)

        accepted = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(
                **{
                    "X-MAS-Tenant-ID": "tenant-b",
                    "X-MAS-Trusted-Email": "identity@example.test",
                    "X-MAS-Source-Language": "de-DE",
                }
            ),
            json=_payload(),
        )
        self.assertEqual(202, accepted.status_code)
        envelope = self.service.calls[0]
        self.assertEqual("tenant-b", envelope.tenant_id)
        self.assertEqual("identity@example.test", envelope.trusted_lookup_email)
        self.assertEqual("de-DE", envelope.source_language)
        self.assertEqual("local-api", envelope.source)
        self.assertEqual(NOW, envelope.received_at)

    def test_missing_or_invalid_authentication_never_calls_service(self) -> None:
        no_auth = _headers()
        no_auth.pop("Authorization")
        missing = self.client.post(
            "/v1/ingress/messages",
            headers=no_auth,
            json=_payload(),
        )
        invalid = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(Authorization="Bearer wrong-token"),
            json=_payload(),
        )

        self.assertEqual(401, missing.status_code)
        self.assertEqual("Bearer", missing.headers["www-authenticate"])
        self.assertEqual(401, invalid.status_code)
        self.assertEqual([], self.service.calls)
        self.assertNotIn(TOKEN, missing.text + invalid.text)

    def test_authenticated_context_requires_strict_language_header(self) -> None:
        missing_headers = _headers()
        missing_headers.pop("X-MAS-Source-Language")
        missing = self.client.post(
            "/v1/ingress/messages",
            headers=missing_headers,
            json=_payload(),
        )
        malformed = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(**{"X-MAS-Source-Language": "PL_pl"}),
            json=_payload(),
        )

        self.assertEqual(422, missing.status_code)
        self.assertEqual(400, malformed.status_code)
        self.assertEqual([], self.service.calls)

    def test_authenticated_email_header_rejects_ambiguous_values(self) -> None:
        response = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(
                **{
                    "X-MAS-Trusted-Email": "trusted@example.test,attacker.test",
                }
            ),
            json=_payload(),
        )

        self.assertEqual(400, response.status_code)
        self.assertEqual([], self.service.calls)

    def test_duplicate_replay_returns_same_stable_identifiers(self) -> None:
        first = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(),
            json=_payload(),
        )
        replay = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(),
            json=_payload(),
        )

        self.assertEqual(202, first.status_code)
        self.assertEqual("accepted", first.json()["disposition"])
        self.assertEqual(200, replay.status_code)
        self.assertEqual("deduplicated", replay.json()["disposition"])
        for field in ("receipt_id", "message_id", "conversation_id"):
            self.assertEqual(first.json()[field], replay.json()[field])

    def test_idempotency_key_reuse_with_changed_content_is_a_conflict(self) -> None:
        first = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(),
            json=_payload(),
        )
        changed = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(),
            json=_payload(message_text="Changed content"),
        )

        self.assertEqual(202, first.status_code)
        self.assertEqual(409, changed.status_code)
        self.assertEqual("ingress_conflict", changed.json()["code"])

    def test_request_shape_and_byte_limit_are_fail_closed(self) -> None:
        numeric_key = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(),
            json=_payload(source_event_id=123),
        )
        blank_message = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(),
            json=_payload(message_text="  \t "),
        )
        oversized = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(),
            json=_payload(untrusted_padding="x" * 200_000),
        )

        self.assertEqual(422, numeric_key.status_code)
        self.assertEqual(422, blank_message.status_code)
        self.assertEqual(413, oversized.status_code)
        self.assertEqual("request_too_large", oversized.json()["code"])
        self.assertEqual([], self.service.calls)

    def test_unicode_character_ceiling_is_not_shadowed_by_byte_limit(self) -> None:
        emoji = "\U0001f600"
        content_headers = _headers(**{"Content-Type": "application/json"})
        raw_payload = _payload(message_text=emoji * 12_000)
        raw_body = json.dumps(
            raw_payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        escaped_payload = _payload(
            source_event_id="event-escaped",
            idempotency_key="idempotency-escaped",
            message_text=emoji * 12_000,
        )
        escaped_body = json.dumps(
            escaped_payload,
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("utf-8")

        raw_response = self.client.post(
            "/v1/ingress/messages",
            headers=content_headers,
            content=raw_body,
        )
        escaped_response = self.client.post(
            "/v1/ingress/messages",
            headers=content_headers,
            content=escaped_body,
        )
        over_limit_body = json.dumps(
            _payload(
                source_event_id="event-over-character-limit",
                idempotency_key="idempotency-over-character-limit",
                message_text=emoji * 12_001,
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        over_limit_response = self.client.post(
            "/v1/ingress/messages",
            headers=content_headers,
            content=over_limit_body,
        )

        self.assertLess(len(raw_body), 196_608)
        self.assertGreater(len(escaped_body), 144_000)
        self.assertLess(len(escaped_body), 196_608)
        self.assertEqual(202, raw_response.status_code)
        self.assertEqual(202, escaped_response.status_code)
        self.assertEqual(422, over_limit_response.status_code)
        self.assertEqual("request_validation_failed", over_limit_response.json()["code"])
        self.assertEqual(2, len(self.service.calls))
        self.assertTrue(
            all(len(envelope.message_text) == 12_000 for envelope in self.service.calls)
        )

    def test_typed_service_errors_do_not_expose_internal_details(self) -> None:
        cases = (
            (IngressConflictError, 409, "ingress_conflict"),
            (IngressRejectedError, 422, "ingress_rejected"),
            (IngressUnavailableError, 503, "ingress_unavailable"),
            (IngressServiceError, 500, "ingress_failed"),
        )
        for error_type, expected_status, expected_code in cases:
            with self.subTest(error_type=error_type.__name__):
                service = _RecordingIngressService()
                service.error = error_type(f"internal detail {MONGO_SECRET} {GPT_SECRET}")
                with TestClient(
                    create_app(
                        settings=_settings(),
                        ingress_service=service,
                        clock=lambda: NOW,
                    )
                ) as client:
                    response = client.post(
                        "/v1/ingress/messages",
                        headers=_headers(),
                        json=_payload(),
                    )
                self.assertEqual(expected_status, response.status_code)
                self.assertEqual(expected_code, response.json()["code"])
                self.assertNotIn(MONGO_SECRET, response.text)
                self.assertNotIn(GPT_SECRET, response.text)

    def test_health_config_and_openapi_never_expose_secrets(self) -> None:
        health = self.client.get("/health/live")
        config = self.client.get("/health/config")
        openapi = self.client.get("/openapi.json")

        self.assertEqual({"status": "ok"}, health.json())
        self.assertEqual(200, config.status_code)
        self.assertEqual("test", config.json()["environment"])
        self.assertEqual("intent_platform_test", config.json()["mongo_database"])
        self.assertTrue(config.json()["openai_configured"])
        self.assertEqual("gpt-5.6-luna", config.json()["openai_model"])
        self.assertEqual(196_608, config.json()["ingress_max_request_bytes"])
        self.assertEqual(393_216, config.json()["simulator_max_request_bytes"])

        public_text = json.dumps([config.json(), openapi.json()], sort_keys=True)
        for secret in (TOKEN, MONGO_SECRET, GPT_SECRET, "mongo-password"):
            self.assertNotIn(secret, public_text)

        operation = openapi.json()["paths"]["/v1/ingress/messages"]["post"]
        self.assertEqual(
            [{"LocalIngressBearer": []}],
            operation["security"],
        )
        self.assertIn("403", operation["responses"])
        self.assertEqual(
            "#/components/schemas/ApiErrorResponse",
            operation["responses"]["403"]["content"]["application/json"][
                "schema"
            ]["$ref"],
        )
        parameters = {item["name"]: item for item in operation["parameters"]}
        self.assertTrue(parameters["X-MAS-Source-Language"]["required"])
        body_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        schema_name = body_schema["$ref"].rsplit("/", 1)[-1]
        body_properties = openapi.json()["components"]["schemas"][schema_name]["properties"]
        self.assertNotIn("tenant_id", body_properties)
        self.assertNotIn("trusted_lookup_email", body_properties)
        self.assertNotIn("permissions", body_properties)
        self.assertNotIn("source_language", body_properties)

    def test_non_test_settings_reject_missing_or_placeholder_token(self) -> None:
        base: dict[str, object] = {
            "env": RuntimeEnvironment.LOCAL,
            "tenants": ("tenant-a", "tenant-b"),
            "mongo_uri": SecretStr(MONGO_SECRET),
        }
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValidationError):
                AppSettings(_env_file=None, **base)
            with self.assertRaises(ValidationError):
                AppSettings(
                    _env_file=None,
                    **base,
                    local_ingress_token=SecretStr("replace-with-a-token"),
                )

    def test_non_test_settings_reject_weak_admin_credentials(self) -> None:
        base: dict[str, object] = {
            "env": RuntimeEnvironment.LOCAL,
            "tenants": ("tenant-a",),
            "local_ingress_token": SecretStr("i" * 32),
        }
        for field, token in (
            ("local_admin_tester_token", "short"),
            ("local_admin_tester_token", "replace-with-a-tester-token"),
            ("local_admin_owner_token", "short"),
            ("local_admin_owner_token", "replace-with-an-owner-token"),
        ):
            with self.subTest(field=field, token=token), patch.dict(
                os.environ, {}, clear=True
            ), self.assertRaises(ValidationError):
                AppSettings(_env_file=None, **base, **{field: SecretStr(token)})

    def test_all_configured_local_credentials_must_be_distinct(self) -> None:
        fields = (
            "local_ingress_token",
            "local_admin_tester_token",
            "local_admin_owner_token",
        )
        for first_index, first in enumerate(fields):
            for second in fields[first_index + 1 :]:
                values: dict[str, object] = {
                    "env": RuntimeEnvironment.TEST,
                    "tenants": ("tenant-a",),
                    "local_ingress_token": SecretStr("ingress-token"),
                    "local_admin_tester_token": SecretStr("tester-token"),
                    "local_admin_owner_token": SecretStr("owner-token"),
                }
                values[second] = values[first]
                with self.subTest(first=first, second=second), self.assertRaises(
                    ValidationError
                ):
                    AppSettings.model_validate(values)

    def test_admin_credentials_are_optional_and_do_not_change_ingress(self) -> None:
        ingress_only = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a",),
                "local_ingress_token": SecretStr("ingress-token"),
            }
        )

        self.assertIsNone(ingress_only.local_admin_tester_token)
        self.assertIsNone(ingress_only.local_admin_owner_token)

    def test_a_tenant_this_deployment_does_not_serve_is_refused(self) -> None:
        """A valid token says who is calling, never which brand they may be."""

        refused = self.client.post(
            "/v1/ingress/messages",
            headers=_headers(**{"X-MAS-Tenant-ID": "tenat-a"}),
            json=_payload(),
        )

        self.assertEqual(403, refused.status_code)
        self.assertEqual([], self.service.calls)
        self.assertNotIn("tenant-a", refused.text)

    def test_tenant_membership_is_exact_and_never_case_folded(self) -> None:
        """Case folding at the door would not case fold the indexes behind it."""

        settings = _settings()

        self.assertTrue(settings.serves_tenant("tenant-a"))
        self.assertFalse(settings.serves_tenant("Tenant-A"))
        self.assertFalse(settings.serves_tenant("tenant-a "))
        self.assertFalse(settings.serves_tenant(""))

    def test_the_allowlist_cannot_be_absent_empty_or_contradictory(self) -> None:
        base: dict[str, object] = {
            "env": RuntimeEnvironment.TEST,
            "local_ingress_token": SecretStr(TOKEN),
        }
        with patch.dict(os.environ, {}, clear=True):
            # Absent is the case that matters: a boundary with no configured
            # value must fail to start rather than default to serving anyone.
            with self.assertRaises(ValidationError):
                AppSettings(_env_file=None, **base)
            for broken in (
                (),
                ("tenant-a", "tenant-a"),
                ("tenant with spaces",),
                ("t" * 161,),
                tuple(f"t{n}" for n in range(65)),
            ):
                with self.subTest(tenants=broken), self.assertRaises(ValidationError):
                    AppSettings(_env_file=None, **base, tenants=broken)
            with self.assertRaises(ValidationError):
                AppSettings(_env_file=None, **base, tenants="tenant-a,,tenant-b")

        parsed = AppSettings(
            _env_file=None,
            **base,
            tenants=" tenant-a , tenant-b ",
        )
        self.assertEqual(("tenant-a", "tenant-b"), parsed.tenants)

    def test_byte_ceiling_cannot_undercut_unicode_character_contract(self) -> None:
        with self.assertRaises(ValidationError):
            _settings(ingress_max_request_bytes=196_607)
        with self.assertRaises(ValidationError):
            _settings(simulator_max_request_bytes=393_215)

    def test_settings_load_mas_values_from_dotenv(self) -> None:
        dotenv_token = "local-ingress-token-with-more-than-32-characters"
        with TemporaryDirectory() as directory:
            path = Path(directory) / ".env"
            path.write_text(
                "\n".join(
                    (
                        "MAS_ENV=local",
                        "MAS_TENANTS=tenant-a,tenant-b",
                        f"MAS_LOCAL_INGRESS_TOKEN={dotenv_token}",
                        "MAS_MONGO_URI=mongodb://dotenv-host:27018/",
                        "MAS_MONGO_DATABASE=dotenv_database",
                        "MAS_MONGO_TIMEOUT_MS=7000",
                        "MAS_INGRESS_SOURCE=dotenv-local",
                        "MAS_INGRESS_MAX_REQUEST_BYTES=196608",
                        "MAS_SIMULATOR_MAX_REQUEST_BYTES=393216",
                        "MAS_OPENAI_MODEL=gpt-5.6-luna",
                        "MAS_OPENAI_TIMEOUT_SECONDS=45",
                        "MAS_OPENAI_MAX_OUTPUT_TOKENS=3072",
                    )
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                settings = AppSettings(_env_file=path)

        self.assertEqual(RuntimeEnvironment.LOCAL, settings.env)
        loaded_token = settings.local_ingress_token
        self.assertEqual(
            dotenv_token,
            loaded_token.get_secret_value() if loaded_token is not None else None,
        )
        self.assertEqual(
            "mongodb://dotenv-host:27018/",
            settings.mongo_uri.get_secret_value(),
        )
        self.assertEqual("dotenv_database", settings.mongo_database)
        self.assertEqual(7_000, settings.mongo_timeout_ms)
        self.assertEqual("dotenv-local", settings.ingress_source)
        self.assertEqual(196_608, settings.ingress_max_request_bytes)
        self.assertEqual(393_216, settings.simulator_max_request_bytes)
        self.assertEqual("gpt-5.6-luna", settings.openai_model)
        self.assertEqual(45.0, settings.openai_timeout_seconds)
        self.assertEqual(3_072, settings.openai_max_output_tokens)


if __name__ == "__main__":
    unittest.main()
