from __future__ import annotations

import unittest
from datetime import datetime

from intent_platform.application.default_read_only_scenario import default_dependency_lock
from intent_platform.application.simulator import (
    InMemorySimulationRunClaims,
    ReadOnlySimulatorService,
    SealedSimulationRevisions,
    SimulationHistoryMessage,
    SimulationMessageRole,
    SimulationRequest,
    SimulationTurnMessage,
    SimulatorConflictError,
    SimulatorServiceError,
    SimulatorSubject,
    SimulatorUnavailableError,
)
from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.context import RunContext

from tests.unit.test_turn_run_launcher import NOW, _RuntimeFactory, _snapshot


def _conversation_id(conversation_key: str, *, tenant_id: str = "tenant-a") -> str:
    """Mirror the simulator's deterministic conversation id derivation."""

    return (
        "sim-conversation-"
        f"{fingerprint_text(chr(31).join((tenant_id, conversation_key)))[:32]}"
    )


class _Identity:
    def __init__(self, subject: SimulatorSubject) -> None:
        self._subject = subject

    def resolve_active(self, *, tenant_id: str, trusted_email: str) -> SimulatorSubject:
        return self._subject


class _BudgetInitializer:
    def __init__(self) -> None:
        self.contexts: list[RunContext] = []

    def initialize_run(self, context: RunContext, created_at: datetime) -> None:
        self.contexts.append(context)


class _Budgets:
    def __init__(self, initializer: _BudgetInitializer) -> None:
        self._initializer = initializer

    def for_tenant(self, tenant_id: str) -> _BudgetInitializer:
        return self._initializer


def _service(
    *,
    budget: _BudgetInitializer,
    runtimes: _RuntimeFactory,
) -> ReadOnlySimulatorService:
    return ReadOnlySimulatorService(
        identity=_Identity(
            SimulatorSubject(tenant_id="tenant-a", subject_id="user-1", revision=7)
        ),
        budgets=_Budgets(budget),
        claims=InMemorySimulationRunClaims(),
        runtimes=runtimes,
        dependency_lock_factory=default_dependency_lock,
    )


def _request(
    *,
    simulation_id: str = "simulation-1",
    history: int = 0,
    turn_messages: int = 2,
) -> SimulationRequest:
    return SimulationRequest(
        simulation_id=simulation_id,
        conversation_key="manual-case-1",
        history=tuple(
            SimulationHistoryMessage(
                role=(
                    SimulationMessageRole.USER
                    if index % 2 == 0
                    else SimulationMessageRole.ASSISTANT
                ),
                text=f"история {index}",
            )
            for index in range(history)
        ),
        turn_messages=tuple(
            SimulationTurnMessage(
                message_id=f"fragment-{index}",
                text="нужен оператор",
            )
            for index in range(turn_messages)
        ),
    )


class SimulatorRunRevisionTests(unittest.TestCase):
    def test_run_revision_follows_the_sealed_turn_not_a_constant(self) -> None:
        budget = _BudgetInitializer()
        service = _service(budget=budget, runtimes=_RuntimeFactory())

        run = service.simulate(
            _request(history=3, turn_messages=2),
            tenant_id="tenant-a",
            trusted_email="shared@example.test",
            source_language="ru",
            observed_at=NOW,
        )

        self.assertEqual(5, run.context.conversation_revision)
        self.assertEqual(7, run.context.subject_revision)
        self.assertEqual([run.context], budget.contexts)
        self.assertEqual(run.context.run_id, run.runtime.run_id)

    def test_history_length_shifts_the_pinned_revision(self) -> None:
        revisions = []
        for history in (0, 1, 4):
            service = _service(budget=_BudgetInitializer(), runtimes=_RuntimeFactory())
            run = service.simulate(
                _request(history=history, turn_messages=2),
                tenant_id="tenant-a",
                trusted_email="shared@example.test",
                source_language="ru",
                observed_at=NOW,
            )
            revisions.append(run.context.conversation_revision)

        self.assertEqual([2, 3, 6], revisions)

    def test_turn_fingerprint_binds_the_run_to_its_sealed_text(self) -> None:
        service = _service(budget=_BudgetInitializer(), runtimes=_RuntimeFactory())

        run = service.simulate(
            _request(turn_messages=2),
            tenant_id="tenant-a",
            trusted_email="shared@example.test",
            source_language="ru",
            observed_at=NOW,
        )

        other = service.simulate(
            _request(simulation_id="simulation-2", turn_messages=3),
            tenant_id="tenant-a",
            trusted_email="shared@example.test",
            source_language="ru",
            observed_at=NOW,
        )

        self.assertNotEqual(run.context.turn_fingerprint, other.context.turn_fingerprint)
        self.assertNotEqual(run.context.run_id, other.context.run_id)

    def test_late_fragment_of_the_same_conversation_supersedes_the_run(self) -> None:
        runtimes = _RuntimeFactory()
        service = _service(budget=_BudgetInitializer(), runtimes=runtimes)
        # A later sealed turn of the same conversation moves the persisted revision
        # past the fence the in-flight run pinned from its own snapshot.
        service._revisions.pin(  # noqa: SLF001 - drive the injected revision port directly
            _snapshot(sequences=(1, 2, 3)).model_copy(
                update={"conversation_id": _conversation_id("manual-case-1")}
            )
        )

        with self.assertRaises(SimulatorConflictError):
            service.simulate(
                _request(turn_messages=2),
                tenant_id="tenant-a",
                trusted_email="shared@example.test",
                source_language="ru",
                observed_at=NOW,
            )
        self.assertEqual(0, runtimes.created)

    def test_turn_wider_than_the_assembly_ceiling_fails_closed(self) -> None:
        service = _service(budget=_BudgetInitializer(), runtimes=_RuntimeFactory())
        request = SimulationRequest(
            simulation_id="simulation-1",
            conversation_key="manual-case-1",
            turn_messages=(
                SimulationTurnMessage(message_id="fragment-0", text="a" * 6_000),
                SimulationTurnMessage(message_id="fragment-1", text="b" * 6_000),
            ),
        )

        with self.assertRaises(SimulatorServiceError):
            service.simulate(
                request,
                tenant_id="tenant-a",
                trusted_email="shared@example.test",
                source_language="ru",
                observed_at=NOW,
            )


class SealedSimulationRevisionTests(unittest.TestCase):
    def test_unknown_conversation_fails_closed(self) -> None:
        revisions = SealedSimulationRevisions()
        with self.assertRaises(SimulatorUnavailableError):
            revisions.current_conversation_revision(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
            )

    def test_pinned_revision_only_moves_forward_and_is_tenant_scoped(self) -> None:
        revisions = SealedSimulationRevisions()
        revisions.pin(_snapshot(sequences=(1, 2, 3)))
        revisions.pin(_snapshot(sequences=(1, 2)))

        self.assertEqual(
            3,
            revisions.current_conversation_revision(
                tenant_id="tenant-a",
                conversation_id="conversation-1",
            ),
        )
        with self.assertRaises(SimulatorUnavailableError):
            revisions.current_conversation_revision(
                tenant_id="tenant-b",
                conversation_id="conversation-1",
            )


if __name__ == "__main__":
    unittest.main()
