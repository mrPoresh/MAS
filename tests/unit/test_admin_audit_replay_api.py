from __future__ import annotations

import unittest

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.audit_replay import (
    AuditReplay,
    AuditReplayApplicationService,
    AuditReplayIncomplete,
    AuditReplayMalformed,
    AuditReplayMissing,
    AuditReplayRejected,
    AuditReplayServiceError,
    AuditReplayUnavailable,
    ComparativeAuditReplay,
)

from tests.unit.test_audit_replay import (
    NOW,
    RAW_INPUT,
    RAW_RESPONSE,
    TENANT,
    _inspection,
    _InspectionReader,
)

TOKEN = "admin-audit-replay-test-token-at-least-32-characters"


class _ReplayService:
    def __init__(self) -> None:
        baseline = _inspection(run_id="run-baseline")
        candidate = _inspection(run_id="run-candidate")
        backend = AuditReplayApplicationService(
            inspection_service=_InspectionReader(baseline, candidate)
        )
        self.replayed = backend.replay(tenant_id=TENANT, run_id=baseline.run_id)
        self.comparison = backend.compare(
            tenant_id=TENANT,
            baseline_run_id=baseline.run_id,
            candidate_run_id=candidate.run_id,
        )
        self.replay_calls: list[tuple[str, str]] = []
        self.compare_calls: list[tuple[str, str, str]] = []
        self.error: Exception | None = None

    def replay(self, *, tenant_id: str, run_id: str) -> AuditReplay:
        self.replay_calls.append((tenant_id, run_id))
        if self.error is not None:
            raise self.error
        return self.replayed

    def compare(
        self,
        *,
        tenant_id: str,
        baseline_run_id: str,
        candidate_run_id: str,
    ) -> ComparativeAuditReplay:
        self.compare_calls.append((tenant_id, baseline_run_id, candidate_run_id))
        if self.error is not None:
            raise self.error
        return self.comparison


def _settings() -> AppSettings:
    return AppSettings.model_validate(
        {
            "env": RuntimeEnvironment.TEST,
            "tenants": (TENANT, "tenant-b"),
            "local_ingress_token": TOKEN,
        }
    )


class AdminAuditReplayApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = _ReplayService()
        self.client = TestClient(
            create_app(
                settings=_settings(),
                admin_audit_replay_service=self.service,
                clock=lambda: NOW,
            ),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": TENANT,
            },
        )

    def tearDown(self) -> None:
        self.client.close()

    def test_get_replay_uses_authenticated_tenant_and_exposes_no_raw_content(self) -> None:
        response = self.client.get("/v1/admin/runs/run-baseline/audit-replay")

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual(TENANT, body["tenant_id"])
        self.assertEqual("recorded_outputs", body["source"])
        self.assertTrue(body["read_only"])
        self.assertEqual([(TENANT, "run-baseline")], self.service.replay_calls)
        self.assertNotIn(RAW_INPUT, response.text)
        self.assertNotIn(RAW_RESPONSE, response.text)

    def test_comparison_is_a_read_only_structural_report(self) -> None:
        response = self.client.get(
            "/v1/admin/runs/run-baseline/comparative-replay",
            params={"candidate_run_id": "run-candidate"},
        )

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertTrue(body["equivalent"])
        self.assertTrue(body["critical_equivalent"])
        self.assertTrue(body["read_only"])
        self.assertEqual(
            [(TENANT, "run-baseline", "run-candidate")],
            self.service.compare_calls,
        )

    def test_typed_errors_map_to_safe_responses(self) -> None:
        marker = "private-provider-detail"
        cases = (
            (AuditReplayMissing(marker), 404, "audit_replay_not_found"),
            (AuditReplayRejected(marker), 400, "audit_replay_rejected"),
            (AuditReplayIncomplete(marker), 409, "audit_replay_incomplete"),
            (AuditReplayMalformed(marker), 500, "audit_replay_malformed"),
            (AuditReplayUnavailable(marker), 503, "audit_replay_unavailable"),
            (AuditReplayServiceError(marker), 500, "audit_replay_failed"),
        )
        for error, expected_status, expected_code in cases:
            with self.subTest(error=type(error).__name__):
                self.service.error = error
                response = self.client.get(
                    "/v1/admin/runs/run-baseline/audit-replay"
                )
                self.assertEqual(expected_status, response.status_code)
                self.assertEqual(expected_code, response.json()["code"])
                self.assertNotIn(marker, response.text)

    def test_replay_requires_admin_authentication(self) -> None:
        with TestClient(
            create_app(
                settings=_settings(),
                admin_audit_replay_service=self.service,
                clock=lambda: NOW,
            ),
            headers={"X-MAS-Tenant-ID": TENANT},
        ) as client:
            response = client.get("/v1/admin/runs/run-baseline/audit-replay")

        self.assertEqual(401, response.status_code)
        self.assertEqual([], self.service.replay_calls)

    def test_uncomposed_replay_is_safely_unavailable(self) -> None:
        with TestClient(
            create_app(settings=_settings(), clock=lambda: NOW),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "X-MAS-Tenant-ID": TENANT,
            },
        ) as client:
            response = client.get("/v1/admin/runs/run-baseline/audit-replay")

        self.assertEqual(503, response.status_code)
        self.assertEqual("audit_replay_unavailable", response.json()["code"])


if __name__ == "__main__":
    unittest.main()
