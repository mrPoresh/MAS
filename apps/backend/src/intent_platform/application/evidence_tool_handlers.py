from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from time import monotonic_ns
from typing import Protocol

from intent_platform.application.read_executor import ReadToolOutput
from intent_platform.application.read_planner import PlannedReadContract
from intent_platform.domain.base import ArtifactMeta, fingerprint_text
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import IntentId, ReadCallStatus
from intent_platform.domain.read_outcomes import EvidenceReadOutcome, EvidenceReadStatus
from intent_platform.domain.retrieval import ReadCallResult, ReadCallSpec


class EvidenceReaderPort(Protocol):
    def read_user(
        self,
        context: RunContext,
        *,
        intent_id: IntentId,
        observed_at: datetime,
    ) -> EvidenceReadOutcome: ...

    def read_promotions(
        self,
        context: RunContext,
        *,
        language: str,
        observed_at: datetime,
    ) -> EvidenceReadOutcome: ...

    def read_latest_payout(
        self,
        context: RunContext,
        *,
        observed_at: datetime,
    ) -> EvidenceReadOutcome: ...

    def read_document_statuses(
        self,
        context: RunContext,
        *,
        observed_at: datetime,
    ) -> EvidenceReadOutcome: ...

    def read_recent_history(
        self,
        context: RunContext,
        *,
        intent_id: IntentId,
        observed_at: datetime,
    ) -> EvidenceReadOutcome: ...


class EvidenceToolOperation(StrEnum):
    ACCOUNT_PROFILE = "account_profile"
    PROMOTIONS = "promotions"
    LATEST_PAYOUT = "latest_payout"
    DOCUMENT_STATUSES = "document_statuses"
    RECENT_HISTORY = "recent_history"


Clock = Callable[[], datetime]
MonotonicClock = Callable[[], int]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class EvidenceReadToolHandler:
    """Typed adapter from an allowlisted operation to one scoped Evidence reader."""

    def __init__(
        self,
        reader: EvidenceReaderPort,
        *,
        operation: EvidenceToolOperation,
        language: str,
        clock: Clock = _utc_now,
        monotonic_clock: MonotonicClock = monotonic_ns,
    ) -> None:
        self._reader = reader
        self._operation = operation
        self._language = language
        self._clock = clock
        self._monotonic_clock = monotonic_clock

    def read(
        self,
        context: RunContext,
        call: ReadCallSpec,
        contract: PlannedReadContract,
    ) -> ReadToolOutput:
        observed_at = self._clock()
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("Evidence reader clock must be timezone-aware")
        started_at = self._monotonic_clock()
        outcome = self._dispatch(
            context,
            contract.intent_id,
            observed_at.astimezone(UTC),
        )
        elapsed_ms = max(0, self._monotonic_clock() - started_at) // 1_000_000
        if outcome.purpose != call.purpose:
            raise ValueError("Evidence reader returned another exact purpose")
        status = (
            ReadCallStatus.COMPLETED
            if outcome.status == EvidenceReadStatus.COMPLETE
            else ReadCallStatus.INSUFFICIENT
        )
        error_code = None if outcome.code is None else outcome.code.value
        result_fingerprint = fingerprint_text(
            call.call_id + chr(31) + outcome.canonical_fingerprint()
        )
        result = ReadCallResult(
            meta=ArtifactMeta(
                artifact_id=f"read-result-{result_fingerprint[:32]}",
                tenant_id=context.tenant_id,
                run_id=context.run_id,
                created_at=observed_at,
            ),
            call_id=call.call_id,
            tool_ref=call.tool_ref,
            status=status,
            evidence_refs=tuple(item.to_ref() for item in outcome.items),
            error_code=error_code,
            duration_ms=elapsed_ms,
        )
        return ReadToolOutput(result=result, read_outcome=outcome)

    def _dispatch(
        self,
        context: RunContext,
        intent_id: IntentId,
        observed_at: datetime,
    ) -> EvidenceReadOutcome:
        if self._operation == EvidenceToolOperation.ACCOUNT_PROFILE:
            if intent_id not in {
                IntentId.BONUS_ELIGIBILITY,
                IntentId.BONUS_REQUEST,
                IntentId.BONUS_REQUEST_STATUS,
            }:
                raise ValueError("account profile operation has an invalid intent owner")
            return self._reader.read_user(
                context,
                intent_id=intent_id,
                observed_at=observed_at,
            )
        if self._operation == EvidenceToolOperation.PROMOTIONS:
            if intent_id != IntentId.PROMOTIONS:
                raise ValueError("promotions operation has an invalid intent owner")
            return self._reader.read_promotions(
                context,
                language=self._language,
                observed_at=observed_at,
            )
        if self._operation == EvidenceToolOperation.LATEST_PAYOUT:
            if intent_id != IntentId.PAYOUT_STATUS:
                raise ValueError("payout operation has an invalid intent owner")
            return self._reader.read_latest_payout(context, observed_at=observed_at)
        if self._operation == EvidenceToolOperation.DOCUMENT_STATUSES:
            if intent_id != IntentId.DOCUMENT_STATUS:
                raise ValueError("document operation has an invalid intent owner")
            return self._reader.read_document_statuses(context, observed_at=observed_at)
        if intent_id == IntentId.UNKNOWN:
            raise ValueError("recent history cannot be owned by an unknown intent")
        return self._reader.read_recent_history(
            context,
            intent_id=intent_id,
            observed_at=observed_at,
        )
