from __future__ import annotations

from .enums import RunStatus


class InvalidRunTransition(ValueError):
    pass


TERMINAL_STATUSES = frozenset(
    {
        RunStatus.COMPLETED,
        RunStatus.NEEDS_CLARIFICATION,
        RunStatus.HANDOFF,
        RunStatus.DENIED,
        RunStatus.FAILED,
        RunStatus.CANCELLED,
        RunStatus.SUPERSEDED,
        RunStatus.DEAD_LETTERED,
    }
)

ALLOWED_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.CREATED: frozenset(
        {RunStatus.ASSEMBLING, RunStatus.INFERRED, RunStatus.CANCELLED}
    ),
    RunStatus.ASSEMBLING: frozenset(
        {RunStatus.INFERRED, RunStatus.CANCELLED, RunStatus.SUPERSEDED}
    ),
    RunStatus.INFERRED: frozenset(
        {
            RunStatus.RETRIEVING,
            RunStatus.NEEDS_CLARIFICATION,
            RunStatus.HANDOFF,
            RunStatus.FAILED,
            RunStatus.SUPERSEDED,
        }
    ),
    RunStatus.RETRIEVING: frozenset(
        {RunStatus.EVIDENCE_READY, RunStatus.FAILED, RunStatus.SUPERSEDED}
    ),
    RunStatus.EVIDENCE_READY: frozenset(
        {RunStatus.VERIFIED, RunStatus.FAILED, RunStatus.SUPERSEDED}
    ),
    RunStatus.VERIFIED: frozenset(
        {
            RunStatus.PROPOSED,
            RunStatus.COMPLETED,
            RunStatus.NEEDS_CLARIFICATION,
            RunStatus.HANDOFF,
            RunStatus.DENIED,
            RunStatus.SUPERSEDED,
        }
    ),
    RunStatus.PROPOSED: frozenset(
        {
            RunStatus.AWAITING_APPROVAL,
            RunStatus.AUTHORIZED,
            RunStatus.DENIED,
            RunStatus.SUPERSEDED,
        }
    ),
    RunStatus.AWAITING_APPROVAL: frozenset(
        {
            RunStatus.AUTHORIZED,
            RunStatus.DENIED,
            RunStatus.CANCELLED,
            RunStatus.SUPERSEDED,
        }
    ),
    RunStatus.AUTHORIZED: frozenset(
        {RunStatus.COMMAND_READY, RunStatus.DENIED, RunStatus.SUPERSEDED}
    ),
    RunStatus.COMMAND_READY: frozenset(
        {RunStatus.EXECUTING, RunStatus.SUPERSEDED, RunStatus.DEAD_LETTERED}
    ),
    RunStatus.EXECUTING: frozenset(
        {
            RunStatus.COMPLETED,
            RunStatus.RECONCILING,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.DEAD_LETTERED,
        }
    ),
    RunStatus.RECONCILING: frozenset(
        {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.DEAD_LETTERED}
    ),
}


def assert_run_transition(current: RunStatus, target: RunStatus) -> None:
    if current in TERMINAL_STATUSES:
        raise InvalidRunTransition(f"terminal run {current} cannot transition to {target}")
    if target not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise InvalidRunTransition(f"run cannot transition from {current} to {target}")
