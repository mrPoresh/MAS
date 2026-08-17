from __future__ import annotations

from pydantic import BaseModel

from intent_platform.domain.assembly import (
    ActionCommitBoundary,
    ActiveRunFence,
    ClarificationPolicyDecision,
    LateFragmentResolution,
    MessageAssemblyResult,
    TurnCandidate,
)
from intent_platform.domain.context import (
    InboundEnvelope,
    MessageRecord,
    RunContext,
    TurnSnapshot,
)
from intent_platform.domain.decisions import (
    ActionProposal,
    ApprovalRecord,
    ApproverPrincipal,
    AuthorizationRecord,
    VerificationResult,
)
from intent_platform.domain.evidence import EvidenceBundle, EvidenceItem
from intent_platform.domain.execution import ActionCommand, ExecutionReceipt
from intent_platform.domain.inference import UnderstandingResult
from intent_platform.domain.retrieval import ReadCallResult, ReadPlan
from intent_platform.domain.run import RunCheckpoint

PUBLIC_DOMAIN_SCHEMA_MODELS: tuple[type[BaseModel], ...] = (
    InboundEnvelope,
    MessageRecord,
    TurnSnapshot,
    TurnCandidate,
    MessageAssemblyResult,
    ActionCommitBoundary,
    ActiveRunFence,
    LateFragmentResolution,
    ClarificationPolicyDecision,
    RunContext,
    UnderstandingResult,
    ReadPlan,
    ReadCallResult,
    EvidenceItem,
    EvidenceBundle,
    VerificationResult,
    ActionProposal,
    AuthorizationRecord,
    ApprovalRecord,
    ApproverPrincipal,
    ActionCommand,
    ExecutionReceipt,
    RunCheckpoint,
)
