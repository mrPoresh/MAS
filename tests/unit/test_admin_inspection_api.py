from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.run_audit import RunAudit, UnderstandingAudit
from intent_platform.application.run_inspection import (
    ConversationDetail,
    ConversationMessage,
    ConversationPage,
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
        self.list_calls: list[tuple[str, str | None, int]] = []
        self.conversation_calls: list[tuple[str, str]] = []
        self.run_calls: list[tuple[str, str]] = []
        self.error: Exception | None = None

    def list_conversations(
        self,
        *,
        tenant_id: str,
        after_conversation_id: str | None,
        limit: int,
    ) -> ConversationPage:
        self.list_calls.append((tenant_id, after_conversation_id, limit))
        if self.error is not None:
            raise self.error
        return ConversationPage(
            tenant_id=tenant_id,
            items=(_summary(tenant_id),),
            next_after_conversation_id=CONVERSATION,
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

    def test_the_list_uses_the_authenticated_tenant_and_keyset_names(self) -> None:
        response = self.client.get(
            "/v1/admin/conversations",
            params={"limit": 10, "after_conversation_id": "conversation-0"},
        )

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("tenant-a", body["tenant_id"])
        self.assertTrue(body["items"][0]["requires_operator"])
        self.assertEqual(CONVERSATION, body["next_after_conversation_id"])
        self.assertEqual([("tenant-a", "conversation-0", 10)], self.service.list_calls)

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
        self.assertEqual([("tenant-a", CONVERSATION)], self.service.conversation_calls)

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
