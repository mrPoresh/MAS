from __future__ import annotations

import json
import os
import unittest
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from intent_platform.api.runtime import (
    _MongoReadOnlyRuntimeFactory,
    _MongoRunBudgetFactory,
    _MongoSimulatorIdentity,
    create_runtime_app,
)
from intent_platform.api.settings import AppSettings, RuntimeEnvironment
from intent_platform.application.default_read_only_scenario import (
    DEFAULT_MODEL_NAME,
    default_dependency_lock,
)
from intent_platform.application.model_gateway import (
    DeterministicFakeModelGateway,
    ModelUsageMetadata,
    StructuredModelResponse,
)
from intent_platform.application.simulator import (
    InMemorySimulationRunClaims,
    ReadOnlySimulatorService,
    SimulationRequest,
    SimulationTurnMessage,
)
from intent_platform.storage.mongo_identity import MongoUserIdentityRepository


@unittest.skipUnless(
    os.environ.get("MAS_RUN_LIVE_MONGO_TESTS") == "1",
    "set MAS_RUN_LIVE_MONGO_TESTS=1 to run against the local replica set",
)
class LivePhase3SimulatorTests(unittest.TestCase):
    def test_real_mongo_parallel_payout_bonus_run_is_read_only(self) -> None:
        try:
            from pymongo import MongoClient
        except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover
            self.skipTest(str(exc))

        uri = os.environ.get(
            "MAS_MONGO_URI",
            "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true",
        )
        database_name = os.environ.get("MAS_MONGO_DATABASE", "intent_platform")
        client = MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=5_000)
        database = client[database_name]
        simulation_id = f"live-phase3-{uuid4().hex}"
        run_id: str | None = None
        try:
            identity_repository = MongoUserIdentityRepository(
                cast(Any, database["users"]),
                tenant_id="tenant-a",
            )
            before = identity_repository.get_active_by_email("shared@example.test")

            gateway = DeterministicFakeModelGateway((_model_response(),))
            service = ReadOnlySimulatorService(
                identity=_MongoSimulatorIdentity(cast(Any, database)),
                budgets=_MongoRunBudgetFactory(cast(Any, database)),
                claims=InMemorySimulationRunClaims(),
                runtimes=_MongoReadOnlyRuntimeFactory(
                    database=cast(Any, database),
                    shared_client=cast(Any, client),
                    gateway=gateway,
                    model_name=DEFAULT_MODEL_NAME,
                ),
                dependency_lock_factory=default_dependency_lock,
            )
            result = service.simulate(
                SimulationRequest(
                    simulation_id=simulation_id,
                    conversation_key=f"conversation-{simulation_id}",
                    turn_messages=(
                        SimulationTurnMessage(
                            message_id="fragment-1",
                            text="Когда моя выплата?",
                        ),
                        SimulationTurnMessage(
                            message_id="fragment-2",
                            text="И могу ли я получить бонус?",
                        ),
                    ),
                ),
                tenant_id="tenant-a",
                trusted_email="shared@example.test",
                source_language="ru",
                observed_at=datetime.now(UTC),
            )
            run_id = result.context.run_id

            self.assertEqual("completed", result.runtime.status)
            assert result.runtime.status == "completed"
            self.assertEqual(2, len(result.runtime.read_execution.results))
            self.assertEqual(
                ("payout_status", "bonus_request"),
                tuple(
                    part.intent_id.value
                    for part in result.runtime.outcome.response.intent_parts
                ),
            )
            self.assertTrue(
                all(
                    not part.action_executed
                    for part in result.runtime.outcome.response.intent_parts
                )
            )

            after = identity_repository.get_active_by_email("shared@example.test")
            self.assertEqual(before, after)

            budget = database["run_budgets"].find_one(
                {"tenant_id": "tenant-a", "run_id": run_id}
            )
            self.assertIsNotNone(budget)
            assert budget is not None
            self.assertEqual(1, len(budget["model_call_reservations"]))
            self.assertEqual(1, len(budget["read_reservations"]))
            self.assertEqual(2, budget["read_reservations"][0]["read_tool_calls"])
        finally:
            if run_id is not None:
                database["run_budgets"].delete_one(
                    {"tenant_id": "tenant-a", "run_id": run_id}
                )
            client.close()

    def test_composed_fastapi_uses_real_mongo_and_fake_model_gateway(self) -> None:
        try:
            from pymongo import MongoClient
        except (ImportError, ModuleNotFoundError) as exc:  # pragma: no cover
            self.skipTest(str(exc))

        uri = os.environ.get(
            "MAS_MONGO_URI",
            "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true",
        )
        database_name = os.environ.get("MAS_MONGO_DATABASE", "intent_platform")
        token = "phase3-live-runtime-token-at-least-32-characters"
        simulation_id = f"live-http-{uuid4().hex}"
        settings = AppSettings.model_validate(
            {
                "env": RuntimeEnvironment.TEST,
                "tenants": ("tenant-a", "tenant-b"),
                "mongo_uri": uri,
                "mongo_database": database_name,
                "local_ingress_token": token,
                "openai_api_key": "fake-openai-key-never-sent",
                "openai_model": DEFAULT_MODEL_NAME,
            }
        )
        gateway = DeterministicFakeModelGateway((_model_response(),))
        headers = {
            "Authorization": f"Bearer {token}",
            "X-MAS-Tenant-ID": "tenant-a",
            "X-MAS-Trusted-Email": "shared@example.test",
            "X-MAS-Source-Language": "ru",
        }
        run_id: str | None = None
        with patch(
            "intent_platform.api.runtime.create_openai_responses_gateway",
            return_value=gateway,
        ):
            application = create_runtime_app(settings=settings)
        with TestClient(application, headers=headers) as api:
            users = api.get("/v1/admin/users", params={"limit": 10})
            response = api.post(
                "/v1/admin/simulator/runs",
                json={
                    "simulation_id": simulation_id,
                    "conversation_key": f"conversation-{simulation_id}",
                    "history": [],
                    "turn_messages": [
                        {"message_id": "fragment-1", "text": "Когда моя выплата?"},
                        {
                            "message_id": "fragment-2",
                            "text": "И могу ли я получить бонус?",
                        },
                    ],
                },
            )
        self.assertEqual(200, users.status_code, users.text)
        self.assertTrue(
            any(item["email"] == "shared@example.test" for item in users.json()["items"])
        )
        self.assertEqual(200, response.status_code, response.text)
        payload = response.json()
        run_id = payload["run_id"]
        self.assertEqual("completed", payload["status"])
        self.assertEqual(2, len(payload["reads"]))
        self.assertTrue(
            all(not item["action_executed"] for item in payload["intent_results"])
        )

        cleanup_client = MongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=5_000)
        try:
            cleanup_client[database_name]["runs"].delete_one(
                {"tenant_id": "tenant-a", "run_id": run_id}
            )
        finally:
            cleanup_client.close()


def _model_response() -> StructuredModelResponse:
    payload = {
        "language": "ru",
        "semantic_status": "complete",
        "intents": [
            {
                "intent_id": "payout_status",
                "confidence": 0.98,
                "explicit_action_requested": False,
                "entities": [],
                "missing_fields": [],
            },
            {
                "intent_id": "bonus_request",
                "confidence": 0.97,
                "explicit_action_requested": True,
                "entities": [],
                "missing_fields": [],
            },
        ],
    }
    return StructuredModelResponse(
        output_json=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        usage=ModelUsageMetadata(
            input_tokens=120,
            output_tokens=40,
            cached_input_tokens=0,
            total_tokens=160,
            latency_ms=12,
            cost_microunits=0,
            provider_request_id="fake-live-phase3",
        ),
    )


if __name__ == "__main__":
    unittest.main()
