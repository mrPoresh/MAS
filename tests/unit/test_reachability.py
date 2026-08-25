"""Prove that published capabilities are reachable through production paths.

Action reachability is behavioural: a published capability is green only when
the production readers, deterministic verifier, pipeline, or delivery builder
can actually prepare its command. Static enum membership cannot prove wiring.
The remaining storage and infrastructure inventories still document deliberate
reservations that sit outside an in-process behavioural path.
"""

from __future__ import annotations

import ast
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from intent_platform.application.action_commit import (
    ActionCommitGate,
    ActivationState,
)
from intent_platform.application.action_pipeline import (
    ActionPipeline,
    ActionPipelineDisposition,
)
from intent_platform.application.action_proposer import ActionProposer
from intent_platform.application.clarification_handoff import (
    build_clarification_handoff_material,
)
from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    action_scenario_ref,
    default_action_dependency_lock,
    default_action_policy_catalog,
)
from intent_platform.application.default_read_only_scenario import (
    DEFAULT_POLICY_REF,
    DEFAULT_VERIFIER_REF,
    HISTORY_TOOL_REF,
)
from intent_platform.application.policy_engine import (
    DenyByDefaultPolicyEngine,
    StaticEmergencyDeny,
)
from intent_platform.application.read_only_verifier import (
    DeterministicReadOnlyVerifier,
)
from intent_platform.application.reply_delivery import (
    build_reply_plan,
    prepare_receipt_backed_delivery,
)
from intent_platform.domain.assembly import (
    ActiveRunFence,
    ClarificationEpisodeState,
    commit_clarification_transition,
)
from intent_platform.domain.base import ArtifactMeta, fingerprint_text
from intent_platform.domain.context import RunContext
from intent_platform.domain.decisions import MarkOperatorRequiredArgs
from intent_platform.domain.enums import (
    ActionName,
    IntentId,
    ReceiptStatus,
    RunStatus,
    SemanticStatus,
)
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.read_outcomes import AuthoritativeVersionMap
from intent_platform.storage.business_models import (
    BusinessMessageRecord,
    ConversationRecord,
    DocumentRecord,
    PayoutRecord,
    PromotionRecord,
)
from intent_platform.storage.evidence_readers import ScopedEvidenceReader
from intent_platform.storage.fixtures import deterministic_business_seed
from intent_platform.storage.identity import UserRecord, UserRecordPage
from intent_platform.worker.action_path import EMERGENCY_DENY_EPOCH

from tests.unit.factories import NOW

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_PACKAGE_ROOT = _REPOSITORY_ROOT / "apps" / "backend" / "src" / "intent_platform"
_INDEX_MANIFEST = _REPOSITORY_ROOT / "infra" / "mongo" / "index-manifest.json"

# Collections the bootstrap creates that no application code touches.
_RESERVED_COLLECTIONS: dict[str, str] = {
    "idempotency_records": (
        "Written and read only by infra/mongo/smoke.js to prove a transaction "
        "commits. Real command idempotency lives in action_commands and "
        "execution_receipts, which carry their own unique keys."
    ),
}

# Public methods on public Mongo classes that nothing else in the package calls.
_UNREACHED_STORAGE_METHODS: dict[str, str] = {
    "MongoBusinessReadRepository.active_bonus_catalog": (
        "M-01 exposes a tested tenant-scoped catalog reader, but no scenario "
        "consumes it yet: wiring it into bonus_eligibility would incorrectly "
        "turn descriptive catalog data into an eligibility grant."
    ),
    "MongoUserIdentityRepository.ensure_indexes": (
        "Called by the bootstrap scripts outside this package, not by a request."
    ),
    "MongoSeedSummary.render": (
        "Called by the seed script outside this package to print its summary."
    ),
    "MongoRunBudget.reserved_calls": (
        "Read-only accessor over the ledger, used by tests and by operators "
        "reading the collection directly."
    ),
    "MongoIngressRepository.renew_event_lease": (
        "Lease renewal for a long assembly tick. A tick is far shorter than the "
        "lease today, so nothing renews it; leaving this unwired is a choice, "
        "not an oversight."
    ),
    "MongoIngressRepository.renew_candidate_lease": (
        "Same as renew_event_lease, for the turn candidate lease."
    ),
    "MongoIngressRepository.load_inbound_messages": (
        "Reads a turn's messages directly. The worker gets them through "
        "apply_leased_event instead, which also advances the candidate."
    ),
}

# Constants standing in for a source that does not exist yet. The value is not
# asserted - the point is that the inventory names every such stand-in.
_KNOWN_STUBS: dict[str, str] = {
    "worker.action_path.EMERGENCY_DENY_EPOCH": (
        "No live emergency deny source exists. The policy engine and the commit "
        "boundary must agree on an epoch, so both read this one constant. "
        "Invariant 11 of the manifest is structurally ready and operationally "
        "inert until a real source replaces it."
    ),
}

_VALIDATOR_DECORATORS = frozenset(
    {"model_validator", "field_validator", "property", "classmethod", "staticmethod"}
)


def _package_sources() -> dict[Path, str]:
    return {path: path.read_text(encoding="utf-8") for path in sorted(_PACKAGE_ROOT.rglob("*.py"))}


def _decorator_names(node: ast.FunctionDef) -> set[str]:
    names: set[str] = set()
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Name):
            names.add(target.id)
        elif isinstance(target, ast.Attribute):
            names.add(target.attr)
    return names


def _public_mongo_methods() -> dict[str, Path]:
    """Every public method on a public class in the Mongo storage adapters."""

    found: dict[str, Path] = {}
    for path in sorted((_PACKAGE_ROOT / "storage").glob("mongo_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef) or node.name.startswith("_"):
                continue
            for item in node.body:
                if not isinstance(item, ast.FunctionDef) or item.name.startswith("_"):
                    continue
                if _decorator_names(item) & _VALIDATOR_DECORATORS:
                    continue
                found[f"{node.name}.{item.name}"] = path
    return found


class _Identity:
    def __init__(self, user: UserRecord) -> None:
        self._user = user

    @property
    def tenant_id(self) -> str:
        return self._user.tenant_id

    def create(self, user: UserRecord) -> UserRecord:
        raise NotImplementedError

    def get_active_by_id(self, user_id: str) -> UserRecord:
        if user_id != self._user.user_id:
            raise LookupError(user_id)
        return self._user

    def get_active_by_email(self, email: str) -> UserRecord:
        if email != self._user.email:
            raise LookupError(email)
        return self._user

    def list_page(
        self,
        *,
        after_user_id: str | None,
        limit: int,
    ) -> UserRecordPage:
        del after_user_id, limit
        return UserRecordPage(tenant_id=self.tenant_id, items=(self._user,))


class _HistoryReads:
    def __init__(
        self,
        conversation: ConversationRecord,
        messages: tuple[BusinessMessageRecord, ...],
    ) -> None:
        self._conversation = conversation
        self._messages = messages

    @property
    def tenant_id(self) -> str:
        return self._conversation.tenant_id

    def eligible_promotions(
        self,
        *,
        country: str,
        language: str,
        observed_at: datetime,
        limit: int,
    ) -> tuple[PromotionRecord, ...]:
        del country, language, observed_at, limit
        return ()

    def latest_payout(self, *, user_id: str) -> PayoutRecord | None:
        del user_id
        return None

    def document_statuses(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[DocumentRecord, ...]:
        del user_id, limit
        return ()

    def recent_conversations(
        self,
        *,
        user_id: str,
        limit: int,
    ) -> tuple[ConversationRecord, ...]:
        del limit
        if user_id != self._conversation.user_id:
            return ()
        return (self._conversation,)

    def messages(
        self,
        *,
        conversation_id: str,
        user_id: str,
        limit: int,
    ) -> tuple[BusinessMessageRecord, ...]:
        del limit
        return tuple(
            message
            for message in self._messages
            if message.conversation_id == conversation_id and message.user_id == user_id
        )


class _Activation:
    def read_activation(self, context: RunContext) -> ActivationState:
        return ActivationState(
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            subject_id=context.subject_id,
            conversation_revision=context.conversation_revision,
            subject_revision=context.subject_revision,
            emergency_deny_epoch=0,
            scenario_active=True,
            subject_active=True,
            observed_at=NOW,
        )


def _acting_context(
    *,
    conversation_revision: int | None = None,
    turn_id: str = "turn-reachability-1",
) -> RunContext:
    tenant = deterministic_business_seed().tenants[0]
    user = tenant.users[0]
    conversation = tenant.conversations[0]
    lock = default_action_dependency_lock()
    return RunContext(
        tenant_id=tenant.tenant_id,
        subject_id=user.user_id,
        conversation_id=conversation.conversation_id,
        turn_id=turn_id,
        turn_fingerprint=fingerprint_text(f"reachability:{turn_id}"),
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text("model-input"),
        run_id=f"run-{turn_id}",
        conversation_revision=(
            conversation.revision if conversation_revision is None else conversation_revision
        ),
        subject_revision=user.revision,
        scenario_ref=action_scenario_ref(),
        dependency_lock=lock,
        deadline_at=NOW + timedelta(seconds=30),
    )


def _artifact_meta(
    context: RunContext,
    artifact_id: str,
    *,
    created_at: datetime = NOW,
) -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id=context.tenant_id,
        run_id=context.run_id,
        created_at=created_at,
    )


def _understanding(context: RunContext, intent_id: IntentId) -> UnderstandingResult:
    hypothesis = IntentHypothesis(
        meta=_artifact_meta(context, f"hypothesis-{intent_id.value}"),
        intent_id=intent_id,
        confidence=1.0,
        explicit_action_requested=True,
    )
    return UnderstandingResult(
        meta=_artifact_meta(
            context, f"understanding-{intent_id.value}"
        ).model_copy(update={"schema_version": "2.0"}),
        turn_fingerprint=context.turn_fingerprint,
        model_input_fingerprint=fingerprint_text("model-input"),
        language="en",
        semantic_status=SemanticStatus.COMPLETE,
        intents=(hypothesis,),
        model_profile_ref=context.dependency_lock.model_profile,
        prompt_ref=context.dependency_lock.prompt_bundle,
    )


def _pipeline() -> ActionPipeline:
    catalog = default_action_policy_catalog("tenant-a")
    return ActionPipeline(
        proposer=ActionProposer(catalog=catalog),
        engine=DenyByDefaultPolicyEngine(
            deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
            catalog=catalog,
            emergency=StaticEmergencyDeny(),
        ),
        gate=ActionCommitGate(activation=_Activation()),
    )


def _active_run(context: RunContext) -> ActiveRunFence:
    return ActiveRunFence(
        tenant_id=context.tenant_id,
        conversation_id=context.conversation_id,
        turn_id=context.turn_id,
        run_id=context.run_id,
        run_revision=3,
        conversation_revision=context.conversation_revision,
        turn_high_watermark=context.conversation_revision,
        status=RunStatus.VERIFIED,
    )


def _operator_path(intent_id: IntentId):
    context = _acting_context()
    understanding = _understanding(context, intent_id)
    tenant = deterministic_business_seed().tenants[0]
    user = tenant.users[0]
    conversation = tenant.conversations[0]
    messages = tuple(
        message
        for message in tenant.messages
        if message.conversation_id == conversation.conversation_id
    )
    history = ScopedEvidenceReader(
        _Identity(user),
        _HistoryReads(conversation, messages),
        source_ref=HISTORY_TOOL_REF,
    ).read_recent_history(context, intent_id=intent_id, observed_at=NOW)
    verified = DeterministicReadOnlyVerifier(
        verifier_ref=DEFAULT_VERIFIER_REF,
        policy_refs=(DEFAULT_POLICY_REF,),
        ).verify(
            context,
            understanding,
        (history,),
        AuthoritativeVersionMap(
            tenant_id=context.tenant_id,
            run_id=context.run_id,
            revisions=(),
        ),
        now=NOW,
    )
    outcome = _pipeline().run(
        context,
        verified.verification,
        history.items,
        understanding=understanding,
        active_run=_active_run(context),
        now=NOW,
    )
    return context, verified, outcome


def _third_clarification(context: RunContext):
    current = ClarificationEpisodeState()
    transition = None
    for revision in range(1, 4):
        _, transition = commit_clarification_transition(
            tenant_id=context.tenant_id,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id if revision == 3 else f"turn-clarification-{revision}",
            counted_revision=revision,
            current=current,
            started_at=NOW - timedelta(seconds=10),
        )
        current = transition.after
    assert transition is not None
    return transition


def _completed_receipt(
    context: RunContext,
    command: ActionCommand,
    *,
    created_at: datetime,
) -> ExecutionReceipt:
    binding = next(
        binding
        for binding in context.dependency_lock.action_bindings
        if binding.binding_ref == command.action_binding_ref
    )
    subject_delta = 1 if command.action == ActionName.REQUEST_BONUS else 0
    conversation_delta = 0 if command.action == ActionName.REQUEST_BONUS else 1
    receipt_id = "receipt-" + fingerprint_text(
        "\x1f".join((context.tenant_id, context.run_id, command.command_id))
    )
    result_code = {
        ActionName.REQUEST_BONUS: "bonus_request_added",
        ActionName.MARK_OPERATOR_REQUIRED: "operator_required",
        ActionName.STORE_REPLY: "reply_stored",
    }[command.action]
    return ExecutionReceipt(
        meta=_artifact_meta(context, receipt_id, created_at=created_at),
        receipt_id=receipt_id,
        command_ref=command.to_ref(),
        executor_ref=binding.executor_ref,
        action_binding_ref=binding.binding_ref,
        idempotency_key=command.idempotency_key,
        status=ReceiptStatus.COMPLETED,
        before_subject_revision=context.subject_revision,
        after_subject_revision=context.subject_revision + subject_delta,
        before_conversation_revision=context.conversation_revision,
        after_conversation_revision=context.conversation_revision + conversation_delta,
        result_code=result_code,
    )


def _completed_business_delivery_inputs():
    context, verified, outcome = _operator_path(IntentId.HUMAN_OPERATOR)
    assert outcome.command is not None
    reply_plan = build_reply_plan(
        context,
        verified.response,
        outcome.command.action,
        NOW,
    )
    receipt = _completed_receipt(
        context,
        outcome.command,
        created_at=NOW + timedelta(seconds=1),
    )
    return context, reply_plan, outcome.command, receipt


class ActionReachabilityTests(unittest.TestCase):
    def test_explicit_operator_intents_reach_a_mark_operator_command(self) -> None:
        for intent_id in (IntentId.HUMAN_OPERATOR, IntentId.TECHNICAL_ISSUE):
            with self.subTest(intent_id=intent_id):
                _, verified, outcome = _operator_path(intent_id)

                self.assertTrue(verified.response.handoff_required)
                self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.disposition)
                self.assertIsNotNone(outcome.command)
                assert outcome.command is not None
                self.assertEqual(ActionName.MARK_OPERATOR_REQUIRED, outcome.command.action)
                self.assertIsInstance(outcome.command.arguments, MarkOperatorRequiredArgs)

    def test_third_clarification_reaches_a_mark_operator_command(self) -> None:
        context = _acting_context(
            conversation_revision=3,
            turn_id="turn-clarification-3",
        )
        material = build_clarification_handoff_material(
            context,
            _third_clarification(context),
            NOW,
        )

        outcome = _pipeline().run_clarification_handoff(
            context,
            material,
            active_run=_active_run(context),
            now=NOW,
        )

        self.assertEqual(ActionPipelineDisposition.ENQUEUED, outcome.disposition)
        self.assertIsNotNone(outcome.command)
        assert outcome.command is not None
        self.assertEqual(ActionName.MARK_OPERATOR_REQUIRED, outcome.command.action)
        self.assertIsInstance(outcome.command.arguments, MarkOperatorRequiredArgs)
        self.assertEqual(
            "clarification_attempts_exhausted",
            outcome.command.arguments.reason_code,
        )

    def test_completed_business_receipt_reaches_exactly_one_store_reply_child(self) -> None:
        context, reply_plan, command, receipt = _completed_business_delivery_inputs()

        prepared = prepare_receipt_backed_delivery(
            context,
            reply_plan,
            command,
            receipt,
            NOW + timedelta(seconds=2),
        )

        self.assertEqual(1, len(prepared.commands))
        self.assertEqual(ActionName.STORE_REPLY, prepared.command.action)
        self.assertEqual(1, prepared.lineage.depth)
        self.assertNotEqual(context.run_id, prepared.child_context.run_id)

    def test_noncompleted_business_receipt_never_creates_a_child(self) -> None:
        context, reply_plan, command, completed = _completed_business_delivery_inputs()
        for status in ReceiptStatus:
            if status == ReceiptStatus.COMPLETED:
                continue
            payload = completed.model_dump(mode="python")
            payload.update(
                {
                    "status": status,
                    "after_subject_revision": completed.before_subject_revision,
                    "after_conversation_revision": completed.before_conversation_revision,
                    "result_code": f"source_{status.value}",
                    "reconciliation_required": status == ReceiptStatus.AMBIGUOUS,
                }
            )
            noncompleted = ExecutionReceipt.model_validate(payload)

            with (
                self.subTest(status=status),
                self.assertRaisesRegex(
                    ValueError,
                    "completed source receipt",
                ),
            ):
                prepare_receipt_backed_delivery(
                    context,
                    reply_plan,
                    command,
                    noncompleted,
                    NOW + timedelta(seconds=2),
                )

    def test_store_reply_cannot_spawn_a_grandchild(self) -> None:
        context, reply_plan, command, receipt = _completed_business_delivery_inputs()
        child = prepare_receipt_backed_delivery(
            context,
            reply_plan,
            command,
            receipt,
            NOW + timedelta(seconds=2),
        )
        delivery_receipt = _completed_receipt(
            child.child_context,
            child.command,
            created_at=NOW + timedelta(seconds=3),
        )

        with self.assertRaisesRegex(ValueError, "cannot spawn delivery children"):
            prepare_receipt_backed_delivery(
                child.child_context,
                child.reply_plan,
                child.command,
                delivery_receipt,
                NOW + timedelta(seconds=4),
            )

    def test_every_declared_reason_is_substantive(self) -> None:
        inventories: tuple[dict[str, str], ...] = (
            _RESERVED_COLLECTIONS,
            _UNREACHED_STORAGE_METHODS,
            _KNOWN_STUBS,
        )
        for inventory in inventories:
            for key, reason in inventory.items():
                with self.subTest(entry=str(key)):
                    self.assertGreater(len(reason), 40, "state why, not that")


class CollectionReachabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = json.loads(_INDEX_MANIFEST.read_text(encoding="utf-8"))
        self.sources = _package_sources()

    def _is_referenced(self, collection: str) -> bool:
        quoted = f'"{collection}"'
        return any(quoted in text for text in self.sources.values())

    def test_every_bootstrapped_collection_is_used_or_declared_reserved(self) -> None:
        for collection in sorted(self.manifest):
            with self.subTest(collection=collection):
                if collection in _RESERVED_COLLECTIONS:
                    continue
                self.assertTrue(
                    self._is_referenced(collection),
                    f"{collection} is bootstrapped but no code names it",
                )

    def test_no_reserved_collection_is_actually_in_use(self) -> None:
        for collection in sorted(_RESERVED_COLLECTIONS):
            with self.subTest(collection=collection):
                self.assertIn(collection, self.manifest, "reserved but not bootstrapped")
                self.assertFalse(
                    self._is_referenced(collection),
                    f"{collection} is now used; delete its entry",
                )


class StorageReachabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sources = _package_sources()
        self.methods = _public_mongo_methods()

    def _called_outside(self, qualified_name: str, definition: Path) -> bool:
        method = qualified_name.split(".", 1)[1]
        return any(
            f".{method}(" in text for path, text in self.sources.items() if path != definition
        )

    def test_every_storage_method_is_called_or_declared_unreached(self) -> None:
        for qualified_name, definition in sorted(self.methods.items()):
            with self.subTest(method=qualified_name):
                if qualified_name in _UNREACHED_STORAGE_METHODS:
                    continue
                self.assertTrue(
                    self._called_outside(qualified_name, definition),
                    f"{qualified_name} is written but nothing calls it",
                )

    def test_no_declared_unreached_method_is_actually_called(self) -> None:
        for qualified_name in sorted(_UNREACHED_STORAGE_METHODS):
            with self.subTest(method=qualified_name):
                definition = self.methods.get(qualified_name)
                self.assertIsNotNone(
                    definition,
                    f"{qualified_name} no longer exists; delete its entry",
                )
                assert definition is not None
                self.assertFalse(
                    self._called_outside(qualified_name, definition),
                    f"{qualified_name} is now called; delete its entry",
                )


class StubInventoryTests(unittest.TestCase):
    def test_every_known_stub_still_exists(self) -> None:
        self.assertEqual(
            {"worker.action_path.EMERGENCY_DENY_EPOCH"},
            set(_KNOWN_STUBS),
            "the stub inventory drifted from the constants this test imports",
        )
        self.assertIsInstance(EMERGENCY_DENY_EPOCH, int)


if __name__ == "__main__":
    unittest.main()
