"""Strict, provider-neutral domain contracts and invariants."""

from .assembly import (
    ActionCommitBoundary,
    ActiveRunFence,
    ClarificationEpisodeState,
    ClarificationEpisodeTransition,
    ClarificationPolicyDecision,
    LateFragmentResolution,
    MessageAssemblyResult,
    TurnCandidate,
    append_message,
    commit_clarification_transition,
    commit_resolution_transition,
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
    "ClarificationEpisodeState",
    "ClarificationEpisodeTransition",
    "ClarificationPolicyDecision",
    "ExecutionLimits",
    "LateFragmentResolution",
    "MessageAssemblyResult",
    "TenantScope",
    "TurnCandidate",
    "VersionedRef",
    "append_message",
    "commit_clarification_transition",
    "commit_resolution_transition",
    "evaluate_candidate",
    "next_clarification",
    "resolve_late_fragment",
    "snapshot_candidate",
    "start_candidate",
]
