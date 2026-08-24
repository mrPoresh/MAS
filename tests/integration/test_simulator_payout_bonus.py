from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from intent_platform.api.app import create_app
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.default_read_only_scenario import (
    ACCOUNT_PROFILE_TOOL_REF,
    DEFAULT_POLICY_REF,
    DEFAULT_VERIFIER_REF,
    PAYOUT_TOOL_REF,
    DefaultScenarioRepository,
    default_dependency_lock,
    default_tool_definitions,
)
from intent_platform.application.evidence_tool_handlers import (
    EvidenceReadToolHandler,
    EvidenceToolOperation,
)
from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    InMemoryModelCallReservations,
    ModelUsageMetadata,
    StructuredModelResponse,
)
from intent_platform.application.read_executor import (
    ReadExecutor,
    ReadReservation,
    ReadToolRegistry,
    RegisteredReadTool,
)
from intent_platform.application.read_only_runtime import ReadOnlyIntentRuntime
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import ReadPlanner, ScenarioResolver
from intent_platform.application.simulator import (
    InMemorySimulationRunClaims,
    ReadOnlySimulatorService,
    SimulatorConflictError,
    SimulatorSubject,
    SimulatorUnavailableError,
)
from intent_platform.application.understanding_runtime import UnderstandingRuntime
from intent_platform.domain.context import RunContext
from intent_platform.domain.invariants import reserve_run_usage
from intent_platform.domain.run import RunUsage
from intent_platform.storage.evidence_readers import ScopedEvidenceReader
from intent_platform.storage.fixtures import deterministic_business_seed
from intent_platform.storage.identity import UserRecord, UserRecordPage
from pydantic import SecretStr

from tests.unit.test_evidence_readers import (
    FakeBusinessReadPort,
    FakeIdentityRepository,
)

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)
TOKEN = "simulator-test-token-that-is-long-enough-123456"


class _ReadReservations:
    def __init__(self) -> None:
        self.usage = RunUsage()
        self.calls: list[tuple[int, int]] = []

    def reserve_reads(
        self,
        context: RunContext,
        *,
        reservation_key: str,
        read_tool_calls: int,
        parallel_reads_observed: int,
    ) -> ReadReservation:
        self.calls.append((read_tool_calls, parallel_reads_observed))
        self.usage = reserve_run_usage(
            context,
            self.usage,
            read_tool_calls=read_tool_calls,
            parallel_reads_observed=parallel_reads_observed,
        )
        return ReadReservation(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            reservation_key=reservation_key,
            read_tool_calls=read_tool_calls,
            parallel_reads_observed=parallel_reads_observed,
            usage=self.usage,
        )


class _BudgetInitializer:
    def __init__(self, *, unavailable: bool = False) -> None:
        self.unavailable = unavailable
        self.contexts: list[RunContext] = []

    def initialize_run(self, context: RunContext, created_at: datetime) -> None:
        if self.unavailable:
            raise SimulatorUnavailableError("budget unavailable")
        self.contexts.append(context)


class _Budgets:
    def __init__(self, budget: _BudgetInitializer) -> None:
        self.budget = budget

    def for_tenant(self, tenant_id: str) -> _BudgetInitializer:
        if tenant_id != "tenant-a":
            raise SimulatorConflictError("unexpected tenant")
        return self.budget


class _Identity:
    def __init__(self, subject: SimulatorSubject) -> None:
        self.subject = subject

    def resolve_active(self, *, tenant_id: str, trusted_email: str) -> SimulatorSubject:
        if tenant_id != self.subject.tenant_id or trusted_email != "shared@example.test":
            raise AssertionError("trusted identity scope was not preserved")
        return self.subject


class _EvidenceIdentityRepository(FakeIdentityRepository):
    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        del after_user_id
        return UserRecordPage(
            tenant_id=self.tenant_id,
            items=(self._user,)[:limit],
        )


class _RuntimeFactory:
    def __init__(self, runtime: ReadOnlyIntentRuntime) -> None:
        self.runtime = runtime
        self.calls: list[tuple[str, str]] = []

    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime:
        self.calls.append((tenant_id, language))
        return self.runtime


class _FailingRuntimeFactory:
    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime:
        del tenant_id, language
        raise RuntimeError("raw-provider-secret-must-not-escape")


def _structured_response() -> StructuredModelResponse:
    return StructuredModelResponse(
        output_json=json.dumps(
            {
                "language": "ru",
                "semantic_status": "complete",
                "intents": [
                    {
                        "intent_id": "payout_status",
                        "confidence": 0.99,
                        "explicit_action_requested": False,
                        "entities": [],
                        "missing_fields": [],
                    },
                    {
                        "intent_id": "bonus_eligibility",
                        "confidence": 0.98,
                        "explicit_action_requested": False,
                        "entities": [],
                        "missing_fields": [],
                    },
                ],
            },
            separators=(",", ":"),
        ),
        usage=ModelUsageMetadata(
            input_tokens=20,
            output_tokens=10,
            total_tokens=30,
            latency_ms=5,
            cost_microunits=0,
            provider_request_id="fake-response-1",
        ),
    )


def _service(
    *,
    budget: _BudgetInitializer | None = None,
) -> tuple[
    ReadOnlySimulatorService,
    DeterministicFakeModelGateway,
    _ReadReservations,
    UserRecord,
]:
    tenant = deterministic_business_seed().tenants[0]
    user = tenant.users[0]
    identity_repository = _EvidenceIdentityRepository(user)
    business_reads = FakeBusinessReadPort(
        tenant_id=tenant.tenant_id,
        promotions=tenant.promotions,
        payouts=tenant.payouts,
        documents=tenant.documents,
        conversations=tenant.conversations,
        messages=tenant.messages,
    )
    definitions = {
        definition.tool_ref: definition
        for definition in default_tool_definitions(tenant.tenant_id)
    }
    registrations = tuple(
        RegisteredReadTool(
            definition=definitions[tool_ref],
            handler=EvidenceReadToolHandler(
                ScopedEvidenceReader(
                    identity_repository,
                    business_reads,
                    source_ref=tool_ref,
                ),
                operation=operation,
                language="ru",
                clock=lambda: NOW,
                monotonic_clock=lambda: 0,
            ),
        )
        for tool_ref, operation in (
            (ACCOUNT_PROFILE_TOOL_REF, EvidenceToolOperation.ACCOUNT_PROFILE),
            (PAYOUT_TOOL_REF, EvidenceToolOperation.LATEST_PAYOUT),
        )
    )
    registry = ReadToolRegistry(registrations)
    gateway = DeterministicFakeModelGateway((_structured_response(),))
    read_reservations = _ReadReservations()
    runtime = ReadOnlyIntentRuntime(
        understanding=UnderstandingRuntime(
            gateway=gateway,
            reservations=InMemoryModelCallReservations(),
            clock=lambda: NOW,
        ),
        resolver=ScenarioResolver(DefaultScenarioRepository()),
        planner=ReadPlanner(registry),
        executor=ReadExecutor(registry, read_reservations),
        verifier=DeterministicReadOnlyVerifier(
            verifier_ref=DEFAULT_VERIFIER_REF,
            policy_refs=(DEFAULT_POLICY_REF,),
        ),
        clock=lambda: NOW,
    )
    runtime_factory = _RuntimeFactory(runtime)
    service = ReadOnlySimulatorService(
        identity=_Identity(
            SimulatorSubject(
                tenant_id=user.tenant_id,
                subject_id=user.user_id,
                revision=user.revision,
            )
        ),
        budgets=_Budgets(budget or _BudgetInitializer()),
        claims=InMemorySimulationRunClaims(),
        runtimes=runtime_factory,
        dependency_lock_factory=default_dependency_lock,
    )
    return service, gateway, read_reservations, user


def _settings(environment: RuntimeEnvironment = RuntimeEnvironment.TEST) -> AppSettings:
    return AppSettings(
        _env_file=None,
        env=environment,
        tenants=("tenant-a", "tenant-b"),
        local_ingress_token=SecretStr(TOKEN),
    )


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {TOKEN}",
        "X-MAS-Tenant-ID": "tenant-a",
        "X-MAS-Trusted-Email": "shared@example.test",
        "X-MAS-Source-Language": "ru",
    }


def _payload(*, simulation_id: str = "simulation-1", suffix: str = "") -> dict[str, object]:
    return {
        "simulation_id": simulation_id,
        "conversation_key": "manual-case-1",
        "history": [],
        "turn_messages": [
            {"message_id": "fragment-1", "text": "Когда моя выплата?"},
            {
                "message_id": "fragment-2",
                "text": f"И могу ли я получить бонус?{suffix}",
            },
        ],
    }


class SimulatorPayoutBonusEndToEndTests(unittest.TestCase):
    def test_authenticated_multi_message_run_is_parallel_ordered_and_read_only(self) -> None:
        service, gateway, read_reservations, user = _service()
        before = user.model_dump(mode="python")
        client = TestClient(
            create_app(
                settings=_settings(),
                simulator_service=service,
                clock=lambda: NOW,
            )
        )

        response = client.post(
            "/v1/admin/simulator/runs",
            headers=_headers(),
            json=_payload(),
        )

        self.assertEqual(200, response.status_code, response.text)
        body = response.json()
        self.assertEqual("completed", body["status"])
        self.assertEqual(
            ["payout_status", "bonus_eligibility"],
            [item["intent_id"] for item in body["intent_results"]],
        )
        self.assertTrue(all(not item["action_executed"] for item in body["intent_results"]))
        self.assertIn("выплат", body["response_text"].casefold())
        self.assertIn("бонус", body["response_text"].casefold())
        self.assertEqual([(2, 2)], read_reservations.calls)
        self.assertEqual(1, len(gateway.calls))
        self.assertIn("Когда моя выплата?", gateway.calls[0].input_text)
        self.assertEqual(before, user.model_dump(mode="python"))

    def test_worst_case_unicode_history_and_turn_reach_the_simulator(self) -> None:
        service, gateway, _, _ = _service()
        client = TestClient(
            create_app(
                settings=_settings(),
                simulator_service=service,
                clock=lambda: NOW,
            )
        )
        emoji = "\U0001f9ea"
        payload = {
            "simulation_id": "simulation-unicode-boundary",
            "conversation_key": "manual-unicode-case",
            "history": [{"role": "assistant", "text": emoji * 12_000}],
            "turn_messages": [
                {"message_id": "fragment-unicode", "text": emoji * 12_000}
            ],
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("utf-8")

        response = client.post(
            "/v1/admin/simulator/runs",
            headers={**_headers(), "Content-Type": "application/json"},
            content=encoded,
        )

        self.assertGreater(len(encoded), 288_000)
        self.assertLess(len(encoded), 393_216)
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(1, len(gateway.calls))

    def test_unexpected_runtime_failure_is_a_sanitized_api_error(self) -> None:
        tenant = deterministic_business_seed().tenants[0]
        user = tenant.users[0]
        service = ReadOnlySimulatorService(
            identity=_Identity(
                SimulatorSubject(
                    tenant_id=user.tenant_id,
                    subject_id=user.user_id,
                    revision=user.revision,
                )
            ),
            budgets=_Budgets(_BudgetInitializer()),
            claims=InMemorySimulationRunClaims(),
            runtimes=_FailingRuntimeFactory(),
            dependency_lock_factory=default_dependency_lock,
        )
        client = TestClient(
            create_app(
                settings=_settings(),
                simulator_service=service,
                clock=lambda: NOW,
            ),
            raise_server_exceptions=False,
        )

        response = client.post(
            "/v1/admin/simulator/runs",
            headers=_headers(),
            json=_payload(simulation_id="simulation-safe-failure"),
        )

        self.assertEqual(500, response.status_code)
        self.assertEqual("simulator_failed", response.json()["code"])
        self.assertNotIn("raw-provider-secret", response.text)

    def test_exact_replay_and_changed_payload_are_both_explicit_conflicts(self) -> None:
        service, gateway, _, _ = _service()
        client = TestClient(
            create_app(
                settings=_settings(),
                simulator_service=service,
                clock=lambda: NOW,
            )
        )
        first = client.post(
            "/v1/admin/simulator/runs", headers=_headers(), json=_payload()
        )
        replay = client.post(
            "/v1/admin/simulator/runs", headers=_headers(), json=_payload()
        )
        changed = client.post(
            "/v1/admin/simulator/runs",
            headers=_headers(),
            json=_payload(suffix=" Пожалуйста."),
        )

        self.assertEqual(200, first.status_code)
        self.assertEqual(409, replay.status_code)
        self.assertEqual("simulator_conflict", replay.json()["code"])
        self.assertEqual(409, changed.status_code)
        self.assertEqual("simulator_conflict", changed.json()["code"])
        self.assertEqual(1, len(gateway.calls))

    def test_unavailable_budget_is_503_not_conflict(self) -> None:
        service, _, _, _ = _service(budget=_BudgetInitializer(unavailable=True))
        client = TestClient(
            create_app(
                settings=_settings(),
                simulator_service=service,
                clock=lambda: NOW,
            )
        )
        response = client.post(
            "/v1/admin/simulator/runs", headers=_headers(), json=_payload()
        )
        self.assertEqual(503, response.status_code)
        self.assertEqual("simulator_unavailable", response.json()["code"])

    def test_production_environment_denies_simulator_even_with_valid_bearer(self) -> None:
        service, gateway, _, _ = _service()
        client = TestClient(
            create_app(
                settings=_settings(RuntimeEnvironment.PRODUCTION),
                simulator_service=service,
                clock=lambda: NOW,
            )
        )
        response = client.post(
            "/v1/admin/simulator/runs", headers=_headers(), json=_payload()
        )
        self.assertEqual(403, response.status_code)
        self.assertEqual("forbidden", response.json()["code"])
        self.assertEqual(0, len(gateway.calls))


if __name__ == "__main__":
    unittest.main()
