"""Strict, provider-neutral domain contracts and invariants."""

from .assembly import (
    ActionCommitBoundary,
    ActiveRunFence,
    ClarificationPolicyDecision,
    LateFragmentResolution,
    MessageAssemblyResult,
    TurnCandidate,
    append_message,
    evaluate_candidate,
    next_clarification,
    resolve_late_fragment,
    snapshot_candidate,
    start_candidate,
)
from .base import ArtifactMeta, ArtifactModel, ArtifactRef, TenantScope, VersionedRef
from .limits import ExecutionLimits

__all__ = [
    "ActionCommitBoundary",
    "ActiveRunFence",
    "ArtifactMeta",
    "ArtifactModel",
    "ArtifactRef",
    "ClarificationPolicyDecision",
    "ExecutionLimits",
    "LateFragmentResolution",
    "MessageAssemblyResult",
    "TenantScope",
    "TurnCandidate",
    "VersionedRef",
    "append_message",
    "evaluate_candidate",
    "next_clarification",
    "resolve_late_fragment",
    "snapshot_candidate",
    "start_candidate",
]
