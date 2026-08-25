from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.run_audit import RunAudit, UnderstandingAudit
from intent_platform.application.run_inspection import (
    ConversationDetail,
    ConversationListCursor,
    ConversationListSpec,
    ConversationMessage,
    ConversationPage,
    ConversationSortDirection,
    ConversationSortField,
    ConversationSummary,
    ReplyDeliveryStatus,
    ReplyDeliverySummary,
    RunInspection,
    RunInspectionLost,
    RunInspectionMissing,
    RunInspectionRejected,
    RunInspectionServiceError,
    RunInspectionUnavailable,
    RunSummary,
    encode_conversation_cursor,
)
from intent_platform.domain.enums import RunStatus

NOW = datetime(2026, 8, 17, 18, 30, tzinfo=UTC)
TOKEN = "admin-inspection-test-token-at-least-32-characters"
CONVERSATION = "conversation-1"


def _summary(tenant_id: str = "tenant-a") -> ConversationSummary:
    return ConversationSummary(
        tenant_id=tenant_id,
        conversation_id=CONVERSATION,
        user_id="user-1",
        user_email="user@example.test",
        preferred_language="ru",
        revision=4,
        last_message_sequence=2,
        requires_operator=True,
        created_at=NOW - timedelta(minutes=5),
        updated_at=NOW,
    )


def _inspection(tenant_id: str = "tenant-a") -> RunInspection:
    return RunInspection(
        tenant_id=tenant_id,
        run_id="run-1",
        conversation_id=CONVERSATION,
        turn_id="turn-1",
        status=RunStatus.VERIFIED,
        reason_code="read_only_run_completed",
        created_at=NOW,
        audit=RunAudit(
            reason_code="read_only_run_completed",
            raw_input="нужен оператор",
            understanding=UnderstandingAudit(outcome="succeeded", language="ru"),
        ),
    )


class _InspectionService:
    def __init__(self) -> None:
        self.list_calls: list[tuple[str, ConversationListSpec, str | None, int]] = []
        self.conversation_calls: list[tuple[str, str]] = []
        self.run_calls: list[tuple[str, str]] = []
        self.error: Exception | None = None
        self.messages_has_more = False
        self.turns_has_more = False
        self.runs_has_more = False

    def list_conversations(
        self,
        *,
        tenant_id: str,
        spec: ConversationListSpec,
        cursor: str | None,
        limit: int,
    ) -> ConversationPage:
        self.list_calls.append((tenant_id, spec, cursor, limit))
        if self.error is not None:
            raise self.error
        next_cursor = encode_conversation_cursor(
            ConversationListCursor(
                tenant_id=tenant_id,
                query_fingerprint=spec.canonical_fingerprint(),
                sort_by=spec.sort_by,
                sort_direction=spec.sort_direction,
                conversation_id=CONVERSATION,
                updated_at=(
                    NOW if spec.sort_by == ConversationSortField.UPDATED_AT else None
                ),
            )
        )
        return ConversationPage(
            tenant_id=tenant_id,
            items=(_summary(tenant_id),),
            sort_by=spec.sort_by,
            sort_direction=spec.sort_direction,
            next_cursor=next_cursor,
        )

    def get_conversation(
        self,
        *,
        tenant_id: str,
        conversation_id: str,
    ) -> ConversationDetail:
        self.conversation_calls.append((tenant_id, conversation_id))
        if self.error is not None:
            raise self.error
        return ConversationDetail(
            conversation=_summary(tenant_id),
            messages=(
                ConversationMessage(
                    message_id="message-1",
                    sequence=1,
                    direction="inbound",
                    text="нужен оператор",
                    language="ru",
                    created_at=NOW,
                ),
            ),
            runs=(
                RunSummary(
                    run_id="run-1",
                    turn_id="turn-1",
                    status=RunStatus.VERIFIED,
                    reason_code="read_only_run_completed",
                    delivery=ReplyDeliverySummary(
                        status=ReplyDeliveryStatus.MISSING,
                        reason_code="receipt_backed_delivery_not_requested",
                    ),
                    created_at=NOW,
                ),
            ),
            messages_has_more=self.messages_has_more,
            turns_has_more=self.turns_has_more,
            runs_has_more=self.runs_has_more,
        )

    def get_run(self, *, tenant_id: str, run_id: str) -> RunInspection:
        self.run_calls.append((tenant_id, run_id))
        if self.error is not None:
            raise self.error
        return _inspection(tenant_id)


class AdminInspectionApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _InspectionService()
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
            }
        )
        app = create_app(
            settings=settings,
            admin_inspection_service=self.service,
            clock=lambda: NOW,
        )
        self.client = TestClient(
            app,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        )

    def tearDown(self) -> None:
        self.client.close()

    def test_the_list_uses_authenticated_scope_strict_filters_and_allowlisted_order(
        self,
    ) -> None:
        response = self.client.get(
            "/v1/admin/conversations",
            params={
                "limit": 10,
                "cursor": "opaque_cursor_1",
                "email": " User@Example.TEST ",
                "user_id": "user-1",
                "conversation_id": CONVERSATION,
                "requires_operator": "true",
                "preferred_language": "ru",
                "sort_by": "conversation_id",
                "sort_direction": "asc",
            },
        )

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("tenant-a", body["tenant_id"])
        self.assertTrue(body["items"][0]["requires_operator"])
        self.assertEqual("user@example.test", body["items"][0]["user_email"])
        self.assertIsInstance(body["next_cursor"], str)
        tenant_id, spec, cursor, limit = self.service.list_calls[0]
        self.assertEqual("tenant-a", tenant_id)
        self.assertEqual("user@example.test", spec.email)
        self.assertEqual("user-1", spec.user_id)
        self.assertEqual(CONVERSATION, spec.conversation_id)
        self.assertTrue(spec.requires_operator)
        self.assertEqual("ru", spec.preferred_language)
        self.assertEqual(ConversationSortField.CONVERSATION_ID, spec.sort_by)
        self.assertEqual(ConversationSortDirection.ASC, spec.sort_direction)
        self.assertEqual("opaque_cursor_1", cursor)
        self.assertEqual(10, limit)

    def test_default_list_order_is_latest_first(self) -> None:
        response = self.client.get("/v1/admin/conversations")

        self.assertEqual(200, response.status_code, response.text)
        spec = self.service.list_calls[0][1]
        self.assertEqual(ConversationSortField.UPDATED_AT, spec.sort_by)
        self.assertEqual(ConversationSortDirection.DESC, spec.sort_direction)

    def test_email_is_exact_only_and_global_email_sort_is_not_accepted(self) -> None:
        for params in (
            {"sort_by": "email"},
            {"email": "not-an-email"},
            {"after_conversation_id": "legacy-cursor"},
            {"unknown_filter": "value"},
        ):
            with self.subTest(params=params):
                response = self.client.get("/v1/admin/conversations", params=params)
                self.assertEqual(422, response.status_code, response.text)
        self.assertEqual([], self.service.list_calls)

    def test_malformed_or_oversized_cursor_is_rejected_before_the_service(self) -> None:
        for cursor in ("not+urlsafe", "a" * 1_025):
            with self.subTest(cursor=cursor[:20]):
                response = self.client.get(
                    "/v1/admin/conversations",
                    params={"cursor": cursor},
                )
                self.assertEqual(422, response.status_code, response.text)
        self.assertEqual([], self.service.list_calls)

    def test_an_out_of_range_limit_is_refused_before_the_service(self) -> None:
        for limit in (0, 101):
            with self.subTest(limit=limit):
                response = self.client.get(
                    "/v1/admin/conversations",
                    params={"limit": limit},
                )

                self.assertEqual(422, response.status_code)
        self.assertEqual([], self.service.list_calls)

    def test_a_conversation_shows_messages_and_runs_separately(self) -> None:
        response = self.client.get(f"/v1/admin/conversations/{CONVERSATION}")

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(CONVERSATION, body["conversation"]["conversation_id"])
        self.assertEqual("inbound", body["messages"][0]["direction"])
        self.assertEqual("run-1", body["runs"][0]["run_id"])
        self.assertEqual("missing", body["runs"][0]["delivery"]["status"])
        self.assertFalse(body["messages_has_more"])
        self.assertFalse(body["turns_has_more"])
        self.assertFalse(body["runs_has_more"])
        self.assertEqual([("tenant-a", CONVERSATION)], self.service.conversation_calls)

    def test_openapi_exposes_each_conversation_truncation_field(self) -> None:
        schema = self.client.get("/openapi.json").json()["components"]["schemas"][
            "ConversationDetail"
        ]

        for field in ("messages_has_more", "turns_has_more", "runs_has_more"):
            self.assertIn(field, schema["properties"])
            self.assertIn(field, schema["required"])

    def test_a_run_exposes_every_stage_the_inspector_must_show(self) -> None:
        response = self.client.get("/v1/admin/runs/run-1")

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("run-1", body["run_id"])
        self.assertEqual("verified", body["status"])
        self.assertEqual("нужен оператор", body["audit"]["raw_input"])
        self.assertEqual("succeeded", body["audit"]["understanding"]["outcome"])
        # The seven sections the acceptance names are all addressable.
        for section in ("raw_input", "understanding", "reads", "evidence"):
            self.assertIn(section, body["audit"])
        for section in ("commands", "receipts"):
            self.assertIn(section, body)

    def test_a_run_response_never_carries_a_raw_evidence_value(self) -> None:
        response = self.client.get("/v1/admin/runs/run-1")

        self.assertNotIn("raw_value", response.text)
        self.assertNotIn("normalized_value", response.text)

    def test_service_errors_map_to_safe_status_codes(self) -> None:
        leak = "internal-detail-marker"
        cases = {
            RunInspectionMissing(leak): (404, "inspection_not_found"),
            # Subclasses RunInspectionMissing, so this also pins the order the
            # mapper checks them in: the specific case has to win.
            RunInspectionLost(leak): (404, "inspection_run_record_lost"),
            RunInspectionRejected(leak): (400, "admin_inspection_rejected"),
            RunInspectionUnavailable(leak): (503, "admin_inspection_unavailable"),
            RunInspectionServiceError(leak): (500, "admin_inspection_failed"),
            RuntimeError(leak): (500, "admin_inspection_failed"),
        }
        for error, (expected_status, expected_code) in cases.items():
            with self.subTest(error=type(error).__name__):
                self.service.error = error

                response = self.client.get("/v1/admin/runs/run-1")

                self.assertEqual(expected_status, response.status_code)
                self.assertEqual(expected_code, response.json()["code"])
                self.assertNotIn(leak, response.text)

    def test_an_uncomposed_service_is_unavailable_not_a_crash(self) -> None:
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
            }
        )
        with TestClient(
            create_app(settings=settings, clock=lambda: NOW),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": "tenant-a",
            },
        ) as client:
            response = client.get("/v1/admin/conversations")

        self.assertEqual(503, response.status_code)
        self.assertEqual("admin_inspection_unavailable", response.json()["code"])

    def test_inspection_requires_the_admin_bearer(self) -> None:
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "local_ingress_token": TOKEN,
            }
        )
        with TestClient(
            create_app(
                settings=settings,
                admin_inspection_service=self.service,
                clock=lambda: NOW,
            ),
            headers={"X-MAS-Tenant-ID": "tenant-a"},
        ) as client:
            response = client.get("/v1/admin/runs/run-1")

        self.assertEqual(401, response.status_code)
        self.assertEqual([], self.service.run_calls)


if __name__ == "__main__":
    unittest.main()
