from __future__ import annotations

from datetime import UTC, datetime, timedelta

from intent_platform.domain.base import (
    ArtifactMeta,
    ArtifactRef,
    VersionedRef,
    fingerprint_text,
)
from intent_platform.domain.context import ActionBindingLock, DependencyLock, RunContext
from intent_platform.domain.enums import ActionName

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)
HASH = fingerprint_text("fixture")


def ref(kind: str, definition_id: str) -> VersionedRef:
    return VersionedRef(
        kind=kind,
        definition_id=definition_id,
        version="1.0.0",
        fingerprint=HASH,
    )


SCENARIO = ref("scenario", "support")
PROMPT = ref("prompt", "understand")
MODEL = ref("model", "gpt-profile")
POLICY = ref("policy", "sandbox")
TOOL = ref("tool", "get-user")
VERIFIER = ref("verifier", "bonus")
AUTHENTICATOR = ref("authenticator", "local-admin")
ACTION = ref("action", "request-bonus")
ACTION_BINDING = ref("action-binding", "local-request-bonus")
EXECUTOR = ref("executor", "fake-mongo")
ACTION_BINDING_LOCK = ActionBindingLock(
    action=ActionName.REQUEST_BONUS,
    action_ref=ACTION,
    binding_ref=ACTION_BINDING,
    executor_ref=EXECUTOR,
)
LOCK = DependencyLock(
    scenario=SCENARIO,
    prompt_bundle=PROMPT,
    model_profile=MODEL,
    policies=(POLICY,),
    tools=(TOOL,),
    verifiers=(VERIFIER,),
    authenticators=(AUTHENTICATOR,),
    approval_roles=("owner",),
    actions=(ACTION,),
    action_bindings=(ACTION_BINDING_LOCK,),
)


def meta(
    artifact_id: str,
    *,
    tenant_id: str = "tenant-a",
    run_id: str = "run-1",
) -> ArtifactMeta:
    return ArtifactMeta(
        artifact_id=artifact_id,
        tenant_id=tenant_id,
        run_id=run_id,
        created_at=NOW,
    )


def artifact_ref(
    artifact_id: str,
    artifact_kind: str,
    *,
    tenant_id: str = "tenant-a",
    run_id: str = "run-1",
) -> ArtifactRef:
    return ArtifactRef(
        artifact_id=artifact_id,
        artifact_kind=artifact_kind,
        tenant_id=tenant_id,
        run_id=run_id,
        fingerprint=HASH,
    )


def context(
    *,
    tenant_id: str = "tenant-a",
    model_input: str = "text",
) -> RunContext:
    return RunContext(
        tenant_id=tenant_id,
        subject_id="user-1",
        conversation_id="conversation-1",
        turn_id="turn-1",
        turn_fingerprint=fingerprint_text("turn"),
        model_input_mode="contextual",
        model_input_fingerprint=fingerprint_text(model_input),
        run_id="run-1",
        conversation_revision=4,
        subject_revision=7,
        scenario_ref=SCENARIO,
        dependency_lock=LOCK,
        deadline_at=NOW + timedelta(seconds=30),
    )
