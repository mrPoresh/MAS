from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Protocol

from pydantic import ValidationError

from intent_platform.application.run_audit import RunAudit
from intent_platform.application.run_launch_worker import RunLaunchRetryableError
from intent_platform.application.verified_reply_delivery import (
    PreparedVerifiedResponseDelivery,
)
from intent_platform.domain.assembly import (
    ActiveRunFence,
    ClarificationEpisodeState,
    ClarificationEpisodeTransition,
)
from intent_platform.domain.context import RunContext
from intent_platform.domain.delivery import ReplyPlan
from intent_platform.domain.enums import ActionName
from intent_platform.domain.execution import ActionCommand
from intent_platform.observability import current_trace
from intent_platform.storage.business_codec import conversation_from_document
from intent_platform.storage.business_models import ConversationRecord
from intent_platform.storage.errors import RepositoryContractError
from intent_platform.storage.outbox_codec import (
    outbox_document_payload,
    outbox_entry_from_document,
)
from intent_platform.storage.outbox_models import ActionOutboxEntry
from intent_platform.storage.run_codec import (
    run_document_payload,
    run_record_from_document,
    sealed_turn_from_document,
)
from intent_platform.storage.run_models import (
    MalformedRunStorage,
    RunRecord,
    SealedTurnLeaseConflict,
    SealedTurnRecord,
)
from intent_platform.storage.tenant import (
    require_opaque_lookup_id,
    require_tenant_id,
    tenant_filter,
)

_SNAPSHOTS = "turn_snapshots"
_RUNS = "runs"
_COMMANDS = "action_commands"
_CONVERSATIONS = "conversations"
_CLARIFICATION_FINGERPRINT = "clarification_transition_fingerprint"


class RunCommitConflict(RunLaunchRetryableError):
    """A run/episode transaction lost a revision, lease, or idempotency race."""

    def __init__(self, tenant_id: str, turn_id: str, reason: str) -> None:
        self.tenant_id = tenant_id
        self.turn_id = turn_id
        self.reason = reason
        super().__init__(
            f"run commit for turn {turn_id!r} in {tenant_id!r} conflicted: {reason}"
        )


class _Collection(Protocol):
    def find_one(
        self,
        query: Mapping[str, Any],
        *,
        session: object | None = ...,
    ) -> dict[str, Any] | None: ...

    def insert_one(
        self,
        document: Mapping[str, Any],
        *,
        session: object | None = ...,
    ) -> object: ...

    def find_one_and_update(
        self,
        query: Mapping[str, Any],
        update: Mapping[str, Any],
        *,
        sort: list[tuple[str, int]] | None = ...,
        return_document: bool = ...,
        session: object | None = ...,
    ) -> dict[str, Any] | None: ...


class _Database(Protocol):
    def __getitem__(self, name: str) -> _Collection: ...


class _Session(AbstractContextManager["_Session"], Protocol):
    def start_transaction(self) -> AbstractContextManager[object]: ...


class _Client(Protocol):
    def start_session(self) -> _Session: ...


class MongoSealedTurnRepository:
    """Claim sealed turns for launch and record the runs they produce.

    A sealed turn is written by the assembly worker with no dispatch state at
    all, so "never launched and not currently leased" is expressed as the
    absence of those fields rather than as a status value. That keeps the
    assembly write path untouched: it does not need to know a launcher exists.

    A dead-lettered turn is the one exception that needs a mark of its own:
    "never launched" stays true of it forever, so only an explicit stamp can
    keep the claim from picking it up again.
    """

    def __init__(
        self,
        database: _Database,
        client: _Client,
        *,
        tenant_id: str,
    ) -> None:
        self._database = database
        self._client = client
        self._tenant_id = require_tenant_id(tenant_id)

    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    def claim_sealed_turn(
        self,
        *,
        worker_id: object,
        now: datetime,
        lease_until: datetime,
    ) -> SealedTurnRecord | None:
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        expiry = _require_aware_datetime(lease_until, field_name="lease_until")
        if expiry <= observed_at:
            raise ValueError("lease_until must be after now")
        document = self._database[_SNAPSHOTS].find_one_and_update(
            {
                "tenant_id": self._tenant_id,
                "run_id": None,
                "dead_lettered_at": None,
                "$and": [
                    {
                        "$or": [
                            {"available_at": None},
                            {"available_at": {"$lte": observed_at}},
                        ]
                    },
                    {
                        "$or": [
                            {"lease_until": None},
                            {"lease_until": {"$lte": observed_at}},
                        ]
                    },
                ],
            },
            {
                "$set": {
                    "lease_owner": safe_worker_id,
                    "lease_until": expiry,
                    "available_at": observed_at,
                },
                "$inc": {"attempt_count": 1},
            },
            sort=[("closed_at", 1), ("turn_id", 1)],
            return_document=True,
        )
        if document is None:
            return None
        return self._decode_sealed_turn(document)

    def record_run(
        self,
        *,
        turn_id: object,
        worker_id: object,
        context: RunContext,
        fence: ActiveRunFence,
        reason_code: str,
        command: ActionCommand | None = None,
        reply_plan: ReplyPlan | None = None,
        verified_delivery: PreparedVerifiedResponseDelivery | None = None,
        audit: RunAudit | None = None,
        clarification: ClarificationEpisodeTransition | None = None,
        now: datetime,
    ) -> SealedTurnRecord:
        safe_turn_id = require_opaque_lookup_id(turn_id, field_name="turn_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        if not isinstance(context, RunContext) or not isinstance(fence, ActiveRunFence):
            raise RepositoryContractError("record_run requires a strict context and fence")
        if context.tenant_id != self._tenant_id:
            raise RepositoryContractError("run context crossed the repository tenant scope")
        if context.turn_id != safe_turn_id:
            raise RepositoryContractError("run context belongs to another sealed turn")
        self._validate_run_fence(context, fence)
        self._validate_launch_bundle(
            context,
            fence,
            command,
            reply_plan,
            verified_delivery,
        )
        self._validate_clarification(context, clarification)

        record = RunRecord(
            tenant_id=self._tenant_id,
            run_id=context.run_id,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id,
            context=context,
            fence=fence,
            reason_code=_require_reason_code(reason_code),
            command=command,
            reply_plan=reply_plan,
            verified_delivery=verified_delivery,
            audit=audit,
            created_at=observed_at,
            trace_context=current_trace(),
        )
        document = run_document_payload(record)
        document["_id"] = {"tenant_id": self._tenant_id, "run_id": record.run_id}
        command_entry = (
            ActionOutboxEntry(
                tenant_id=self._tenant_id,
                run_id=context.run_id,
                command_id=command.command_id,
                idempotency_key=command.idempotency_key,
                command=command,
                available_at=observed_at,
                created_at=observed_at,
                updated_at=observed_at,
                trace_context=current_trace(),
            )
            if command is not None
            else None
        )
        with self._client.start_session() as session, session.start_transaction():
            return self._record_run_in_transaction(
                session=session,
                turn_id=safe_turn_id,
                worker_id=safe_worker_id,
                context=context,
                record=record,
                run_document=document,
                command=command,
                command_document=(
                    outbox_document_payload(command_entry)
                    if command_entry is not None
                    else None
                ),
                clarification=clarification,
                observed_at=observed_at,
            )

    def _record_run_in_transaction(
        self,
        *,
        session: object,
        turn_id: str,
        worker_id: str,
        context: RunContext,
        record: RunRecord,
        run_document: Mapping[str, Any],
        command: ActionCommand | None,
        command_document: Mapping[str, Any] | None,
        clarification: ClarificationEpisodeTransition | None,
        observed_at: datetime,
    ) -> SealedTurnRecord:
        snapshot_document = self._database[_SNAPSHOTS].find_one(
            tenant_filter(self._tenant_id, {"turn_id": turn_id}),
            session=session,
        )
        if snapshot_document is None:
            raise RunCommitConflict(self._tenant_id, turn_id, "sealed_turn_missing")
        sealed = self._decode_sealed_turn(snapshot_document)
        self._assert_snapshot_pins(sealed, context)

        existing_document = self._database[_RUNS].find_one(
            tenant_filter(self._tenant_id, {"run_id": record.run_id}),
            session=session,
        )
        if existing_document is not None:
            existing = self._decode_run(existing_document)
            self._assert_exact_replay(existing, record, turn_id=turn_id)
            self._assert_exact_command_replay(
                run_id=record.run_id,
                command=command,
                turn_id=turn_id,
                session=session,
            )
            expected_fingerprint = _clarification_fingerprint(clarification)
            if sealed.run_id == record.run_id:
                if snapshot_document.get(_CLARIFICATION_FINGERPRINT) != expected_fingerprint:
                    raise RunCommitConflict(
                        self._tenant_id,
                        turn_id,
                        "clarification_transition_changed_on_replay",
                    )
                return sealed
            if sealed.run_id is not None:
                raise RunCommitConflict(
                    self._tenant_id,
                    turn_id,
                    "sealed_turn_points_to_another_run",
                )
            self._require_live_lease(
                sealed,
                worker_id=worker_id,
                observed_at=observed_at,
            )
            self._commit_or_validate_clarification(
                context=context,
                clarification=clarification,
                observed_at=observed_at,
                session=session,
            )
            return self._stamp_snapshot(
                turn_id=turn_id,
                worker_id=worker_id,
                record=record,
                clarification=clarification,
                observed_at=observed_at,
                session=session,
            )

        if sealed.run_id is not None:
            raise RunCommitConflict(
                self._tenant_id,
                turn_id,
                "sealed_turn_has_no_matching_run",
            )
        self._require_live_lease(
            sealed,
            worker_id=worker_id,
            observed_at=observed_at,
        )
        if self._database[_COMMANDS].find_one(
            tenant_filter(self._tenant_id, {"run_id": record.run_id}),
            session=session,
        ) is not None:
            raise RunCommitConflict(
                self._tenant_id,
                turn_id,
                "run_has_preexisting_action_command",
            )
        self._commit_clarification(
            context=context,
            clarification=clarification,
            observed_at=observed_at,
            session=session,
        )
        try:
            self._database[_RUNS].insert_one(run_document, session=session)
        except Exception as exc:
            if not _is_duplicate_key_error(exc):
                raise
            raise RunCommitConflict(
                self._tenant_id,
                turn_id,
                "run_id_or_turn_id_was_committed_concurrently",
            ) from exc
        if command_document is not None:
            try:
                self._database[_COMMANDS].insert_one(
                    command_document,
                    session=session,
                )
            except Exception as exc:
                if not _is_duplicate_key_error(exc):
                    raise
                raise RunCommitConflict(
                    self._tenant_id,
                    turn_id,
                    "action_command_was_committed_concurrently",
                ) from exc
        return self._stamp_snapshot(
            turn_id=turn_id,
            worker_id=worker_id,
            record=record,
            clarification=clarification,
            observed_at=observed_at,
            session=session,
        )

    def _stamp_snapshot(
        self,
        *,
        turn_id: str,
        worker_id: str,
        record: RunRecord,
        clarification: ClarificationEpisodeTransition | None,
        observed_at: datetime,
        session: object,
    ) -> SealedTurnRecord:
        stamped = self._database[_SNAPSHOTS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": turn_id,
                    "conversation_id": record.conversation_id,
                    "conversation_revision": record.context.conversation_revision,
                    "high_watermark": record.context.conversation_revision,
                    "run_id": None,
                    "lease_owner": worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {
                "$set": {
                    "run_id": record.run_id,
                    "last_reason_code": record.reason_code,
                    "lease_owner": None,
                    "lease_until": None,
                    _CLARIFICATION_FINGERPRINT: _clarification_fingerprint(
                        clarification
                    ),
                },
            },
            return_document=True,
            session=session,
        )
        if stamped is None:
            raise SealedTurnLeaseConflict(self._tenant_id, turn_id)
        return self._decode_sealed_turn(stamped)

    def _commit_or_validate_clarification(
        self,
        *,
        context: RunContext,
        clarification: ClarificationEpisodeTransition | None,
        observed_at: datetime,
        session: object,
    ) -> None:
        if clarification is None:
            return
        conversation_document = self._conversation_document(
            context,
            session=session,
        )
        conversation = self._decode_conversation(conversation_document)
        if conversation.clarification_episode == clarification.after:
            return
        if conversation.clarification_episode != clarification.before:
            raise RunCommitConflict(
                self._tenant_id,
                context.turn_id,
                "clarification_episode_changed",
            )
        self._cas_clarification(
            context=context,
            transition=clarification,
            conversation_updated_at=conversation.updated_at,
            observed_at=observed_at,
            session=session,
        )

    def _commit_clarification(
        self,
        *,
        context: RunContext,
        clarification: ClarificationEpisodeTransition | None,
        observed_at: datetime,
        session: object,
    ) -> None:
        if clarification is None:
            return
        conversation_document = self._conversation_document(
            context,
            session=session,
        )
        conversation = self._decode_conversation(conversation_document)
        if conversation.clarification_episode != clarification.before:
            raise RunCommitConflict(
                self._tenant_id,
                context.turn_id,
                "clarification_episode_changed",
            )
        self._cas_clarification(
            context=context,
            transition=clarification,
            conversation_updated_at=conversation.updated_at,
            observed_at=observed_at,
            session=session,
        )

    def _conversation_document(
        self,
        context: RunContext,
        *,
        session: object,
    ) -> dict[str, Any]:
        document = self._database[_CONVERSATIONS].find_one(
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": context.conversation_id,
                    "revision": context.conversation_revision,
                },
            ),
            session=session,
        )
        if document is None:
            raise RunCommitConflict(
                self._tenant_id,
                context.turn_id,
                "conversation_revision_changed",
            )
        return document

    def _cas_clarification(
        self,
        *,
        context: RunContext,
        transition: ClarificationEpisodeTransition,
        conversation_updated_at: datetime,
        observed_at: datetime,
        session: object,
    ) -> None:
        updated = self._database[_CONVERSATIONS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "conversation_id": context.conversation_id,
                    "revision": context.conversation_revision,
                    **_episode_filter(transition.before),
                },
            ),
            {
                "$set": {
                    "clarification_episode": _episode_document(transition.after),
                    "updated_at": max(conversation_updated_at, observed_at),
                }
            },
            return_document=True,
            session=session,
        )
        if updated is None:
            raise RunCommitConflict(
                self._tenant_id,
                context.turn_id,
                "clarification_episode_cas_lost",
            )
        committed = self._decode_conversation(updated)
        if committed.clarification_episode != transition.after:
            raise RepositoryContractError(
                "clarification CAS returned a different episode state"
            )

    def _decode_conversation(self, document: Mapping[str, Any]) -> ConversationRecord:
        try:
            return conversation_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise RepositoryContractError("stored conversation is invalid") from exc

    def _decode_run(self, document: Mapping[str, Any]) -> RunRecord:
        try:
            return run_record_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored run record is invalid") from exc

    def _validate_run_fence(self, context: RunContext, fence: ActiveRunFence) -> None:
        if (
            fence.tenant_id != context.tenant_id
            or fence.conversation_id != context.conversation_id
            or fence.turn_id != context.turn_id
            or fence.run_id != context.run_id
            or fence.conversation_revision != context.conversation_revision
            or fence.turn_high_watermark != context.conversation_revision
        ):
            raise RepositoryContractError("run fence contradicts its pinned context")

    def _validate_launch_bundle(
        self,
        context: RunContext,
        fence: ActiveRunFence,
        command: ActionCommand | None,
        reply_plan: ReplyPlan | None,
        verified_delivery: PreparedVerifiedResponseDelivery | None,
    ) -> None:
        commit = fence.action_commit
        if (command is None) != (reply_plan is None):
            raise RepositoryContractError(
                "business command and reply plan must be recorded together"
            )
        if command is None:
            if verified_delivery is not None:
                raise RepositoryContractError(
                    "a verified delivery bundle requires its StoreReply command"
                )
            if commit is not None:
                raise RepositoryContractError(
                    "a committed run fence requires its business launch bundle"
                )
            return
        assert reply_plan is not None
        if not isinstance(command, ActionCommand):
            raise RepositoryContractError("run command must be a strict ActionCommand")
        if not isinstance(reply_plan, ReplyPlan):
            raise RepositoryContractError("run reply plan must be a strict ReplyPlan")
        if commit is None or commit.command_id != command.command_id:
            raise RepositoryContractError(
                "run command does not match the action commit boundary"
            )
        if command.action == ActionName.STORE_REPLY:
            if (
                verified_delivery is None
                or verified_delivery.context != context
                or verified_delivery.fence != fence
                or verified_delivery.command != command
                or verified_delivery.reply_plan != reply_plan
            ):
                raise RepositoryContractError(
                    "direct StoreReply requires its exact verified-response bundle"
                )
        elif verified_delivery is not None:
            raise RepositoryContractError(
                "a business command cannot carry verified-response delivery authority"
            )
        if (
            command.meta.tenant_id != context.tenant_id
            or command.meta.run_id != context.run_id
            or command.revision_fence.tenant_id != context.tenant_id
            or command.revision_fence.conversation_id != context.conversation_id
            or command.revision_fence.subject_id != context.subject_id
            or command.revision_fence.expected_conversation_revision
            != context.conversation_revision
            or command.revision_fence.expected_subject_revision != context.subject_revision
        ):
            raise RepositoryContractError(
                "run command contradicts its pinned context"
            )
        if (
            reply_plan.meta.tenant_id != context.tenant_id
            or reply_plan.meta.run_id != context.run_id
            or reply_plan.conversation_id != context.conversation_id
            or reply_plan.source_response_ref.tenant_id != context.tenant_id
            or reply_plan.source_response_ref.run_id != context.run_id
        ):
            raise RepositoryContractError(
                "run reply plan contradicts its pinned context"
            )
        if (
            command.meta.created_at != commit.committed_at
            or reply_plan.meta.created_at != commit.committed_at
        ):
            raise RepositoryContractError(
                "command and reply plan must be fixed at commit time"
            )

    def _validate_clarification(
        self,
        context: RunContext,
        clarification: ClarificationEpisodeTransition | None,
    ) -> None:
        if clarification is None:
            return
        if not isinstance(clarification, ClarificationEpisodeTransition):
            raise RepositoryContractError(
                "clarification must be a strict ClarificationEpisodeTransition"
            )
        if (
            clarification.tenant_id != context.tenant_id
            or clarification.conversation_id != context.conversation_id
            or clarification.turn_id != context.turn_id
            or clarification.counted_revision != context.conversation_revision
        ):
            raise RepositoryContractError(
                "clarification transition contradicts its pinned run context"
            )

    def _assert_snapshot_pins(
        self,
        sealed: SealedTurnRecord,
        context: RunContext,
    ) -> None:
        snapshot = sealed.snapshot
        if (
            snapshot.tenant_id != context.tenant_id
            or snapshot.conversation_id != context.conversation_id
            or snapshot.turn_id != context.turn_id
            or snapshot.conversation_revision != context.conversation_revision
            or snapshot.high_watermark != context.conversation_revision
            or snapshot.canonical_fingerprint() != context.turn_fingerprint
        ):
            raise RepositoryContractError("sealed turn contradicts the pinned run context")

    def _require_live_lease(
        self,
        sealed: SealedTurnRecord,
        *,
        worker_id: str,
        observed_at: datetime,
    ) -> None:
        if (
            sealed.lease_owner != worker_id
            or sealed.lease_until is None
            or sealed.lease_until <= observed_at
        ):
            raise SealedTurnLeaseConflict(self._tenant_id, sealed.turn_id)

    def _assert_exact_replay(
        self,
        existing: RunRecord,
        proposed: RunRecord,
        *,
        turn_id: str,
    ) -> None:
        replay = existing.model_copy(update={"created_at": proposed.created_at})
        if replay.model_dump(exclude={"trace_context"}) != proposed.model_dump(
            exclude={"trace_context"}
        ):
            raise RunCommitConflict(
                self._tenant_id,
                turn_id,
                "run_payload_changed_on_replay",
            )

    def _assert_exact_command_replay(
        self,
        *,
        run_id: str,
        command: ActionCommand | None,
        turn_id: str,
        session: object,
    ) -> None:
        document = self._database[_COMMANDS].find_one(
            tenant_filter(self._tenant_id, {"run_id": run_id}),
            session=session,
        )
        if command is None:
            if document is not None:
                raise RunCommitConflict(
                    self._tenant_id,
                    turn_id,
                    "run_gained_an_action_command_on_replay",
                )
            return
        if document is None:
            raise RunCommitConflict(
                self._tenant_id,
                turn_id,
                "run_lost_its_action_command",
            )
        try:
            existing = outbox_entry_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored action command is invalid") from exc
        if existing.command != command:
            raise RunCommitConflict(
                self._tenant_id,
                turn_id,
                "action_command_changed_on_replay",
            )

    def release_for_retry(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        available_at: datetime,
        reason_code: str,
    ) -> SealedTurnRecord:
        safe_turn_id = require_opaque_lookup_id(turn_id, field_name="turn_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        next_available = _require_aware_datetime(available_at, field_name="available_at")
        if next_available < observed_at:
            raise ValueError("available_at cannot precede now")
        updates: dict[str, object] = {
            "available_at": next_available,
            "last_reason_code": _require_reason_code(reason_code),
            "lease_owner": None,
            "lease_until": None,
        }
        trace = current_trace()
        if trace is not None:
            updates["trace_context"] = trace.model_dump(mode="python")
        document = self._database[_SNAPSHOTS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": safe_turn_id,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {
                "$set": updates,
            },
            return_document=True,
        )
        if document is None:
            raise SealedTurnLeaseConflict(self._tenant_id, safe_turn_id)
        return self._decode_sealed_turn(document)

    def dead_letter(
        self,
        *,
        turn_id: object,
        worker_id: object,
        now: datetime,
        reason_code: str,
    ) -> SealedTurnRecord:
        """Retire a turn that has spent its launch budget without producing a run.

        The lease fence is the same one release_for_retry uses: only the worker
        that currently holds the turn may retire it, so a worker whose lease has
        already expired cannot overrule the one that took over.
        """

        safe_turn_id = require_opaque_lookup_id(turn_id, field_name="turn_id")
        safe_worker_id = require_opaque_lookup_id(worker_id, field_name="worker_id")
        observed_at = _require_aware_datetime(now, field_name="now")
        document = self._database[_SNAPSHOTS].find_one_and_update(
            tenant_filter(
                self._tenant_id,
                {
                    "turn_id": safe_turn_id,
                    "lease_owner": safe_worker_id,
                    "lease_until": {"$gt": observed_at},
                },
            ),
            {
                "$set": {
                    "dead_lettered_at": observed_at,
                    "last_reason_code": _require_reason_code(reason_code),
                    "lease_owner": None,
                    "lease_until": None,
                },
            },
            return_document=True,
        )
        if document is None:
            raise SealedTurnLeaseConflict(self._tenant_id, safe_turn_id)
        return self._decode_sealed_turn(document)

    def get_run(self, *, run_id: object) -> RunRecord | None:
        safe_run_id = require_opaque_lookup_id(run_id, field_name="run_id")
        document = self._database[_RUNS].find_one(
            tenant_filter(self._tenant_id, {"run_id": safe_run_id})
        )
        if document is None:
            return None
        try:
            record = run_record_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored run record is invalid") from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored run crossed tenant scope")
        return record

    def _decode_sealed_turn(self, document: Mapping[str, Any]) -> SealedTurnRecord:
        try:
            record = sealed_turn_from_document(document)
        except (ValidationError, TypeError, ValueError) as exc:
            raise MalformedRunStorage("stored sealed turn is invalid") from exc
        if record.tenant_id != self._tenant_id:
            raise RepositoryContractError("stored sealed turn crossed tenant scope")
        return record


def _require_reason_code(value: object) -> str:
    if type(value) is not str:
        raise RepositoryContractError("reason_code must be a string")
    normalized = value.strip()
    if not 1 <= len(normalized) <= 120:
        raise RepositoryContractError("reason_code must be a bounded reason string")
    return normalized


def _episode_document(state: ClarificationEpisodeState) -> dict[str, object]:
    return state.model_dump(mode="python")


def _episode_filter(state: ClarificationEpisodeState) -> dict[str, object]:
    return {
        f"clarification_episode.{field}": value
        for field, value in _episode_document(state).items()
    }


def _clarification_fingerprint(
    transition: ClarificationEpisodeTransition | None,
) -> str | None:
    return transition.canonical_fingerprint() if transition is not None else None


def _require_aware_datetime(value: object, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime")
    return value


def _is_duplicate_key_error(exc: Exception) -> bool:
    return getattr(exc, "code", None) == 11000
