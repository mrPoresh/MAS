from __future__ import annotations

import unittest
from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from intent_platform.application.action_executors import reply_content_fingerprint
from intent_platform.application.action_pipeline import ActionPipelineDisposition
from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
)
from intent_platform.application.outbox import OutboxEntryStatus
from intent_platform.application.reply_delivery import prepare_receipt_backed_delivery
from intent_platform.application.run_audit import (
    AuthorizationAudit,
    RunAudit,
    UnderstandingAudit,
)
from intent_platform.application.run_inspection import (
    ConversationDetail,
    ConversationListSpec,
    ConversationPage,
    ConversationSortDirection,
    ConversationSortField,
    ReplyDeliveryStatus,
    ReplyDeliverySummary,
    RunInspection,
    RunInspectionApplicationService,
    RunInspectionRejected,
    decode_conversation_cursor,
)
from intent_platform.application.run_receipt_outcomes import (
    mark_run_executing,
    settle_run_from_receipt,
)
from intent_platform.application.verified_reply_delivery import (
    prepare_verified_response_delivery,
)
from intent_platform.domain.assembly import ActiveRunFence
from intent_platform.domain.base import ArtifactMeta, fingerprint_text
from intent_platform.domain.context import TurnSnapshot
from intent_platform.domain.decisions import StoreReplyArgs
from intent_platform.domain.enums import (
    ActionName,
    AuthorizationDecision,
    IntentId,
    ReceiptStatus,
    RiskLevel,
    RunStatus,
    TurnCloseReason,
)
from intent_platform.domain.execution import ExecutionReceipt
from intent_platform.storage.business_codec import business_document_payload
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    DeliveryProvenance,
    MessageDirection,
)
from intent_platform.storage.errors import (
    IdentityRepositoryError,
    InvalidLookupKey,
    RepositoryContractError,
)
from intent_platform.storage.identity import UserRecord, user_document_payload
from intent_platform.storage.ingress_codec import turn_snapshot_document_payload
from intent_platform.storage.mongo_inspection import MongoRunInspectionRepository
from intent_platform.storage.outbox_codec import (
    outbox_document_payload,
    receipt_document_payload,
)
from intent_platform.storage.outbox_models import (
    ActionOutboxEntry,
    ExecutionReceiptRecord,
)
from intent_platform.storage.run_codec import run_document_payload
from intent_platform.storage.run_models import MalformedRunStorage, RunRecord
from pydantic import ValidationError

from tests.unit.factories import NOW
from tests.unit.test_action_pipeline import _context
from tests.unit.test_invariants import chain, receipt_for
from tests.unit.test_mongo_delivery_outcomes import _receipt as _action_receipt
from tests.unit.test_mongo_runs import _prepared_action
from tests.unit.test_verified_reply_delivery import (
    _context as _direct_context,
)
from tests.unit.test_verified_reply_delivery import (
    _outcome as _direct_outcome,
)
from tests.unit.test_verified_reply_delivery import (
    _verified_fence as _direct_verified_fence,
)

TENANT = "tenant-a"
CONVERSATION = "conversation-1"
USER = "user-1"


class _Collection:
    def __init__(self) -> None:
        self.documents: list[dict[str, Any]] = []
        self.find_one_calls = 0
        self.find_calls = 0

    def find_one(
        self,
        query: Mapping[str, Any],
        *args: object,
        **kwargs: object,
    ) -> dict[str, Any] | None:
        del args, kwargs
        self.find_one_calls += 1
        return next((item for item in self.documents if _matches(item, query)), None)

    def find(
        self,
        query: Mapping[str, Any],
        *,
        sort: list[tuple[str, int]] | None = None,
        limit: int | None = None,
        projection: Mapping[str, object] | None = None,
    ) -> list[dict[str, Any]]:
        del projection
        self.find_calls += 1
        matches = [item for item in self.documents if _matches(item, query)]
        if sort:
            for field, direction in reversed(sort):
                matches.sort(key=lambda item: _sortable(item.get(field)), reverse=direction < 0)
        return matches if limit is None else matches[:limit]


class _Database:
    def __init__(self) -> None:
        self.collections: dict[str, _Collection] = {}

    def __getitem__(self, name: str) -> _Collection:
        return self.collections.setdefault(name, _Collection())


def _sortable(value: object) -> Any:
    return "" if value is None else value


def _matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    for field, expected in query.items():
        if field == "$and":
            if not all(_matches(document, item) for item in expected):
                return False
            continue
        if field == "$or":
            if not any(_matches(document, item) for item in expected):
                return False
            continue
        actual = document.get(field)
        if isinstance(expected, Mapping):
            for operator, boundary in expected.items():
                if operator == "$gt" and not (actual is not None and actual > boundary):
                    return False
                if operator == "$lt" and not (actual is not None and actual < boundary):
                    return False
                if operator == "$in" and actual not in boundary:
                    return False
        elif actual != expected:
            return False
    return True


def _conversation(
    conversation_id: str = CONVERSATION,
    *,
    user_id: str = USER,
    language: str = "ru",
    requires_operator: bool = False,
    revision: int = 4,
    updated_delta: timedelta = timedelta(),
) -> ConversationRecord:
    return ConversationRecord(
        tenant_id=TENANT,
        conversation_id=conversation_id,
        user_id=user_id,
        preferred_language=language,
        revision=revision,
        last_message_sequence=2,
        requires_operator=requires_operator,
        operator_required_at=NOW if requires_operator else None,
        created_at=NOW - timedelta(minutes=5),
        updated_at=NOW + updated_delta,
    )


def _user(
    user_id: str = USER,
    *,
    email: str = "user@example.test",
    tenant_id: str = TENANT,
) -> UserRecord:
    return UserRecord(
        tenant_id=tenant_id,
        user_id=user_id,
        email=email,
        country="PL",
        created_at=NOW - timedelta(minutes=10),
        updated_at=NOW - timedelta(minutes=10),
    )


def _add_user(
    database: _Database,
    user_id: str = USER,
    *,
    email: str = "user@example.test",
    tenant_id: str = TENANT,
) -> None:
    database["users"].documents.append(
        user_document_payload(_user(user_id, email=email, tenant_id=tenant_id))
    )


def _message(sequence: int, *, direction: MessageDirection) -> BusinessMessageRecord:
    return BusinessMessageRecord(
        tenant_id=TENANT,
        message_id=f"message-{sequence}",
        conversation_id=CONVERSATION,
        user_id=USER,
        sequence=sequence,
        direction=direction,
        text=f"сообщение {sequence}",
        language="ru",
        source_event_id=f"event-{sequence}"
        if direction == MessageDirection.INBOUND
        else None,
        created_at=NOW,
    )


def _audit() -> RunAudit:
    command = chain().command
    return RunAudit(
        disposition=ActionPipelineDisposition.ENQUEUED,
        reason_code="commit_fence_intact",
        raw_input="нужен оператор",
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text("model-input"),
        understanding=UnderstandingAudit(outcome="succeeded", language="ru"),
        authorization=AuthorizationAudit(
            proposal_id="proposal-1",
            intent_id=IntentId.BONUS_REQUEST,
            action=ActionName.REQUEST_BONUS,
            risk_level=RiskLevel.MEDIUM,
            decision=AuthorizationDecision.ALLOWED,
            reason_codes=("policy_grant_matched",),
            policy_refs=(DENY_BY_DEFAULT_POLICY_REF,),
            emergency_deny_epoch=0,
            command_id=command.command_id,
        ),
        response_text="Заявка подготовлена.",
    )


def _run_record(*, run_id: str = "run-1", audit: RunAudit | None = None) -> RunRecord:
    context = _context()
    scoped = context.model_copy(update={"run_id": run_id})
    return RunRecord(
        tenant_id=TENANT,
        run_id=run_id,
        conversation_id=scoped.conversation_id,
        turn_id=scoped.turn_id,
        context=scoped,
        fence=ActiveRunFence(
            tenant_id=TENANT,
            conversation_id=scoped.conversation_id,
            turn_id=scoped.turn_id,
            run_id=run_id,
            run_revision=3,
            conversation_revision=scoped.conversation_revision,
            turn_high_watermark=scoped.conversation_revision,
            status=RunStatus.VERIFIED,
        ),
        reason_code="read_only_run_completed",
        audit=audit,
        created_at=NOW,
    )


def _sealed_turn_document(
    *,
    turn_id: str,
    message_ids: tuple[str, ...],
    close_reason: TurnCloseReason = TurnCloseReason.QUIET_WINDOW,
    run_id: str | None = None,
    dead_lettered: bool = False,
    conversation_revision: int = 2,
) -> dict[str, Any]:
    snapshot = TurnSnapshot(
        tenant_id=TENANT,
        conversation_id=CONVERSATION,
        turn_id=turn_id,
        conversation_revision=conversation_revision,
        high_watermark=conversation_revision,
        message_ids=message_ids,
        text=chr(10).join(f"фрагмент {index}" for index in range(1, len(message_ids) + 1)),
        closed_at=NOW,
        close_reason=close_reason,
    )
    document = turn_snapshot_document_payload(snapshot)
    if run_id is not None:
        document["run_id"] = run_id
    if dead_lettered:
        document["dead_lettered_at"] = NOW
        document["last_reason_code"] = "launch_budget_exhausted"
    return document


def _outbox_entry(run_id: str = "run-1") -> ActionOutboxEntry:
    command = chain().command
    return ActionOutboxEntry(
        tenant_id=TENANT,
        run_id=run_id,
        command_id=command.command_id,
        idempotency_key=command.idempotency_key,
        status=OutboxEntryStatus.COMPLETED,
        command=command,
        attempt_count=1,
        available_at=NOW,
        receipt_id="receipt-1",
        last_reason_code="bonus_request_added",
        created_at=NOW,
        updated_at=NOW,
    )


def _receipt_record(
    run_id: str = "run-1",
    *,
    command_id: str | None = None,
) -> ExecutionReceiptRecord:
    command = chain().command
    receipt = receipt_for(command, status=ReceiptStatus.COMPLETED, after_revision=8)
    return ExecutionReceiptRecord(
        tenant_id=TENANT,
        run_id=run_id,
        command_id=command_id or command.command_id,
        receipt_id=receipt.receipt_id,
        idempotency_key=receipt.idempotency_key,
        receipt=receipt,
        created_at=NOW,
    )


def _seeded(*, with_action: bool = False) -> _Database:
    database = _Database()
    _add_user(database)
    database["conversations"].documents.append(
        business_document_payload(_conversation())
    )
    database["messages"].documents.append(
        business_document_payload(_message(1, direction=MessageDirection.INBOUND))
    )
    database["messages"].documents.append(
        business_document_payload(_message(2, direction=MessageDirection.OUTBOUND))
    )
    database["turn_snapshots"].documents.append(
        _sealed_turn_document(
            turn_id=_context().turn_id,
            message_ids=("message-1",),
            run_id="run-1",
        )
    )
    database["runs"].documents.append(run_document_payload(_run_record(audit=_audit())))
    if with_action:
        database["action_commands"].documents.append(
            outbox_document_payload(_outbox_entry())
        )
        database["execution_receipts"].documents.append(
            receipt_document_payload(_receipt_record())
        )
    return database


def _repository(
    database: _Database,
    *,
    tenant_id: str = TENANT,
) -> MongoRunInspectionRepository:
    return MongoRunInspectionRepository(database, tenant_id=tenant_id)  # type: ignore[arg-type]


def _receipt_backed_delivery_records(
    *,
    child_receipt_status: ReceiptStatus | None,
    include_message: bool,
) -> tuple[RunRecord, RunRecord, BusinessMessageRecord | None]:
    _, context, fence, source_command, reply_plan = _prepared_action()
    source_receipt = _action_receipt(source_command, ReceiptStatus.COMPLETED)
    parent_fence = settle_run_from_receipt(
        mark_run_executing(fence, source_command),
        source_command,
        source_receipt,
    )
    parent = RunRecord(
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        conversation_id=context.conversation_id,
        turn_id=context.turn_id,
        context=context,
        fence=parent_fence,
        reason_code=source_receipt.result_code,
        command=source_command,
        reply_plan=reply_plan,
        receipt=source_receipt,
        audit=_audit().model_copy(update={"response_text": reply_plan.text}),
        created_at=NOW,
    )
    prepared = prepare_receipt_backed_delivery(
        context,
        reply_plan,
        source_command,
        source_receipt,
        NOW,
    )
    child_fence = prepared.child_fence
    child_receipt = None
    if child_receipt_status is not None:
        child_receipt = _action_receipt(prepared.command, child_receipt_status)
        child_fence = settle_run_from_receipt(
            mark_run_executing(child_fence, prepared.command),
            prepared.command,
            child_receipt,
        )
    child = RunRecord(
        tenant_id=context.tenant_id,
        run_id=prepared.child_context.run_id,
        conversation_id=context.conversation_id,
        turn_id=prepared.child_context.turn_id,
        context=prepared.child_context,
        fence=child_fence,
        reason_code=(
            child_receipt.result_code
            if child_receipt is not None
            else "receipt_backed_delivery_prepared"
        ),
        command=prepared.command,
        reply_plan=prepared.reply_plan,
        prepared_delivery=prepared,
        receipt=child_receipt,
        receipt_visible_from_sequence=(
            4
            if child_receipt is not None
            and child_receipt.status == ReceiptStatus.COMPLETED
            else None
        ),
        created_at=NOW,
    )
    message = None
    if include_message:
        assert child_receipt is not None
        arguments = prepared.command.arguments
        assert isinstance(arguments, StoreReplyArgs)
        assert arguments.tenant_id == TENANT
        message_id = "message-reply-" + fingerprint_text(
            "\x1f".join((TENANT, prepared.command.idempotency_key))
        )
        message = BusinessMessageRecord(
            tenant_id=TENANT,
            message_id=message_id,
            conversation_id=CONVERSATION,
            user_id=USER,
            sequence=3,
            direction=MessageDirection.OUTBOUND,
            text=arguments.text,
            language=arguments.language,
            delivery_provenance=DeliveryProvenance(
                idempotency_key=prepared.command.idempotency_key,
                content_fingerprint=reply_content_fingerprint(
                    language=arguments.language,
                    text=arguments.text,
                    command_fingerprint=prepared.command.canonical_fingerprint(),
                    deadline_at=prepared.command.deadline_at,
                ),
                minimum_conversation_revision=(
                    prepared.command.revision_fence.expected_conversation_revision
                ),
                before_conversation_revision=(
                    child_receipt.before_conversation_revision
                ),
                after_conversation_revision=child_receipt.after_conversation_revision,
            ),
            created_at=child_receipt.meta.created_at,
        )
    return parent, child, message


def _delivery_database(
    *,
    child_receipt_status: ReceiptStatus | None,
    include_message: bool,
) -> _Database:
    parent, child, message = _receipt_backed_delivery_records(
        child_receipt_status=child_receipt_status,
        include_message=include_message,
    )
    database = _Database()
    _add_user(database)
    database["conversations"].documents.append(
        business_document_payload(_conversation(revision=9))
    )
    database["runs"].documents.extend(
        (run_document_payload(parent), run_document_payload(child))
    )
    if message is not None:
        database["messages"].documents.append(business_document_payload(message))
    return database


def _direct_delivery_database(*, include_message: bool = True) -> _Database:
    context = _direct_context()
    verification, response = _direct_outcome(
        IntentId.GREETING,
        text="Hello. What would you like to know?",
        reason="greeting.acknowledged",
    )
    prepared = prepare_verified_response_delivery(
        context,
        _direct_verified_fence(),
        verification,
        response,
        response.meta.created_at + timedelta(seconds=1),
    )
    assert prepared is not None
    command = prepared.command
    binding = next(
        item
        for item in context.dependency_lock.action_bindings
        if item.binding_ref == command.action_binding_ref
    )
    receipt = ExecutionReceipt(
        meta=ArtifactMeta(
            artifact_id="receipt-direct-store-reply",
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            created_at=command.meta.created_at + timedelta(seconds=1),
        ),
        receipt_id="receipt-direct-store-reply",
        command_ref=command.to_ref(),
        executor_ref=binding.executor_ref,
        action_binding_ref=binding.binding_ref,
        idempotency_key=command.idempotency_key,
        status=ReceiptStatus.COMPLETED,
        before_subject_revision=command.revision_fence.expected_subject_revision,
        after_subject_revision=command.revision_fence.expected_subject_revision,
        before_conversation_revision=(
            command.revision_fence.expected_conversation_revision
        ),
        after_conversation_revision=(
            command.revision_fence.expected_conversation_revision + 1
        ),
        result_code="store_reply_completed",
        reconciliation_required=False,
    )
    settled_fence = settle_run_from_receipt(
        mark_run_executing(prepared.fence, command),
        command,
        receipt,
    )
    audit = RunAudit(
        reason_code="read_only_run_completed",
        raw_input="hello",
        understanding=UnderstandingAudit(outcome="succeeded", language="en"),
        response_text=response.text,
    )
    record = RunRecord(
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        conversation_id=context.conversation_id,
        turn_id=context.turn_id,
        context=context,
        fence=settled_fence,
        reason_code=receipt.result_code,
        command=command,
        reply_plan=prepared.reply_plan,
        verified_delivery=prepared,
        receipt=receipt,
        receipt_visible_from_sequence=4,
        audit=audit,
        created_at=command.meta.created_at,
    )
    database = _Database()
    _add_user(database)
    database["conversations"].documents.append(
        business_document_payload(_conversation(revision=4))
    )
    database["runs"].documents.append(run_document_payload(record))
    if include_message:
        arguments = command.arguments
        assert isinstance(arguments, StoreReplyArgs)
        message = BusinessMessageRecord(
            tenant_id=context.tenant_id,
            message_id="message-reply-"
            + fingerprint_text("\x1f".join((context.tenant_id, command.idempotency_key))),
            conversation_id=context.conversation_id,
            user_id=context.subject_id,
            sequence=3,
            direction=MessageDirection.OUTBOUND,
            text=arguments.text,
            language=arguments.language,
            delivery_provenance=DeliveryProvenance(
                idempotency_key=command.idempotency_key,
                content_fingerprint=reply_content_fingerprint(
                    language=arguments.language,
                    text=arguments.text,
                    command_fingerprint=command.canonical_fingerprint(),
                    deadline_at=command.deadline_at,
                ),
                minimum_conversation_revision=(
                    command.revision_fence.expected_conversation_revision
                ),
                before_conversation_revision=receipt.before_conversation_revision,
                after_conversation_revision=receipt.after_conversation_revision,
            ),
            created_at=receipt.meta.created_at,
        )
        database["messages"].documents.append(business_document_payload(message))
    return database


class ConversationListTests(unittest.TestCase):
    def test_a_page_is_keyset_ordered_and_bounded(self) -> None:
        database = _Database()
        _add_user(database)
        for conversation_id in ("conversation-c", "conversation-a", "conversation-b"):
            database["conversations"].documents.append(
                business_document_payload(_conversation(conversation_id))
            )
        repository = _repository(database)
        spec = ConversationListSpec(
            sort_by=ConversationSortField.CONVERSATION_ID,
            sort_direction=ConversationSortDirection.ASC,
        )

        first = repository.list_conversations(spec=spec, cursor=None, limit=2)
        assert first.next_cursor is not None
        second = repository.list_conversations(
            spec=spec,
            cursor=decode_conversation_cursor(first.next_cursor),
            limit=2,
        )

        self.assertEqual(
            ("conversation-a", "conversation-b"),
            tuple(item.conversation_id for item in first.items),
        )
        self.assertEqual(
            "conversation-b",
            decode_conversation_cursor(first.next_cursor).conversation_id,
        )
        self.assertEqual(
            ("conversation-c",),
            tuple(item.conversation_id for item in second.items),
        )
        self.assertIsNone(second.next_cursor)

    def test_default_order_is_latest_first_with_a_deterministic_tie_break(self) -> None:
        database = _Database()
        _add_user(database)
        for conversation_id, delta in (
            ("conversation-old", timedelta(minutes=-2)),
            ("conversation-z", timedelta(minutes=1)),
            ("conversation-a", timedelta(minutes=1)),
        ):
            database["conversations"].documents.append(
                business_document_payload(
                    _conversation(conversation_id, updated_delta=delta)
                )
            )

        page = _repository(database).list_conversations(
            spec=ConversationListSpec(),
            cursor=None,
            limit=10,
        )

        self.assertEqual(
            ("conversation-z", "conversation-a", "conversation-old"),
            tuple(item.conversation_id for item in page.items),
        )
        self.assertEqual(ConversationSortField.UPDATED_AT, page.sort_by)
        self.assertEqual(ConversationSortDirection.DESC, page.sort_direction)

    def test_updated_at_keyset_walks_ties_in_both_directions_without_duplicates(
        self,
    ) -> None:
        database = _Database()
        _add_user(database)
        for conversation_id, delta in (
            ("conversation-old", timedelta(minutes=-2)),
            ("conversation-z", timedelta(minutes=1)),
            ("conversation-a", timedelta(minutes=1)),
        ):
            database["conversations"].documents.append(
                business_document_payload(
                    _conversation(conversation_id, updated_delta=delta)
                )
            )
        repository = _repository(database)

        for direction, expected in (
            (
                ConversationSortDirection.DESC,
                ("conversation-z", "conversation-a", "conversation-old"),
            ),
            (
                ConversationSortDirection.ASC,
                ("conversation-old", "conversation-a", "conversation-z"),
            ),
        ):
            spec = ConversationListSpec(sort_direction=direction)
            cursor = None
            observed: list[str] = []
            while True:
                page = repository.list_conversations(
                    spec=spec,
                    cursor=cursor,
                    limit=1,
                )
                observed.extend(item.conversation_id for item in page.items)
                if page.next_cursor is None:
                    break
                cursor = decode_conversation_cursor(page.next_cursor)

            self.assertEqual(expected, tuple(observed))
            self.assertEqual(len(observed), len(set(observed)))

    def test_exact_email_resolves_one_tenant_user_and_enriches_the_page(self) -> None:
        database = _Database()
        _add_user(database, "user-a", email="Alice@Example.TEST")
        _add_user(database, "user-b", email="bob@example.test")
        database["conversations"].documents.extend(
            (
                business_document_payload(_conversation(user_id="user-a")),
                business_document_payload(
                    _conversation("conversation-b", user_id="user-b")
                ),
            )
        )

        page = _repository(database).list_conversations(
            spec=ConversationListSpec(email=" alice@example.test "),
            cursor=None,
            limit=10,
        )

        self.assertEqual((CONVERSATION,), tuple(item.conversation_id for item in page.items))
        self.assertEqual("alice@example.test", page.items[0].user_email)
        self.assertEqual(1, database["users"].find_calls)

    def test_unknown_email_and_mismatched_email_user_filter_return_empty_pages(self) -> None:
        database = _seeded()
        repository = _repository(database)

        unknown = repository.list_conversations(
            spec=ConversationListSpec(email="nobody@example.test"),
            cursor=None,
            limit=10,
        )
        mismatched = repository.list_conversations(
            spec=ConversationListSpec(
                email="user@example.test",
                user_id="another-user",
            ),
            cursor=None,
            limit=10,
        )

        self.assertEqual((), unknown.items)
        self.assertEqual((), mismatched.items)

    def test_exact_filters_are_combined_inside_the_tenant_fence(self) -> None:
        database = _Database()
        _add_user(database)
        database["conversations"].documents.extend(
            (
                business_document_payload(
                    _conversation(requires_operator=True, language="pl")
                ),
                business_document_payload(
                    _conversation("conversation-language", language="pl")
                ),
                business_document_payload(
                    _conversation("conversation-operator", requires_operator=True)
                ),
            )
        )

        page = _repository(database).list_conversations(
            spec=ConversationListSpec(
                user_id=USER,
                conversation_id=CONVERSATION,
                requires_operator=True,
                preferred_language="pl",
            ),
            cursor=None,
            limit=10,
        )

        self.assertEqual((CONVERSATION,), tuple(item.conversation_id for item in page.items))

    def test_the_operator_flag_is_visible_in_the_list(self) -> None:
        database = _Database()
        _add_user(database)
        database["conversations"].documents.append(
            business_document_payload(_conversation(requires_operator=True))
        )

        page = _repository(database).list_conversations(
            spec=ConversationListSpec(),
            cursor=None,
            limit=10,
        )

        self.assertTrue(page.items[0].requires_operator)

    def test_another_tenant_sees_nothing(self) -> None:
        page = _repository(_seeded(), tenant_id="tenant-b").list_conversations(
            spec=ConversationListSpec(),
            cursor=None,
            limit=10,
        )

        self.assertEqual((), page.items)

    def test_an_out_of_range_limit_is_refused(self) -> None:
        for limit in (0, 101, True, "10"):
            with self.subTest(limit=limit), self.assertRaises(InvalidLookupKey):
                _repository(_Database()).list_conversations(
                    spec=ConversationListSpec(),
                    cursor=None,
                    limit=limit,  # type: ignore[arg-type]
                )

    def test_cursor_is_rejected_when_tenant_filters_or_sort_change(self) -> None:
        database = _Database()
        _add_user(database)
        for conversation_id in ("conversation-a", "conversation-b"):
            database["conversations"].documents.append(
                business_document_payload(_conversation(conversation_id))
            )
        repository = _repository(database)
        first_spec = ConversationListSpec()
        first = repository.list_conversations(spec=first_spec, cursor=None, limit=1)
        assert first.next_cursor is not None
        cursor = decode_conversation_cursor(first.next_cursor)

        for spec, scoped_repository in (
            (ConversationListSpec(requires_operator=True), repository),
            (
                ConversationListSpec(
                    sort_by=ConversationSortField.CONVERSATION_ID,
                    sort_direction=ConversationSortDirection.ASC,
                ),
                repository,
            ),
            (first_spec, _repository(database, tenant_id="tenant-b")),
        ):
            with self.subTest(spec=spec), self.assertRaises(InvalidLookupKey):
                scoped_repository.list_conversations(
                    spec=spec,
                    cursor=cursor,
                    limit=1,
                )

    def test_application_decodes_and_binds_the_opaque_cursor_before_storage(self) -> None:
        database = _Database()
        _add_user(database)
        for conversation_id in ("conversation-a", "conversation-b"):
            database["conversations"].documents.append(
                business_document_payload(_conversation(conversation_id))
            )
        service = RunInspectionApplicationService(
            repository_factory=lambda tenant_id: _repository(
                database,
                tenant_id=tenant_id,
            )
        )
        spec = ConversationListSpec(
            sort_by=ConversationSortField.CONVERSATION_ID,
            sort_direction=ConversationSortDirection.ASC,
        )
        first = service.list_conversations(
            tenant_id=TENANT,
            spec=spec,
            cursor=None,
            limit=1,
        )
        assert first.next_cursor is not None

        second = service.list_conversations(
            tenant_id=TENANT,
            spec=spec,
            cursor=first.next_cursor,
            limit=1,
        )

        self.assertEqual("conversation-b", second.items[0].conversation_id)
        for tenant_id, changed_spec, token in (
            ("tenant-b", spec, first.next_cursor),
            (TENANT, ConversationListSpec(requires_operator=True), first.next_cursor),
            (TENANT, spec, "not_a_real_cursor"),
        ):
            with self.subTest(tenant_id=tenant_id, spec=changed_spec), self.assertRaises(
                RunInspectionRejected
            ):
                service.list_conversations(
                    tenant_id=tenant_id,
                    spec=changed_spec,
                    cursor=token,
                    limit=1,
                )

    def test_email_enrichment_is_one_bounded_batch_not_n_plus_one(self) -> None:
        database = _Database()
        for index in range(3):
            user_id = f"user-{index}"
            _add_user(database, user_id, email=f"user{index}@example.test")
            database["conversations"].documents.append(
                business_document_payload(
                    _conversation(f"conversation-{index}", user_id=user_id)
                )
            )

        page = _repository(database).list_conversations(
            spec=ConversationListSpec(),
            cursor=None,
            limit=10,
        )

        self.assertEqual(3, len(page.items))
        self.assertEqual(1, database["users"].find_calls)

    def test_a_missing_or_cross_tenant_user_identity_fails_closed(self) -> None:
        missing = _Database()
        missing["conversations"].documents.append(
            business_document_payload(_conversation())
        )
        crossed = _Database()
        crossed["conversations"].documents.append(
            business_document_payload(_conversation())
        )
        # A broken provider double returning another tenant must still be rejected
        # by the adapter after the tenant-fenced query.
        crossed["users"].documents.append(
            user_document_payload(_user(tenant_id="tenant-b"))
        )

        with self.assertRaises(RepositoryContractError):
            _repository(missing).list_conversations(
                spec=ConversationListSpec(), cursor=None, limit=10
            )
        # A normal collection will filter the other tenant, producing the same
        # missing-reference failure without exposing its email.
        with self.assertRaises(RepositoryContractError):
            _repository(crossed).list_conversations(
                spec=ConversationListSpec(), cursor=None, limit=10
            )


class ConversationDetailTests(unittest.TestCase):
    def test_messages_and_runs_are_assembled_in_order(self) -> None:
        detail = _repository(_seeded()).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        self.assertEqual(CONVERSATION, detail.conversation.conversation_id)
        self.assertEqual("user@example.test", detail.conversation.user_email)
        self.assertEqual((1, 2), tuple(item.sequence for item in detail.messages))
        self.assertEqual(
            ("inbound", "outbound"),
            tuple(item.direction for item in detail.messages),
        )
        self.assertEqual(("run-1",), tuple(item.run_id for item in detail.runs))
        self.assertEqual(
            ActionPipelineDisposition.ENQUEUED,
            detail.runs[0].action,
        )
        self.assertFalse(detail.messages_has_more)
        self.assertFalse(detail.turns_has_more)
        self.assertFalse(detail.runs_has_more)

    def test_each_detail_section_reports_its_bounded_50_item_window(self) -> None:
        database = _Database()
        _add_user(database)
        conversation = _conversation().model_copy(
            update={"last_message_sequence": 51, "revision": 51}
        )
        database["conversations"].documents.append(
            business_document_payload(conversation)
        )
        for index in range(1, 52):
            message_id = f"message-{index}"
            run_id = f"run-{index:03d}"
            database["messages"].documents.append(
                business_document_payload(
                    _message(index, direction=MessageDirection.INBOUND)
                )
            )
            database["turn_snapshots"].documents.append(
                _sealed_turn_document(
                    turn_id=f"turn-{index:03d}",
                    message_ids=(message_id,),
                    run_id=run_id,
                    conversation_revision=index,
                )
            )
            database["runs"].documents.append(
                run_document_payload(_run_record(run_id=run_id))
            )

        detail = _repository(database).get_conversation(
            conversation_id=CONVERSATION
        )

        assert detail is not None
        self.assertEqual(50, len(detail.messages))
        self.assertEqual(50, len(detail.turns))
        self.assertEqual(50, len(detail.runs))
        self.assertTrue(detail.messages_has_more)
        self.assertTrue(detail.turns_has_more)
        self.assertTrue(detail.runs_has_more)
        self.assertEqual(50, detail.messages[-1].sequence)
        self.assertEqual("turn-050", detail.turns[-1].turn_id)
        self.assertEqual("run-050", detail.runs[-1].run_id)
        self.assertEqual(1, database["messages"].find_calls)
        self.assertEqual(1, database["turn_snapshots"].find_calls)
        self.assertEqual(1, database["runs"].find_calls)

    def test_a_run_carries_the_answer_it_composed(self) -> None:
        detail = _repository(_seeded()).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        # Composed, not delivered: nothing proposes store_reply, so this text is
        # the run's own output and never evidence that a message was sent.
        self.assertEqual("Заявка подготовлена.", detail.runs[0].response_text)

    def test_a_run_without_an_audit_composed_nothing_to_show(self) -> None:
        database = _Database()
        _add_user(database)
        database["conversations"].documents.append(
            business_document_payload(_conversation())
        )
        database["runs"].documents.append(run_document_payload(_run_record()))

        detail = _repository(database).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        self.assertIsNone(detail.runs[0].response_text)

    def test_delivery_requires_a_completed_receipt_and_its_exact_stored_reply(self) -> None:
        detail = _repository(
            _delivery_database(
                child_receipt_status=ReceiptStatus.COMPLETED,
                include_message=True,
            )
        ).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        parent = next(item for item in detail.runs if item.turn_id == "turn-1")
        self.assertEqual("delivered", parent.delivery.status)
        self.assertIsNotNone(parent.delivery.receipt_id)
        self.assertIsNotNone(parent.delivery.message_id)
        self.assertEqual(parent.response_text, parent.delivery.text)
        self.assertEqual(3, parent.delivery.message_sequence)

    def test_direct_verified_reply_uses_its_own_run_id_as_exact_delivery_proof(self) -> None:
        detail = _repository(_direct_delivery_database()).get_conversation(
            conversation_id=CONVERSATION
        )

        assert detail is not None
        self.assertEqual(1, len(detail.runs))
        run = detail.runs[0]
        self.assertEqual("delivered", run.delivery.status)
        self.assertEqual(run.run_id, run.delivery.child_run_id)
        self.assertEqual("receipt-direct-store-reply", run.delivery.receipt_id)
        self.assertEqual("Hello. What would you like to know?", run.delivery.text)
        self.assertEqual(3, run.delivery.message_sequence)

    def test_a_completed_receipt_without_the_exact_message_is_missing_not_delivered(
        self,
    ) -> None:
        detail = _repository(
            _delivery_database(
                child_receipt_status=ReceiptStatus.COMPLETED,
                include_message=False,
            )
        ).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        parent = next(item for item in detail.runs if item.turn_id == "turn-1")
        self.assertEqual("missing", parent.delivery.status)
        self.assertEqual("delivery_message_proof_missing", parent.delivery.reason_code)
        self.assertIsNone(parent.delivery.text)
        self.assertIsNone(parent.delivery.message_id)

    def test_matching_text_with_other_provenance_is_not_delivery_proof(self) -> None:
        database = _delivery_database(
            child_receipt_status=ReceiptStatus.COMPLETED,
            include_message=True,
        )
        provenance = database["messages"].documents[0]["delivery_provenance"]
        assert isinstance(provenance, dict)
        provenance["idempotency_key"] = "other-delivery-key"

        detail = _repository(database).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        parent = next(item for item in detail.runs if item.turn_id == "turn-1")
        self.assertEqual("missing", parent.delivery.status)
        self.assertIsNone(parent.delivery.text)

    def test_a_mismatched_content_fingerprint_is_not_delivery_proof(self) -> None:
        database = _delivery_database(
            child_receipt_status=ReceiptStatus.COMPLETED,
            include_message=True,
        )
        provenance = database["messages"].documents[0]["delivery_provenance"]
        assert isinstance(provenance, dict)
        provenance["content_fingerprint"] = fingerprint_text("another reply payload")

        detail = _repository(database).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        parent = next(item for item in detail.runs if item.turn_id == "turn-1")
        self.assertEqual("missing", parent.delivery.status)
        self.assertEqual("delivery_message_proof_missing", parent.delivery.reason_code)
        self.assertIsNone(parent.delivery.text)

    def test_delivery_projection_uses_a_fixed_batch_query_budget(self) -> None:
        database = _delivery_database(
            child_receipt_status=ReceiptStatus.COMPLETED,
            include_message=True,
        )

        detail = _repository(database).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        self.assertEqual(2, database["runs"].find_calls)
        self.assertEqual(0, database["runs"].find_one_calls)
        self.assertEqual(2, database["messages"].find_calls)
        self.assertEqual(0, database["messages"].find_one_calls)
        total_reads = sum(
            collection.find_calls + collection.find_one_calls
            for collection in database.collections.values()
        )
        self.assertEqual(7, total_reads)

    def test_a_delivery_child_without_a_receipt_is_pending_even_if_text_was_composed(
        self,
    ) -> None:
        detail = _repository(
            _delivery_database(
                child_receipt_status=None,
                include_message=False,
            )
        ).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        parent = next(item for item in detail.runs if item.turn_id == "turn-1")
        self.assertIsNotNone(parent.response_text)
        self.assertEqual("pending", parent.delivery.status)
        self.assertIsNotNone(parent.delivery.child_run_id)
        self.assertIsNone(parent.delivery.receipt_id)
        self.assertIsNone(parent.delivery.text)

    def test_a_failed_store_reply_receipt_is_reported_without_message_content(self) -> None:
        detail = _repository(
            _delivery_database(
                child_receipt_status=ReceiptStatus.FAILED,
                include_message=False,
            )
        ).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        parent = next(item for item in detail.runs if item.turn_id == "turn-1")
        self.assertEqual("failed", parent.delivery.status)
        self.assertIsNotNone(parent.delivery.receipt_id)
        self.assertIsNone(parent.delivery.message_id)
        self.assertIsNone(parent.delivery.text)

    def test_a_turn_says_which_messages_it_folded_and_why_it_stopped(self) -> None:
        detail = _repository(_seeded()).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        turn = detail.turns[0]
        self.assertEqual(("message-1",), turn.message_ids)
        self.assertEqual(TurnCloseReason.QUIET_WINDOW, turn.close_reason)
        self.assertEqual("run-1", turn.run_id)
        self.assertFalse(turn.dead_lettered)

    def test_two_fragments_inside_one_turn_are_reported_as_one_turn(self) -> None:
        database = _Database()
        _add_user(database)
        database["conversations"].documents.append(
            business_document_payload(_conversation())
        )
        database["turn_snapshots"].documents.append(
            _sealed_turn_document(
                turn_id="turn-folded",
                message_ids=("message-1", "message-2"),
                run_id="run-1",
            )
        )

        detail = _repository(database).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        # Two messages, one turn, one run - which is exactly the thing a
        # transcript alone cannot show.
        self.assertEqual(1, len(detail.turns))
        self.assertEqual(("message-1", "message-2"), detail.turns[0].message_ids)

    def test_a_turn_still_waiting_for_its_run_names_none(self) -> None:
        database = _Database()
        _add_user(database)
        database["conversations"].documents.append(
            business_document_payload(_conversation())
        )
        database["turn_snapshots"].documents.append(
            _sealed_turn_document(turn_id="turn-pending", message_ids=("message-1",))
        )

        detail = _repository(database).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        self.assertIsNone(detail.turns[0].run_id)
        self.assertFalse(detail.turns[0].dead_lettered)

    def test_a_retired_turn_says_so_instead_of_waiting_forever(self) -> None:
        database = _Database()
        _add_user(database)
        database["conversations"].documents.append(
            business_document_payload(_conversation())
        )
        database["turn_snapshots"].documents.append(
            _sealed_turn_document(
                turn_id="turn-retired",
                message_ids=("message-1",),
                dead_lettered=True,
            )
        )

        detail = _repository(database).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        self.assertTrue(detail.turns[0].dead_lettered)
        self.assertIsNone(detail.turns[0].run_id)

    def test_another_tenants_turn_never_reaches_the_transcript(self) -> None:
        database = _seeded()
        stray = _sealed_turn_document(turn_id="turn-stray", message_ids=("message-9",))
        stray["tenant_id"] = "tenant-b"
        database["turn_snapshots"].documents.append(stray)

        detail = _repository(database).get_conversation(conversation_id=CONVERSATION)

        assert detail is not None
        self.assertEqual(
            (_context().turn_id,),
            tuple(turn.turn_id for turn in detail.turns),
        )

    def test_an_unknown_conversation_is_absent_not_an_error(self) -> None:
        self.assertIsNone(
            _repository(_seeded()).get_conversation(conversation_id="conversation-9")
        )

    def test_a_conversation_of_another_tenant_is_absent(self) -> None:
        self.assertIsNone(
            _repository(_seeded(), tenant_id="tenant-b").get_conversation(
                conversation_id=CONVERSATION
            )
        )


class RunInspectionTests(unittest.TestCase):
    def test_a_run_separates_every_stage_the_operator_must_tell_apart(self) -> None:
        inspection = _repository(_seeded(with_action=True)).get_run(run_id="run-1")

        assert inspection is not None
        self.assertEqual("run-1", inspection.run_id)
        self.assertEqual(RunStatus.VERIFIED, inspection.status)
        assert inspection.audit is not None
        self.assertEqual("нужен оператор", inspection.audit.raw_input)
        self.assertEqual("succeeded", inspection.audit.understanding.outcome)
        self.assertEqual(1, len(inspection.commands))
        self.assertEqual(ActionName.REQUEST_BONUS, inspection.commands[0].action)
        self.assertEqual(1, len(inspection.receipts))
        self.assertEqual(ReceiptStatus.COMPLETED, inspection.receipts[0].status)
        self.assertEqual(8, inspection.receipts[0].after_subject_revision)

    def test_a_run_without_an_action_shows_no_commands(self) -> None:
        inspection = _repository(_seeded()).get_run(run_id="run-1")

        assert inspection is not None
        self.assertEqual((), inspection.commands)
        self.assertEqual((), inspection.receipts)

    def test_a_run_written_before_the_audit_existed_still_opens(self) -> None:
        database = _Database()
        database["runs"].documents.append(run_document_payload(_run_record(audit=None)))

        inspection = _repository(database).get_run(run_id="run-1")

        assert inspection is not None
        self.assertIsNone(inspection.audit)
        self.assertEqual("read_only_run_completed", inspection.reason_code)

    def test_a_receipt_without_its_command_fails_closed(self) -> None:
        database = _seeded()
        # A receipt with no command would let the inspector imply a mutation
        # this run never commanded.
        database["execution_receipts"].documents.append(
            receipt_document_payload(_receipt_record())
        )

        with self.assertRaises(RepositoryContractError):
            _repository(database).get_run(run_id="run-1")

    def test_a_ledger_among_the_runs_says_what_it_is(self) -> None:
        # Older databases kept model-call ledgers in this collection. Decoding
        # one as a damaged run record sends the reader after the wrong thing.
        database = _seeded()
        database["runs"].documents.append(
            {
                "tenant_id": TENANT,
                "run_id": "run-1",
                "conversation_id": CONVERSATION,
                "turn_id": "turn-1",
                "budget_schema_version": "1.0",
                "model_call_reservations": [],
                "created_at": NOW,
            }
        )

        with self.assertRaises(MalformedRunStorage) as raised:
            _repository(database).get_conversation(conversation_id=CONVERSATION)

        self.assertIn("ledger", str(raised.exception))
        self.assertIn("mongo-migrate-run-budgets", str(raised.exception))

    def test_an_unknown_run_is_absent_not_an_error(self) -> None:
        self.assertIsNone(_repository(_seeded()).get_run(run_id="run-9"))

    def test_a_run_of_another_tenant_is_absent(self) -> None:
        self.assertIsNone(
            _repository(_seeded(), tenant_id="tenant-b").get_run(run_id="run-1")
        )

    def test_a_turn_still_names_a_run_whose_record_was_lost(self) -> None:
        """The evidence that a run existed outlives the record of what it did."""

        database = _seeded()
        database["runs"].documents.clear()
        repository = _repository(database)

        self.assertIsNone(repository.get_run(run_id="run-1"))
        self.assertTrue(repository.run_was_launched(run_id="run-1"))

    def test_an_identifier_no_turn_names_was_never_launched(self) -> None:
        self.assertFalse(_repository(_seeded()).run_was_launched(run_id="run-invented"))

    def test_another_tenants_launched_run_stays_invisible(self) -> None:
        self.assertFalse(
            _repository(_seeded(), tenant_id="tenant-b").run_was_launched(run_id="run-1")
        )

    def test_malformed_storage_fails_closed(self) -> None:
        database = _seeded()
        database["runs"].documents[0]["reason_code"] = ""

        with self.assertRaises(MalformedRunStorage):
            _repository(database).get_run(run_id="run-1")


class InspectionContractTests(unittest.TestCase):
    def test_provider_failure_is_translated_by_the_mongo_adapter(self) -> None:
        class FailingCollection:
            def find_one(self, query: Mapping[str, Any]) -> None:
                del query
                raise ConnectionError("provider details")

            def find(self, query: Mapping[str, Any], **kwargs: object) -> None:
                del query, kwargs
                raise ConnectionError("provider details")

        class FailingDatabase:
            def __getitem__(self, name: str) -> FailingCollection:
                del name
                return FailingCollection()

        repository = MongoRunInspectionRepository(
            FailingDatabase(),  # type: ignore[arg-type]
            tenant_id=TENANT,
        )

        with self.assertRaises(IdentityRepositoryError):
            repository.list_conversations(
                spec=ConversationListSpec(),
                cursor=None,
                limit=10,
            )
        with self.assertRaises(IdentityRepositoryError):
            repository.get_run(run_id="run-1")

    def test_non_delivered_states_cannot_expose_message_content(self) -> None:
        with self.assertRaises(ValidationError):
            ReplyDeliverySummary(
                status=ReplyDeliveryStatus.PENDING,
                reason_code="store_reply_pending",
                text="unproven text",
            )
        with self.assertRaises(ValidationError):
            ReplyDeliverySummary(
                status=ReplyDeliveryStatus.DELIVERED,
                reason_code="reply_stored",
            )

    def test_has_more_cannot_claim_an_incomplete_bounded_window(self) -> None:
        detail = _repository(_seeded()).get_conversation(
            conversation_id=CONVERSATION
        )
        assert detail is not None

        payload = detail.model_dump(mode="python")
        payload["messages_has_more"] = True
        with self.assertRaises(ValidationError):
            ConversationDetail.model_validate(payload)

    def test_a_page_must_stay_ordered_and_single_tenant(self) -> None:
        summaries = _repository(_seeded()).list_conversations(
            spec=ConversationListSpec(),
            cursor=None,
            limit=10,
        )
        first = summaries.items[0]

        with self.assertRaises(ValidationError):
            ConversationPage(
                tenant_id=TENANT,
                items=(first, first),
                sort_by=summaries.sort_by,
                sort_direction=summaries.sort_direction,
            )
        with self.assertRaises(ValidationError):
            ConversationPage(
                tenant_id="tenant-b",
                items=(first,),
                sort_by=summaries.sort_by,
                sort_direction=summaries.sort_direction,
            )

    def test_a_receipt_must_attest_a_command_of_this_run(self) -> None:
        inspection = _repository(_seeded(with_action=True)).get_run(run_id="run-1")
        assert inspection is not None

        with self.assertRaises(ValidationError):
            RunInspection(
                tenant_id=TENANT,
                run_id="run-1",
                conversation_id=CONVERSATION,
                turn_id="turn-1",
                status=RunStatus.VERIFIED,
                reason_code="read_only_run_completed",
                created_at=NOW,
                commands=(),
                receipts=inspection.receipts,
            )


if __name__ == "__main__":
    unittest.main()
