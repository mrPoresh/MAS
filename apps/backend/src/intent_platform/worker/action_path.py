from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Protocol, cast

from intent_platform.application.action_commit import ActionCommitGate
from intent_platform.application.action_executors import (
    MarkOperatorRequiredExecutor,
    RequestBonusExecutor,
    StoreReplyExecutor,
)
from intent_platform.application.action_pipeline import ActionPipeline
from intent_platform.application.action_proposer import ActionProposer
from intent_platform.application.default_action_policies import (
    DENY_BY_DEFAULT_POLICY_REF,
    DefaultActingScenarioRepository,
    default_action_dependency_lock,
    default_action_policy_catalog,
)
from intent_platform.application.default_read_only_scenario import (
    ACCOUNT_PROFILE_TOOL_REF,
    DEFAULT_POLICY_REF,
    DEFAULT_VERIFIER_REF,
    DOCUMENTS_TOOL_REF,
    HISTORY_TOOL_REF,
    PAYOUT_TOOL_REF,
    PROMOTIONS_TOOL_REF,
    default_tool_definitions,
)
from intent_platform.application.evidence_tool_handlers import (
    EvidenceReadToolHandler,
    EvidenceToolOperation,
)
from intent_platform.application.model_gateway import ModelGateway
from intent_platform.application.outbox import (
    ActionExecutionPort,
    ActionOutboxWorker,
    OutboxPermanentError,
)
from intent_platform.application.policy_engine import (
    DenyByDefaultPolicyEngine,
    StaticEmergencyDeny,
)
from intent_platform.application.read_executor import (
    ReadExecutor,
    ReadToolRegistry,
    RegisteredReadTool,
)
from intent_platform.application.read_only_runtime import ReadOnlyIntentRuntime
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import ReadPlanner, ScenarioResolver
from intent_platform.application.run_launch_worker import RunLaunchWorker
from intent_platform.application.turn_run_launcher import RunLaunchError, TurnRunLauncher
from intent_platform.application.understanding_runtime import UnderstandingRuntime
from intent_platform.domain.context import RunContext
from intent_platform.domain.enums import ActionName
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.storage.evidence_readers import ScopedEvidenceReader
from intent_platform.storage.mongo_business_reads import MongoBusinessReadRepository
from intent_platform.storage.mongo_identity import MongoUserIdentityRepository
from intent_platform.storage.mongo_mutations import (
    MongoOperatorHandoff,
    MongoReplyStore,
    MongoSubjectRoles,
)
from intent_platform.storage.mongo_outbox import MongoActionOutboxRepository
from intent_platform.storage.mongo_run_budget import MongoRunBudget, RunBudgetError
from intent_platform.storage.mongo_run_context import (
    MongoActivation,
    MongoConversationRevisions,
    MongoRunConversations,
)
from intent_platform.storage.mongo_runs import MongoSealedTurnRepository

# No live emergency deny source exists yet. The policy engine and the commit
# boundary must agree on the epoch, so both read this one constant.
EMERGENCY_DENY_EPOCH = 0

_READ_OPERATIONS = (
    (ACCOUNT_PROFILE_TOOL_REF, EvidenceToolOperation.ACCOUNT_PROFILE),
    (PROMOTIONS_TOOL_REF, EvidenceToolOperation.PROMOTIONS),
    (PAYOUT_TOOL_REF, EvidenceToolOperation.LATEST_PAYOUT),
    (DOCUMENTS_TOOL_REF, EvidenceToolOperation.DOCUMENT_STATUSES),
    (HISTORY_TOOL_REF, EvidenceToolOperation.RECENT_HISTORY),
)


class _Database(Protocol):
    def __getitem__(self, name: str) -> object: ...


class _Client(Protocol):
    def __getitem__(self, name: str) -> object: ...


class ActingRuntimeFactory:
    """Build the read-only core against the acting scenario and its action lock."""

    def __init__(
        self,
        *,
        database: _Database,
        shared_client: _Client,
        gateway: ModelGateway,
        model_name: str,
        max_output_tokens: int = 2_048,
    ) -> None:
        self._database = database
        self._shared_client = shared_client
        self._gateway = gateway
        self._model_name = model_name
        self._max_output_tokens = max_output_tokens

    def create(self, *, tenant_id: str, language: str) -> ReadOnlyIntentRuntime:
        identity = MongoUserIdentityRepository(
            cast(Any, self._database["users"]),
            tenant_id=tenant_id,
        )
        business_reads = MongoBusinessReadRepository(
            cast(Any, self._database),
            tenant_id=tenant_id,
            client=self._shared_client,
        )
        definitions = {
            definition.tool_ref: definition
            for definition in default_tool_definitions(
                tenant_id,
                self._model_name,
                self._max_output_tokens,
            )
        }
        registry = ReadToolRegistry(
            tuple(
                RegisteredReadTool(
                    definition=definitions[tool_ref],
                    handler=EvidenceReadToolHandler(
                        ScopedEvidenceReader(
                            identity,
                            business_reads,
                            source_ref=tool_ref,
                        ),
                        operation=operation,
                        language=language,
                    ),
                )
                for tool_ref, operation in _READ_OPERATIONS
            )
        )
        budget = MongoRunBudget(
            cast(Any, self._database["run_budgets"]),
            tenant_id=tenant_id,
        )
        return ReadOnlyIntentRuntime(
            understanding=UnderstandingRuntime(gateway=self._gateway, reservations=budget),
            resolver=ScenarioResolver(
                DefaultActingScenarioRepository(
                    model_name=self._model_name,
                    max_output_tokens=self._max_output_tokens,
                )
            ),
            planner=ReadPlanner(registry),
            executor=ReadExecutor(registry, budget),
            verifier=DeterministicReadOnlyVerifier(
                verifier_ref=DEFAULT_VERIFIER_REF,
                policy_refs=(DEFAULT_POLICY_REF,),
            ),
            expected_language=language,
        )


class RoutingActionExecutor:
    """Dispatch one command to the executor bound to its action, and only that one."""

    def __init__(self, executors: dict[ActionName, ActionExecutionPort]) -> None:
        self._executors = dict(executors)

    def execute(self, command: ActionCommand, *, now: Any) -> ExecutionReceipt:
        executor = self._executors.get(command.action)
        if executor is None:
            raise OutboxPermanentError(f"no executor is bound to {command.action.value}")
        return executor.execute(command, now=now)


class _LaunchRunBudget:
    """Open a run's model-call ledger, reporting failure as a retryable launch.

    Translation lives here rather than in the worker: the worker must not know
    which store backs the ledger, and a storage failure is a reason to try this
    turn again later, never a reason to take the whole tick down.
    """

    def __init__(self, budget: MongoRunBudget) -> None:
        self._budget = budget

    def initialize_run(self, context: RunContext, created_at: datetime) -> None:
        try:
            self._budget.initialize_run(context, created_at)
        except RunBudgetError:
            raise RunLaunchError("run budget is unavailable") from None


def build_run_launch_worker(
    *,
    database: _Database,
    shared_client: _Client,
    gateway: ModelGateway,
    tenant_id: str,
    worker_id: str,
    model_name: str,
    lease_duration: timedelta,
    retry_delay: timedelta,
) -> RunLaunchWorker:
    """Compose the sealed-turn launcher and the action path behind it."""

    scenarios = DefaultActingScenarioRepository(model_name=model_name)
    launcher = TurnRunLauncher(
        runtimes=ActingRuntimeFactory(
            database=database,
            shared_client=shared_client,
            gateway=gateway,
            model_name=model_name,
        ),
        dependency_lock_factory=lambda: default_action_dependency_lock(model_name),
        revisions=MongoConversationRevisions(
            cast(Any, database),
            tenant_id=tenant_id,
        ),
    )
    pipeline = ActionPipeline(
        proposer=ActionProposer(catalog=default_action_policy_catalog(tenant_id)),
        engine=DenyByDefaultPolicyEngine(
            deny_by_default_ref=DENY_BY_DEFAULT_POLICY_REF,
            catalog=default_action_policy_catalog(tenant_id),
            emergency=StaticEmergencyDeny(),
        ),
        gate=ActionCommitGate(
            activation=MongoActivation(
                cast(Any, database),
                tenant_id=tenant_id,
                scenarios=scenarios,
                emergency_deny_epoch=EMERGENCY_DENY_EPOCH,
            )
        ),
    )
    return RunLaunchWorker(
        MongoSealedTurnRepository(
            cast(Any, database),
            cast(Any, shared_client),
            tenant_id=tenant_id,
        ),
        launcher=launcher,
        conversations=MongoRunConversations(cast(Any, database), tenant_id=tenant_id),
        budgets=_LaunchRunBudget(
            MongoRunBudget(cast(Any, database["run_budgets"]), tenant_id=tenant_id)
        ),
        pipeline=pipeline,
        worker_id=worker_id,
        lease_duration=lease_duration,
        base_retry_delay=retry_delay,
    )


def build_outbox_worker(
    *,
    database: _Database,
    shared_client: _Client,
    tenant_id: str,
    worker_id: str,
    lease_duration: timedelta,
    retry_delay: timedelta,
) -> ActionOutboxWorker:
    """Bind every published action to its Mongo mutation adapter."""

    roles = MongoSubjectRoles(
        cast(Any, database),
        tenant_id=tenant_id,
        client=cast(Any, shared_client),
    )
    handoff = MongoOperatorHandoff(
        cast(Any, database),
        tenant_id=tenant_id,
        client=cast(Any, shared_client),
    )
    replies = MongoReplyStore(
        cast(Any, shared_client),
        cast(Any, database),
        tenant_id=tenant_id,
    )
    lock = default_action_dependency_lock()
    bindings = {binding.action: binding for binding in lock.action_bindings}
    executors: dict[ActionName, ActionExecutionPort] = {
        ActionName.REQUEST_BONUS: RequestBonusExecutor(
            roles=roles,
            executor_ref=bindings[ActionName.REQUEST_BONUS].executor_ref,
        ),
        ActionName.MARK_OPERATOR_REQUIRED: MarkOperatorRequiredExecutor(
            handoff=handoff,
            executor_ref=bindings[ActionName.MARK_OPERATOR_REQUIRED].executor_ref,
        ),
        ActionName.STORE_REPLY: StoreReplyExecutor(
            replies=replies,
            executor_ref=bindings[ActionName.STORE_REPLY].executor_ref,
        ),
    }
    return ActionOutboxWorker(
        MongoActionOutboxRepository(
            cast(Any, database),
            cast(Any, shared_client),
            tenant_id=tenant_id,
        ),
        RoutingActionExecutor(executors),
        worker_id=worker_id,
        lease_duration=lease_duration,
        base_retry_delay=retry_delay,
    )
