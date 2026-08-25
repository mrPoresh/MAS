from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from intent_platform.application.read_planner import (
    ReadPlanner,
    ReadPlanningError,
    ScenarioResolutionError,
    ScenarioResolver,
)
from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import DependencyLock, RunContext
from intent_platform.domain.enums import IntentId, SemanticStatus
from intent_platform.domain.inference import IntentHypothesis, UnderstandingResult
from intent_platform.domain.scenarios import (
    ReadToolDefinition,
    ReadToolGrant,
    ScenarioDefinition,
    ScenarioLifecycleStatus,
    ScenarioPublicationStatus,
    ScenarioReadBinding,
)
from pydantic import ValidationError

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)
HASH = fingerprint_text("scenario-test")


def ref(kind: str, definition_id: str, *, version: str = "1.0.0") -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version=version,
        fingerprint=fingerprint_text(f"{kind}:{definition_id}:{version}"),
    )


SCENARIO = ref("scenario", "support")
PROMPT = ref("prompt", "understand")
MODEL = ref("model", "gpt-profile")
PROFILE_TOOL = ref("tool", "profile")
PAYOUT_TOOL = ref("tool", "payout")
PROFILE_INPUT = ref("tool-input-schema", "profile-input")
PROFILE_OUTPUT = ref("tool-output-schema", "profile-output")
PAYOUT_INPUT = ref("tool-input-schema", "payout-input")
PAYOUT_OUTPUT = ref("tool-output-schema", "payout-output")


def meta(artifact_id: str, *, tenant_id: str = "tenant-a") -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id=tenant_id,
        run_id="run-1",
        created_at=NOW,
    )


def lock(*, scenario_ref: VersionedRef = SCENARIO) -> DependencyLock:
    return DependencyLock(
        scenario=scenario_ref,
        prompt_bundle=PROMPT,
        model_profile=MODEL,
        tools=(PROFILE_TOOL, PAYOUT_TOOL),
    )


def context(definition: ScenarioDefinition) -> RunContext:
    return RunContext(
        tenant_id="tenant-a",
        subject_id="user-1",
        conversation_id="conversation-1",
        turn_id="turn-1",
        turn_fingerprint=fingerprint_text("turn"),
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text("text"),
        run_id="run-1",
        conversation_revision=2,
        subject_revision=3,
        scenario_ref=definition.scenario_ref,
        dependency_lock=definition.dependency_lock,
        deadline_at=NOW + timedelta(seconds=30),
    )


def understanding(*intents: IntentId) -> UnderstandingResult:
    hypotheses = tuple(
        IntentHypothesis(
            meta=meta(f"intent-{index}"),
            intent_id=intent,
            confidence=0.9,
        )
        for index, intent in enumerate(intents)
    )
    return UnderstandingResult(
        meta=meta("understanding").model_copy(update={"schema_version": "2.0"}),
        turn_fingerprint=fingerprint_text("turn"),
        model_input_fingerprint=fingerprint_text("text"),
        language="ru",
        semantic_status=SemanticStatus.COMPLETE,
        intents=hypotheses,
        model_profile_ref=MODEL,
        prompt_ref=PROMPT,
    )


def binding(
    binding_id: str,
    intent: IntentId,
    *,
    tool: VersionedRef = PROFILE_TOOL,
    purpose: str = "subject_profile",
    depends_on: tuple[str, ...] = (),
    argument_kinds: tuple[str, ...] = (),
) -> ScenarioReadBinding:
    input_schema = PROFILE_INPUT if tool == PROFILE_TOOL else PAYOUT_INPUT
    output_schema = PROFILE_OUTPUT if tool == PROFILE_TOOL else PAYOUT_OUTPUT
    return ScenarioReadBinding(
        binding_id=binding_id,
        intent_id=intent,
        tool_ref=tool,
        purpose=purpose,
        input_schema_ref=input_schema,
        output_schema_ref=output_schema,
        argument_artifact_kinds=argument_kinds,
        depends_on=depends_on,
    )


def scenario(
    *bindings: ScenarioReadBinding,
    supported_intents: tuple[IntentId, ...] = (IntentId.BONUS_REQUEST,),
    lifecycle: ScenarioLifecycleStatus = ScenarioLifecycleStatus.ACTIVE,
    publication: ScenarioPublicationStatus = ScenarioPublicationStatus.PUBLISHED,
    tenant_id: str = "tenant-a",
) -> ScenarioDefinition:
    return ScenarioDefinition(
        tenant_id=tenant_id,
        scenario_ref=SCENARIO,
        lifecycle_status=lifecycle,
        publication_status=publication,
        supported_intents=supported_intents,
        dependency_lock=lock(),
        read_bindings=bindings,
    )


def tool_definition(
    tool: VersionedRef,
    *,
    purpose: str,
    tenant_id: str = "tenant-a",
    input_kinds: tuple[str, ...] = (),
) -> ReadToolDefinition:
    input_schema = PROFILE_INPUT if tool == PROFILE_TOOL else PAYOUT_INPUT
    output_schema = PROFILE_OUTPUT if tool == PROFILE_TOOL else PAYOUT_OUTPUT
    return ReadToolDefinition(
        tool_ref=tool,
        input_schema_ref=input_schema,
        output_schema_ref=output_schema,
        input_artifact_kinds=input_kinds,
        grants=(ReadToolGrant(tenant_id=tenant_id, purposes=(purpose,)),),
    )


class FakeScenarioRepository:
    def __init__(self, definition: ScenarioDefinition | None) -> None:
        self.definition = definition
        self.lookups: list[tuple[str, VersionedRef]] = []

    def get_pinned(
        self,
        *,
        tenant_id: str,
        scenario_ref: VersionedRef,
    ) -> ScenarioDefinition | None:
        self.lookups.append((tenant_id, scenario_ref))
        return self.definition


class FakeToolDefinitions:
    def __init__(self, *definitions: ReadToolDefinition) -> None:
        self._definitions = {
            definition.tool_ref.canonical_fingerprint(): definition
            for definition in definitions
        }

    def definition_for(self, tool_ref: VersionedRef) -> ReadToolDefinition | None:
        return self._definitions.get(tool_ref.canonical_fingerprint())


class ScenarioResolverTests(unittest.TestCase):
    def test_resolves_only_the_exact_active_published_pin(self) -> None:
        definition = scenario(binding("profile", IntentId.BONUS_REQUEST))
        repository = FakeScenarioRepository(definition)

        resolved = ScenarioResolver(repository).resolve(
            context(definition),
            understanding(IntentId.BONUS_REQUEST),
        )

        self.assertIs(definition, resolved)
        self.assertEqual([("tenant-a", SCENARIO)], repository.lookups)

    def test_rejects_draft_inactive_and_revoked_scenarios(self) -> None:
        cases = (
            scenario(
                lifecycle=ScenarioLifecycleStatus.INACTIVE,
            ),
            scenario(
                publication=ScenarioPublicationStatus.DRAFT,
            ),
            scenario(
                lifecycle=ScenarioLifecycleStatus.REVOKED,
            ),
        )
        for definition in cases:
            with self.subTest(definition=definition), self.assertRaises(
                ScenarioResolutionError
            ):
                ScenarioResolver(FakeScenarioRepository(definition)).resolve(
                    context(definition),
                    understanding(IntentId.BONUS_REQUEST),
                )

    def test_rejects_cross_tenant_and_incomplete_intent_coverage(self) -> None:
        cross_tenant = scenario(tenant_id="tenant-b")
        with self.assertRaisesRegex(ScenarioResolutionError, "tenant"):
            ScenarioResolver(FakeScenarioRepository(cross_tenant)).resolve(
                context(cross_tenant),
                understanding(IntentId.BONUS_REQUEST),
            )

        definition = scenario(supported_intents=(IntentId.BONUS_REQUEST,))
        with self.assertRaisesRegex(ScenarioResolutionError, "cover"):
            ScenarioResolver(FakeScenarioRepository(definition)).resolve(
                context(definition),
                understanding(IntentId.PAYOUT_STATUS),
            )

    def test_missing_pinned_version_is_not_replaced_by_a_fallback(self) -> None:
        definition = scenario()
        repository = FakeScenarioRepository(None)
        with self.assertRaisesRegex(ScenarioResolutionError, "not found"):
            ScenarioResolver(repository).resolve(
                context(definition),
                understanding(IntentId.BONUS_REQUEST),
            )
        self.assertEqual([("tenant-a", SCENARIO)], repository.lookups)


class ScenarioGraphTests(unittest.TestCase):
    def test_universal_scenario_catalog_is_broad_but_each_turn_stays_bounded(self) -> None:
        universal = scenario(
            *(
                binding(f"profile-{intent.value}", intent)
                for intent in IntentId
            ),
            supported_intents=tuple(IntentId),
        )
        self.assertGreater(len(universal.supported_intents), 3)
        self.assertGreater(len(universal.read_bindings), 4)

        batch = ReadPlanner(
            FakeToolDefinitions(
                tool_definition(PROFILE_TOOL, purpose="subject_profile")
            )
        ).plan(
            context(universal),
            understanding(IntentId.BONUS_REQUEST, IntentId.PAYOUT_STATUS),
            universal,
            created_at=NOW,
        )
        self.assertEqual(2, len(batch.plan.calls))
        self.assertLessEqual(len(batch.plan.calls), context(universal).limits.max_read_tool_calls)

        with self.assertRaises(ValidationError):
            understanding(
                IntentId.BONUS_REQUEST,
                IntentId.PAYOUT_STATUS,
                IntentId.DOCUMENT_STATUS,
                IntentId.PROMOTIONS,
            )

    def test_rejects_cycles_and_dependency_depth_greater_than_one(self) -> None:
        with self.assertRaisesRegex(ValidationError, "acyclic"):
            scenario(
                binding("a", IntentId.BONUS_REQUEST, depends_on=("b",)),
                binding("b", IntentId.BONUS_REQUEST, depends_on=("a",)),
            )
        with self.assertRaisesRegex(ValidationError, "depth"):
            scenario(
                binding("a", IntentId.BONUS_REQUEST),
                binding("b", IntentId.BONUS_REQUEST, depends_on=("a",)),
                binding("c", IntentId.BONUS_REQUEST, depends_on=("b",)),
            )

    def test_rejects_dependencies_between_intent_owners(self) -> None:
        with self.assertRaisesRegex(ValidationError, "intent"):
            scenario(
                binding("profile", IntentId.BONUS_REQUEST),
                binding(
                    "payout",
                    IntentId.PAYOUT_STATUS,
                    tool=PAYOUT_TOOL,
                    purpose="latest_payout",
                    depends_on=("profile",),
                ),
                supported_intents=(
                    IntentId.BONUS_REQUEST,
                    IntentId.PAYOUT_STATUS,
                ),
            )


class ReadPlannerTests(unittest.TestCase):
    def test_coalesces_duplicates_only_within_the_same_intent_owner(self) -> None:
        profile_definition = tool_definition(
            PROFILE_TOOL,
            purpose="subject_profile",
        )
        same_intent = scenario(
            binding("profile-a", IntentId.BONUS_REQUEST),
            binding("profile-b", IntentId.BONUS_REQUEST),
        )
        same_batch = ReadPlanner(FakeToolDefinitions(profile_definition)).plan(
            context(same_intent),
            understanding(IntentId.BONUS_REQUEST),
            same_intent,
            created_at=NOW,
        )
        self.assertEqual(1, len(same_batch.plan.calls))
        self.assertEqual(
            ("profile-a", "profile-b"),
            same_batch.contracts[0].binding_ids,
        )

        two_intents = scenario(
            binding("bonus-profile", IntentId.BONUS_REQUEST),
            binding("payout-profile", IntentId.PAYOUT_STATUS),
            supported_intents=(IntentId.BONUS_REQUEST, IntentId.PAYOUT_STATUS),
        )
        two_batch = ReadPlanner(FakeToolDefinitions(profile_definition)).plan(
            context(two_intents),
            understanding(IntentId.BONUS_REQUEST, IntentId.PAYOUT_STATUS),
            two_intents,
            created_at=NOW,
        )
        self.assertEqual(2, len(two_batch.plan.calls))
        self.assertNotEqual(
            two_batch.plan.calls[0].call_id,
            two_batch.plan.calls[1].call_id,
        )

    def test_builds_bounded_dependency_waves_deterministically(self) -> None:
        definition = scenario(
            binding("profile", IntentId.PAYOUT_STATUS),
            binding(
                "payout",
                IntentId.PAYOUT_STATUS,
                tool=PAYOUT_TOOL,
                purpose="latest_payout",
                depends_on=("profile",),
            ),
            supported_intents=(IntentId.PAYOUT_STATUS,),
        )
        planner = ReadPlanner(
            FakeToolDefinitions(
                tool_definition(PROFILE_TOOL, purpose="subject_profile"),
                tool_definition(PAYOUT_TOOL, purpose="latest_payout"),
            )
        )
        first = planner.plan(
            context(definition),
            understanding(IntentId.PAYOUT_STATUS),
            definition,
            created_at=NOW,
        )
        second = planner.plan(
            context(definition),
            understanding(IntentId.PAYOUT_STATUS),
            definition,
            created_at=NOW,
        )

        self.assertEqual(first, second)
        self.assertEqual(2, len(first.plan.calls))
        self.assertEqual(
            (first.plan.calls[0].call_id,),
            first.plan.calls[1].depends_on,
        )
        self.assertEqual(1, first.plan.max_parallelism)

    def test_requires_exact_registry_schema_grant_and_typed_arguments(self) -> None:
        definition = scenario(
            binding(
                "profile",
                IntentId.BONUS_REQUEST,
                argument_kinds=("subject_lookup",),
            )
        )
        planner = ReadPlanner(
            FakeToolDefinitions(
                tool_definition(
                    PROFILE_TOOL,
                    purpose="subject_profile",
                    input_kinds=("subject_lookup",),
                )
            )
        )
        argument = ArtifactRef(
            artifact_id="lookup-1",
            artifact_kind="subject_lookup",
            tenant_id="tenant-a",
            run_id="run-1",
            fingerprint=HASH,
        )
        batch = planner.plan(
            context(definition),
            understanding(IntentId.BONUS_REQUEST),
            definition,
            created_at=NOW,
            arguments_by_binding={"profile": (argument,)},
        )
        self.assertEqual((argument,), batch.plan.calls[0].arguments)

        cross_tenant = argument.model_copy(update={"tenant_id": "tenant-b"})
        with self.assertRaisesRegex(ReadPlanningError, "scope"):
            planner.plan(
                context(definition),
                understanding(IntentId.BONUS_REQUEST),
                definition,
                created_at=NOW,
                arguments_by_binding={"profile": (cross_tenant,)},
            )

        ungranted = ReadPlanner(
            FakeToolDefinitions(
                tool_definition(
                    PROFILE_TOOL,
                    purpose="subject_profile",
                    tenant_id="tenant-b",
                    input_kinds=("subject_lookup",),
                )
            )
        )
        with self.assertRaisesRegex(ReadPlanningError, "granted"):
            ungranted.plan(
                context(definition),
                understanding(IntentId.BONUS_REQUEST),
                definition,
                created_at=NOW,
                arguments_by_binding={"profile": (argument,)},
            )


if __name__ == "__main__":
    unittest.main()
