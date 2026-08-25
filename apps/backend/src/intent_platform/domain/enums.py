from enum import StrEnum


class IntentId(StrEnum):
    BONUS_ELIGIBILITY = "bonus_eligibility"
    BONUS_REQUEST = "bonus_request"
    BONUS_REQUEST_STATUS = "bonus_request_status"
    PROMOTIONS = "promotions"
    PAYOUT_STATUS = "payout_status"
    DOCUMENT_STATUS = "document_status"
    TECHNICAL_ISSUE = "technical_issue"
    HUMAN_OPERATOR = "human_operator"
    # The two intents below answer from the turn alone: neither reads
    # authoritative data, and neither owns an action.
    GREETING = "greeting"
    UNKNOWN = "unknown"


class SemanticStatus(StrEnum):
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"
    AMBIGUOUS = "ambiguous"
    MALFORMED = "malformed"


class TurnCloseReason(StrEnum):
    QUIET_WINDOW = "quiet_window"
    HARD_WINDOW = "hard_window"
    MANUAL_SUBMIT = "manual_submit"
    MESSAGE_LIMIT = "message_limit"
    CHARACTER_LIMIT = "character_limit"


class TurnAssemblyStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


class MessageAssemblyDisposition(StrEnum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"
    ROLLOVER_REQUIRED = "rollover_required"
    REJECTED_OVERSIZE = "rejected_oversize"


class LateFragmentDisposition(StrEnum):
    SUPERSEDE_ACTIVE_RUN = "supersede_active_run"
    AUDIT_ONLY = "audit_only"


class RunContinuationDisposition(StrEnum):
    CONTINUE = "continue"
    SUPERSEDE_ACTIVE_RUN = "supersede_active_run"
    AUDIT_ONLY = "audit_only"


class ClarificationOutcome(StrEnum):
    CLARIFY = "clarify"
    HANDOFF = "handoff"


class ClarificationEpisodeStatus(StrEnum):
    IDLE = "idle"
    ACTIVE = "active"
    HANDOFF_COMMITTED = "handoff_committed"


class ClarificationQuestionType(StrEnum):
    REPHRASE = "rephrase"
    SPECIFIC_DETAILS = "specific_details"


class ClarificationTransitionDisposition(StrEnum):
    CLARIFICATION_COMMITTED = "clarification_committed"
    RESOLUTION_COMMITTED = "resolution_committed"
    HANDOFF_COMMITTED = "handoff_committed"


class ReadCallStatus(StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    COMPLETED = "completed"
    INSUFFICIENT = "insufficient"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"


class EvidenceAuthority(StrEnum):
    AUTHORITATIVE = "authoritative"
    DERIVED_DETERMINISTIC = "derived_deterministic"


class EvidenceRevisionScope(StrEnum):
    SUBJECT = "subject"
    CONVERSATION = "conversation"
    CATALOG = "catalog"
    PAYOUT = "payout"
    DOCUMENT = "document"


class EvidenceCompleteness(StrEnum):
    COMPLETE = "complete"
    INSUFFICIENT = "insufficient"
    CONFLICTING = "conflicting"
    FAILED = "failed"


class VerificationDecision(StrEnum):
    APPROVED = "approved"
    INELIGIBLE = "ineligible"
    NEEDS_CONTEXT = "needs_context"
    NEEDS_CLARIFICATION = "needs_clarification"
    REJECTED = "rejected"
    HANDOFF = "handoff"


class RiskLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    PROHIBITED = "prohibited"


class AuthorizationDecision(StrEnum):
    ALLOWED = "allowed"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    EXPIRED = "expired"
    REVOKED = "revoked"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


class ActionName(StrEnum):
    REQUEST_BONUS = "request_bonus"
    MARK_OPERATOR_REQUIRED = "mark_operator_required"
    STORE_REPLY = "store_reply"


class ReceiptStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    AMBIGUOUS = "ambiguous"
    REJECTED_STALE = "rejected_stale"
    CANCELLED = "cancelled"


class RunStatus(StrEnum):
    CREATED = "created"
    ASSEMBLING = "assembling"
    INFERRED = "inferred"
    RETRIEVING = "retrieving"
    EVIDENCE_READY = "evidence_ready"
    VERIFIED = "verified"
    PROPOSED = "proposed"
    AWAITING_APPROVAL = "awaiting_approval"
    AUTHORIZED = "authorized"
    COMMAND_READY = "command_ready"
    EXECUTING = "executing"
    RECONCILING = "reconciling"
    COMPLETED = "completed"
    NEEDS_CLARIFICATION = "needs_clarification"
    HANDOFF = "handoff"
    DENIED = "denied"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUPERSEDED = "superseded"
    DEAD_LETTERED = "dead_lettered"
