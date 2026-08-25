from __future__ import annotations

from intent_platform.application.action_executors import reply_content_fingerprint
from intent_platform.domain.base import fingerprint_text
from intent_platform.domain.decisions import StoreReplyArgs
from intent_platform.domain.enums import ActionName, ReceiptStatus
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    MessageDirection,
)
from intent_platform.storage.run_models import RunRecord


def matches_completed_store_reply(
    *,
    run: RunRecord,
    message: BusinessMessageRecord,
    tenant_id: str,
    visible_by_sequence: int | None = None,
) -> bool:
    """Return whether a message has the exact durable StoreReply proof chain.

    A delivery provenance document is only a pointer.  Authority comes from a
    matching StoreReply command and its completed receipt on the persisted run.
    ``visible_by_sequence`` makes historical reads stable across retries. New
    StoreReply runs carry a Mongo-serialized visibility fence. Legacy completed
    v2 records predate that field and use the message's next sequence as an
    explicit compatibility fence; all newly persisted receipts use the stronger
    transactional value.
    """

    command = run.command
    receipt = run.receipt
    if (
        command is None
        or receipt is None
        or command.action != ActionName.STORE_REPLY
        or receipt.status != ReceiptStatus.COMPLETED
    ):
        return False
    arguments = command.arguments
    if not isinstance(arguments, StoreReplyArgs):
        return False
    provenance = message.delivery_provenance
    expected_message_id = "message-reply-" + fingerprint_text(
        "\x1f".join((tenant_id, command.idempotency_key))
    )
    expected_fingerprint = reply_content_fingerprint(
        language=arguments.language,
        text=arguments.text,
        command_fingerprint=command.canonical_fingerprint(),
        deadline_at=command.deadline_at,
    )
    proof_visible_from = run.receipt_visible_from_sequence
    if proof_visible_from is None:
        proof_visible_from = message.sequence + 1
    return not (
        run.tenant_id != tenant_id
        or arguments.tenant_id != tenant_id
        or arguments.conversation_id != run.conversation_id
        or message.tenant_id != tenant_id
        or message.message_id != expected_message_id
        or message.conversation_id != run.conversation_id
        or message.user_id != run.context.subject_id
        or message.direction != MessageDirection.OUTBOUND
        or message.text != arguments.text
        or message.language != arguments.language
        or message.created_at != receipt.meta.created_at
        or (
            run.receipt_visible_from_sequence is not None
            and run.receipt_visible_from_sequence <= message.sequence
        )
        or (
            visible_by_sequence is not None
            and proof_visible_from > visible_by_sequence
        )
        or provenance is None
        or provenance.idempotency_key != command.idempotency_key
        or provenance.content_fingerprint != expected_fingerprint
        or provenance.minimum_conversation_revision
        != command.revision_fence.expected_conversation_revision
        or provenance.before_conversation_revision
        != receipt.before_conversation_revision
        or provenance.after_conversation_revision
        != receipt.after_conversation_revision
    )
