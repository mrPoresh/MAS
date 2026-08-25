from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from typing import Any, Protocol, cast

from fastapi import FastAPI

from intent_platform.application.action_pipeline import ActionPipeline
from intent_platform.application.action_pipeline_factory import (
    EMERGENCY_DENY_EPOCH,
    build_default_action_pipeline,
)
from intent_platform.application.admin_bonuses import AdminBonusesApplicationService
from intent_platform.application.admin_promotions import AdminPromotionsApplicationService
from intent_platform.application.admin_users import AdminUsersApplicationService
from intent_platform.application.audit_replay import AuditReplayApplicationService
from intent_platform.application.default_read_only_scenario import (
    ACCOUNT_PROFILE_TOOL_REF,
    DEFAULT_POLICY_REF,
    DEFAULT_PROMPT_REF,
    DEFAULT_UNDERSTANDING_INSTRUCTIONS,
    DEFAULT_VERIFIER_REF,
    DOCUMENTS_TOOL_REF,
    HISTORY_TOOL_REF,
    PAYOUT_TOOL_REF,
    PROMOTIONS_TOOL_REF,
    default_tool_definitions,
    model_profile_ref,
)
from intent_platform.application.evidence_tool_handlers import (
    EvidenceReadToolHandler,
    EvidenceToolOperation,
)
from intent_platform.application.model_gateway import ModelGateway
from intent_platform.application.mongo_ingress_service import (
    ActiveUserLookup,
    IngressPersistence,
    MongoIngressApplicationService,
)
from intent_platform.application.openai_responses_gateway import (
    OpenAIResponsesConfiguration,
    create_openai_responses_gateway,
)
from intent_platform.application.read_executor import (
    ReadExecutor,
    ReadToolRegistry,
    RegisteredReadTool,
)
from intent_platform.application.read_only_runtime import ReadOnlyIntentRuntime
from intent_platform.application.read_only_verifier import DeterministicReadOnlyVerifier
from intent_platform.application.read_planner import ReadPlanner, ScenarioResolver
from intent_platform.application.run_inspection import RunInspectionApplicationService
from intent_platform.application.scenario_compiler import (
    ScenarioCompiler,
    default_scenario_compiler,
)
from intent_platform.application.scenario_lifecycle import (
    ScenarioLifecycleApplicationService,
)
from intent_platform.application.scenario_versions import (
    ACTION_RUNTIME_ASSIGNMENT,
    READ_RUNTIME_ASSIGNMENT,
)
from intent_platform.application.simulator import (
    InMemorySimulationRunClaims,
    ReadOnlySimulatorService,
    SimulatorConflictError,
    SimulatorServicePort,
    SimulatorSubject,
    SimulatorSubjectNotFound,
    SimulatorUnavailableError,
)
from intent_platform.application.understanding_runtime import UnderstandingRuntime
from intent_platform.application.worker_operations import (
    WorkerOperationsApplicationService,
)
from intent_platform.domain.context import DependencyLock, RunContext
from intent_platform.domain.scenario_authoring import (
    ScenarioCompilation,
    ScenarioCompilerCatalog,
    ScenarioDraft,
)
from intent_platform.observability import (
    FlowRecorder,
    LoggingSettings,
    OtlpHttpExporterSettings,
    OtlpHttpFlowExporter,
    configure_flow_logging,
    set_flow_recorder,
)
from intent_platform.storage.errors import (
    IdentityRepositoryError,
    InactiveUser,
    UserNotFound,
)
from intent_platform.storage.evidence_readers import ScopedEvidenceReader
from intent_platform.storage.mongo_bonuses import MongoBonusCatalogRepository
from intent_platform.storage.mongo_business_reads import MongoBusinessReadRepository
from intent_platform.storage.mongo_identity import MongoUserIdentityRepository
from intent_platform.storage.mongo_ingress import MongoIngressRepository
from intent_platform.storage.mongo_inspection import MongoRunInspectionRepository
from intent_platform.storage.mongo_promotions import MongoPromotionCatalogRepository
from intent_platform.storage.mongo_run_budget import (
    MongoRunBudget,
    RunBudgetError,
    RunBudgetScopeMismatch,
)
from intent_platform.storage.mongo_run_context import MongoActivation
from intent_platform.storage.mongo_scenarios import MongoScenarioVersionRepository
from intent_platform.storage.mongo_worker_operations import (
    MongoWorkerOperationsRepository,
)

from .app import create_app
from .settings import AppSettings


class _SharedMongoDatabase(Protocol):
    def __getitem__(self, name: str) -> object: ...


class _SharedMongoClient(Protocol):
    def __getitem__(self, name: str) -> _SharedMongoDatabase: ...

    def close(self) -> None: ...


MongoClientFactory = Callable[..., _SharedMongoClient]


class _TenantScenarioEditorCompiler:
    """Build the exact code-owned compiler for each authenticated tenant."""

    def __init__(self, *, model_name: str, max_output_tokens: int) -> None:
        self._model_name = model_name
        self._max_output_tokens = max_output_tokens

    def catalog_for(self, tenant_id: str) -> ScenarioCompilerCatalog:
        return self._for_tenant(tenant_id).catalog_for(tenant_id)

    def compile(
        self,
        *,
        tenant_id: str,
        draft: ScenarioDraft,
        created_at: datetime,
    ) -> ScenarioCompilation:
        return self._for_tenant(tenant_id).compile(
            tenant_id=tenant_id,
            draft=draft,
            created_at=created_at,
        )

    def _for_tenant(self, tenant_id: str) -> ScenarioCompiler:
        return default_scenario_compiler(
            tenant_id,
            model_name=self._model_name,
            max_output_tokens=self._max_output_tokens,
        )


class _MongoSimulatorIdentity:
    def __init__(self, database: _SharedMongoDatabase) -> None:
        self._database = database

    def resolve_active(
        self,
        *,
        tenant_id: str,
        trusted_email: str,
    ) -> SimulatorSubject:
        try:
            repository = MongoUserIdentityRepository(
                cast(Any, self._database["users"]),
                tenant_id=tenant_id,
            )
            user = repository.get_active_by_email(trusted_email)
        except (UserNotFound, InactiveUser):
            raise SimulatorSubjectNotFound("simulation subject was not found") from None
        except IdentityRepositoryError:
            raise SimulatorUnavailableError("simulation identity is unavailable") from None
        except Exception:
            raise SimulatorUnavailableError("simulation identity is unavailable") from None
        if user.tenant_id != tenant_id:
            raise SimulatorUnavailableError("simulation identity crossed tenant scope")
        return SimulatorSubject(
            tenant_id=user.tenant_id,
            subject_id=user.user_id,
            revision=user.revision,
        )


class _SimulatorBudgetInitializer:
    def __init__(self, budget: MongoRunBudget) -> None:
        self._budget = budget

    def initialize_run(self, context: RunContext, created_at: datetime) -> None:
        try:
            self._budget.initialize_run(context, created_at)
        except RunBudgetScopeMismatch:
            raise SimulatorConflictError("simulation id conflicts with an existing run") from None
        except RunBudgetError:
            raise SimulatorUnavailableError("simulation budget is unavailable") from None


class _MongoRunBudgetFactory:
    def __init__(self, database: _SharedMongoDatabase) -> None:
        self._database = database

    def for_tenant(self, tenant_id: str) -> _SimulatorBudgetInitializer:
        return _SimulatorBudgetInitializer(self.create(tenant_id))

    def create(self, tenant_id: str) -> MongoRunBudget:
        return MongoRunBudget(
            cast(Any, self._database["run_budgets"]),
            tenant_id=tenant_id,
        )


class _MongoSimulatorActionPipelineFactory:
    def __init__(
        self,
        database: _SharedMongoDatabase,
        shared_client: _SharedMongoClient,
    ) -> None:
        self._database = database
        self._shared_client = shared_client

    def for_tenant(self, tenant_id: str) -> ActionPipeline:
        scenarios = MongoScenarioVersionRepository(
            cast(Any, self._database),
            cast(Any, self._shared_client),
            tenant_id=tenant_id,
            assignment_key=ACTION_RUNTIME_ASSIGNMENT,
        )
        return build_default_action_pipeline(
            tenant_id=tenant_id,
            activation=MongoActivation(
                cast(Any, self._database),
                tenant_id=tenant_id,
                scenarios=scenarios,
                emergency_deny_epoch=EMERGENCY_DENY_EPOCH,
            ),
        )


class _MongoReadOnlyRuntimeFactory:
    def __init__(
        self,
        *,
        database: _SharedMongoDatabase,
        shared_client: _SharedMongoClient,
        gateway: ModelGateway,
        model_name: str,
        max_output_tokens: int = 2_048,
        assignment_key: str = READ_RUNTIME_ASSIGNMENT,
    ) -> None:
        self._database = database
        self._shared_client = shared_client
        self._gateway = gateway
        self._model_name = model_name
        self._max_output_tokens = max_output_tokens
        self._assignment_key = assignment_key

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
        operations = (
            (ACCOUNT_PROFILE_TOOL_REF, EvidenceToolOperation.ACCOUNT_PROFILE),
            (PROMOTIONS_TOOL_REF, EvidenceToolOperation.PROMOTIONS),
            (PAYOUT_TOOL_REF, EvidenceToolOperation.LATEST_PAYOUT),
            (DOCUMENTS_TOOL_REF, EvidenceToolOperation.DOCUMENT_STATUSES),
            (HISTORY_TOOL_REF, EvidenceToolOperation.RECENT_HISTORY),
        )
        definitions = {
            definition.tool_ref: definition
            for definition in default_tool_definitions(
                tenant_id,
                self._model_name,
                self._max_output_tokens,
            )
        }
        registrations = []
        for tool_ref, operation in operations:
            reader = ScopedEvidenceReader(
                identity,
                business_reads,
                source_ref=tool_ref,
            )
            registrations.append(
                RegisteredReadTool(
                    definition=definitions[tool_ref],
                    handler=EvidenceReadToolHandler(
                        reader,
                        operation=operation,
                        language=language,
                    ),
                )
            )
        registry = ReadToolRegistry(registrations)
        budget = MongoRunBudget(
            cast(Any, self._database["run_budgets"]),
            tenant_id=tenant_id,
        )
        return ReadOnlyIntentRuntime(
            understanding=UnderstandingRuntime(
                gateway=self._gateway,
                reservations=budget,
            ),
            resolver=ScenarioResolver(
                MongoScenarioVersionRepository(
                    cast(Any, self._database),
                    cast(Any, self._shared_client),
                    tenant_id=tenant_id,
                    assignment_key=self._assignment_key,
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


def create_runtime_app(
    *,
    settings: AppSettings | None = None,
    mongo_client_factory: MongoClientFactory | None = None,
) -> FastAPI:
    """Compose one shared Mongo client and close it through FastAPI lifespan."""

    active_settings = settings or AppSettings()
    exporter: OtlpHttpFlowExporter | None = None
    flow_recorder: FlowRecorder | None = None
    try:
        exporter = (
            OtlpHttpFlowExporter(
                OtlpHttpExporterSettings(
                    endpoint=active_settings.otlp_http_endpoint,
                    include_logs=False,
                )
            )
            if active_settings.otlp_http_endpoint is not None
            else None
        )
        flow_recorder = configure_flow_logging(
            LoggingSettings(
                service="api",
                environment=active_settings.env.value,
                level=active_settings.log_level,
                directory=active_settings.log_directory,
                max_bytes=active_settings.log_max_bytes,
                backup_count=active_settings.log_backup_count,
                console=active_settings.log_console,
            ),
            exporter=exporter,
        )
        set_flow_recorder(flow_recorder)
    except Exception:
        set_flow_recorder(None)
        if flow_recorder is not None:
            flow_recorder.close()
        if exporter is not None:
            exporter.close()
        raise RuntimeError("telemetry runtime initialization failed") from None
    client: _SharedMongoClient | None = None
    try:
        factory = mongo_client_factory or _load_mongo_client_factory()
        mongo_timeout_ms = active_settings.mongo_timeout_ms
        client = factory(
            active_settings.mongo_uri.get_secret_value(),
            tz_aware=True,
            connectTimeoutMS=mongo_timeout_ms,
            serverSelectionTimeoutMS=mongo_timeout_ms,
            socketTimeoutMS=mongo_timeout_ms,
            timeoutMS=mongo_timeout_ms,
        )
        database = client[active_settings.mongo_database]
    except Exception:
        if client is not None:
            with suppress(Exception):
                client.close()
        set_flow_recorder(None)
        flow_recorder.close()
        if exporter is not None:
            exporter.close()
        raise RuntimeError("MongoDB runtime initialization failed") from None

    shared_client = client

    def identity_repository_factory(tenant_id: str) -> ActiveUserLookup:
        repository = MongoUserIdentityRepository(
            cast(Any, database["users"]),
            tenant_id=tenant_id,
        )
        return cast(ActiveUserLookup, repository)

    def ingress_repository_factory(tenant_id: str) -> IngressPersistence:
        repository = MongoIngressRepository(
            cast(Any, database),
            client=cast(Any, shared_client),
            tenant_id=tenant_id,
            owns_client=False,
        )
        return cast(IngressPersistence, repository)

    ingress_service = MongoIngressApplicationService(
        identity_repository_factory=identity_repository_factory,
        ingress_repository_factory=ingress_repository_factory,
    )
    admin_users_service = AdminUsersApplicationService(
        repository_factory=lambda tenant_id: MongoUserIdentityRepository(
            cast(Any, database["users"]),
            tenant_id=tenant_id,
            client=cast(Any, shared_client),
            mutation_collection=cast(
                Any,
                database["admin_config_mutation_receipts"],
            ),
        ),
    )
    admin_promotions_service = AdminPromotionsApplicationService(
        repository_factory=lambda tenant_id: MongoPromotionCatalogRepository(
            cast(Any, database["promotions"]),
            tenant_id=tenant_id,
            client=cast(Any, shared_client),
            mutation_collection=cast(
                Any,
                database["admin_config_mutation_receipts"],
            ),
        ),
    )
    admin_bonuses_service = AdminBonusesApplicationService(
        repository_factory=lambda tenant_id: MongoBonusCatalogRepository(
            cast(Any, database),
            cast(Any, shared_client),
            tenant_id=tenant_id,
        ),
    )
    admin_inspection_service = RunInspectionApplicationService(
        repository_factory=lambda tenant_id: MongoRunInspectionRepository(
            cast(Any, database),
            tenant_id=tenant_id,
        ),
    )
    worker_operations_service = WorkerOperationsApplicationService(
        repository_factory=lambda tenant_id: MongoWorkerOperationsRepository(
            cast(Any, database),
            tenant_id=tenant_id,
        ),
    )
    admin_audit_replay_service = AuditReplayApplicationService(
        inspection_service=admin_inspection_service,
    )
    admin_scenario_editor_service = _TenantScenarioEditorCompiler(
        model_name=active_settings.openai_model,
        max_output_tokens=active_settings.openai_max_output_tokens,
    )
    admin_scenario_lifecycle_service = ScenarioLifecycleApplicationService(
        store_factory=lambda tenant_id: MongoScenarioVersionRepository(
            cast(Any, database),
            cast(Any, shared_client),
            tenant_id=tenant_id,
            assignment_key=READ_RUNTIME_ASSIGNMENT,
        )
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        del application
        try:
            yield
        finally:
            try:
                shared_client.close()
            finally:
                set_flow_recorder(None)
                flow_recorder.close()
                if exporter is not None:
                    exporter.close()

    try:
        simulator_service = _compose_simulator_service(
            settings=active_settings,
            database=database,
            shared_client=shared_client,
        )
        return create_app(
            settings=active_settings,
            ingress_service=ingress_service,
            simulator_service=simulator_service,
            admin_users_service=admin_users_service,
            admin_promotions_service=admin_promotions_service,
            admin_bonuses_service=admin_bonuses_service,
            admin_inspection_service=admin_inspection_service,
            admin_audit_replay_service=admin_audit_replay_service,
            admin_scenario_editor_service=admin_scenario_editor_service,
            admin_scenario_lifecycle_service=admin_scenario_lifecycle_service,
            worker_operations_service=worker_operations_service,
            lifespan=lifespan,
            flow_recorder=flow_recorder,
        )
    except Exception:
        try:
            shared_client.close()
        finally:
            set_flow_recorder(None)
            flow_recorder.close()
            if exporter is not None:
                exporter.close()
        raise


def _compose_simulator_service(
    *,
    settings: AppSettings,
    database: _SharedMongoDatabase,
    shared_client: _SharedMongoClient,
) -> SimulatorServicePort | None:
    if settings.openai_api_key is None:
        return None
    model_name = settings.openai_model
    max_output_tokens = settings.openai_max_output_tokens
    configuration = OpenAIResponsesConfiguration(
        model_profile_ref=model_profile_ref(model_name, max_output_tokens),
        prompt_ref=DEFAULT_PROMPT_REF,
        model=model_name,
        instructions=DEFAULT_UNDERSTANDING_INSTRUCTIONS,
        max_output_tokens=max_output_tokens,
        request_timeout_seconds=settings.openai_timeout_seconds,
    )
    gateway = create_openai_responses_gateway(
        api_key=settings.openai_api_key.get_secret_value(),
        configuration=configuration,
    )
    budget_factory = _MongoRunBudgetFactory(database)
    runtime_factory = _MongoReadOnlyRuntimeFactory(
        database=database,
        shared_client=shared_client,
        gateway=gateway,
        model_name=model_name,
        max_output_tokens=max_output_tokens,
        assignment_key=ACTION_RUNTIME_ASSIGNMENT,
    )

    def active_dependency_lock(*, tenant_id: str) -> DependencyLock:
        try:
            definition = MongoScenarioVersionRepository(
                cast(Any, database),
                cast(Any, shared_client),
                tenant_id=tenant_id,
                assignment_key=ACTION_RUNTIME_ASSIGNMENT,
            ).get_active_definition()
        except Exception:
            raise SimulatorUnavailableError("active scenario storage is unavailable") from None
        if definition is None:
            raise SimulatorUnavailableError("active scenario assignment is unavailable")
        return definition.dependency_lock

    return ReadOnlySimulatorService(
        identity=_MongoSimulatorIdentity(database),
        budgets=budget_factory,
        claims=InMemorySimulationRunClaims(),
        runtimes=runtime_factory,
        dependency_lock_factory=active_dependency_lock,
        action_pipelines=_MongoSimulatorActionPipelineFactory(
            database,
            shared_client,
        ),
    )


def _load_mongo_client_factory() -> MongoClientFactory:
    try:
        from pymongo import MongoClient
    except (ImportError, ModuleNotFoundError) as exc:
        raise RuntimeError(
            "PyMongo is required for the runtime API; install the 'mongo' extra"
        ) from exc
    return cast(MongoClientFactory, MongoClient)
