export interface HealthResponse {
  readonly status: string;
}

export interface PublicConfigResponse {
  readonly environment: string;
  readonly ingress_source: string;
  readonly ingress_max_request_bytes: number;
  readonly simulator_max_request_bytes: number;
  readonly mongo_database: string;
  readonly openai_configured: boolean;
  readonly openai_model: string;
}

export interface ApiErrorResponse {
  readonly code: string;
  readonly detail: string;
}

export interface AdminUser {
  readonly tenant_id: string;
  readonly user_id: string;
  readonly email: string;
  readonly country: string;
  readonly roles: readonly string[];
  readonly turnover: string;
  readonly total_deposit: string;
  readonly is_active: boolean;
  readonly revision: number;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface AdminUserPage {
  readonly tenant_id: string;
  readonly items: readonly AdminUser[];
  readonly next_after_user_id: string | null;
}

export interface CreateAdminUserRequest {
  readonly email: string;
  readonly country: string;
  readonly roles: readonly string[];
  readonly turnover: string;
  readonly total_deposit: string;
  readonly is_active: boolean;
}

export interface AdminPromotionPresentation {
  readonly language: string;
  readonly name: string;
  readonly description: string;
}

export interface AdminPromotion {
  readonly tenant_id: string;
  readonly promotion_id: string;
  readonly eligible_countries: readonly string[];
  readonly presentations: readonly AdminPromotionPresentation[];
  readonly enabled: boolean;
  readonly active_from: string;
  readonly active_until: string | null;
  readonly revision: number;
}

export interface AdminPromotionPage {
  readonly tenant_id: string;
  readonly items: readonly AdminPromotion[];
  readonly next_after_promotion_id: string | null;
}

export interface CreateAdminPromotionRequest {
  readonly promotion_id: string;
  readonly eligible_countries: readonly string[];
  readonly presentations: readonly AdminPromotionPresentation[];
  readonly enabled: boolean;
  readonly active_from: string;
  readonly active_until: string | null;
}

export interface SetAdminPromotionEnabledRequest {
  readonly enabled: boolean;
}

export interface AdminConversationSummary {
  readonly tenant_id: string;
  readonly conversation_id: string;
  readonly user_id: string;
  readonly preferred_language: string;
  readonly revision: number;
  readonly last_message_sequence: number;
  readonly requires_operator: boolean;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface AdminConversationPage {
  readonly tenant_id: string;
  readonly items: readonly AdminConversationSummary[];
  readonly next_after_conversation_id: string | null;
}

export interface AdminConversationMessage {
  readonly message_id: string;
  readonly sequence: number;
  readonly direction: 'inbound' | 'outbound' | 'system';
  readonly text: string;
  readonly language: string;
  readonly created_at: string;
}

export type AdminRunAction =
  | 'no_action'
  | 'denied'
  | 'approval_required'
  | 'commit_refused'
  | 'enqueued';

export interface AdminRunSummary {
  readonly run_id: string;
  readonly turn_id: string;
  readonly status: string;
  readonly reason_code: string;
  readonly action: AdminRunAction | null;
  /** What the run composed. Not proof that anything was delivered. */
  readonly response_text: string | null;
  readonly created_at: string;
}

export type AdminTurnCloseReason =
  | 'quiet_window'
  | 'hard_window'
  | 'max_messages'
  | 'max_characters'
  | 'manual_submit';

/** One sealed turn and the messages the assembler folded into it. */
export interface AdminTurnSummary {
  readonly turn_id: string;
  readonly message_ids: readonly string[];
  readonly close_reason: AdminTurnCloseReason;
  readonly closed_at: string;
  readonly run_id: string | null;
  readonly dead_lettered: boolean;
}

export interface AdminConversationDetail {
  readonly conversation: AdminConversationSummary;
  readonly messages: readonly AdminConversationMessage[];
  readonly turns: readonly AdminTurnSummary[];
  readonly runs: readonly AdminRunSummary[];
}

export interface IngressMessageRequest {
  readonly source_event_id: string;
  readonly conversation_key: string;
  readonly message_text: string;
  readonly idempotency_key: string;
}

export interface IngressMessageResponse {
  readonly disposition: 'accepted' | 'deduplicated';
  readonly receipt_id: string;
  readonly message_id: string;
  readonly conversation_id: string;
}

export interface AdminRunUsage {
  readonly input_tokens: number;
  readonly output_tokens: number;
  readonly total_tokens: number;
  readonly latency_ms: number;
  readonly cost_microunits: number;
}

export interface AdminUnderstoodIntent {
  readonly intent_id: string;
  readonly confidence: number;
  readonly explicit_action_requested: boolean;
  readonly missing_fields: readonly string[];
}

export interface AdminUnderstandingAudit {
  readonly outcome: 'succeeded' | 'failed_closed';
  readonly language: string | null;
  readonly semantic_status: string | null;
  readonly intents: readonly AdminUnderstoodIntent[];
  readonly model_calls_used: number;
  readonly usage: AdminRunUsage;
  readonly failure_reason: string | null;
}

export interface AdminReadCallAudit {
  readonly call_id: string;
  readonly intent_id: string;
  readonly tool_ref: VersionedReference;
  readonly status: string;
  readonly error_code: string | null;
  readonly evidence_ids: readonly string[];
  readonly duration_ms: number;
}

export interface AdminEvidenceAudit {
  readonly evidence_id: string;
  readonly intent_id: string;
  readonly source_ref: VersionedReference;
  readonly classification: string;
  readonly resource_id: string;
  readonly source_revision: number;
  readonly fact_count: number;
}

export interface AdminIntentVerificationAudit {
  readonly intent_id: string;
  readonly decision: string;
  readonly reason_codes: readonly string[];
  readonly evidence_ids: readonly string[];
  readonly action_allowed: boolean;
}

export interface AdminVerificationAudit {
  readonly verifier_ref: VersionedReference;
  readonly aggregate_decision: string;
  readonly intent_results: readonly AdminIntentVerificationAudit[];
}

export interface AdminAuthorizationAudit {
  readonly proposal_id: string;
  readonly intent_id: string;
  readonly action: string;
  readonly risk_level: string;
  readonly decision: string;
  readonly reason_codes: readonly string[];
  readonly policy_refs: readonly VersionedReference[];
  readonly emergency_deny_epoch: number;
  readonly command_id: string | null;
}

export interface AdminRunAudit {
  readonly disposition: AdminRunAction | null;
  readonly reason_code: string;
  readonly raw_input: string;
  readonly understanding: AdminUnderstandingAudit;
  readonly reads: readonly AdminReadCallAudit[];
  readonly evidence: readonly AdminEvidenceAudit[];
  readonly verification: AdminVerificationAudit | null;
  readonly authorization: AdminAuthorizationAudit | null;
  readonly response_text: string | null;
}

export interface AdminCommandSummary {
  readonly command_id: string;
  readonly action: string;
  readonly status: string;
  readonly attempt_count: number;
  readonly idempotency_key: string;
  readonly last_reason_code: string | null;
}

export interface AdminReceiptSummary {
  readonly receipt_id: string;
  readonly command_id: string;
  readonly status: string;
  readonly result_code: string;
  readonly reconciliation_required: boolean;
  readonly before_subject_revision: number;
  readonly after_subject_revision: number;
  readonly before_conversation_revision: number;
  readonly after_conversation_revision: number;
}

export interface AdminRunInspection {
  readonly tenant_id: string;
  readonly run_id: string;
  readonly conversation_id: string;
  readonly turn_id: string;
  readonly status: string;
  readonly reason_code: string;
  readonly created_at: string;
  readonly audit: AdminRunAudit | null;
  readonly commands: readonly AdminCommandSummary[];
  readonly receipts: readonly AdminReceiptSummary[];
}

export type SimulatorMessageRole = 'user' | 'assistant';

export interface SimulatorHistoryMessage {
  readonly role: SimulatorMessageRole;
  readonly text: string;
}

export interface SimulatorTurnMessage {
  readonly message_id: string;
  readonly text: string;
}

export interface CreateSimulatorRunRequest {
  readonly simulation_id: string;
  readonly conversation_key: string;
  readonly history: readonly SimulatorHistoryMessage[];
  readonly turn_messages: readonly SimulatorTurnMessage[];
}

export interface VersionedReference {
  readonly kind: string;
  readonly definition_id: string;
  readonly version: string;
  readonly fingerprint: string;
}

export interface SimulatorUnderstandingIntent {
  readonly intent_id: string;
  readonly confidence: number;
  readonly explicit_action_requested: boolean;
  readonly missing_fields: readonly string[];
}

export interface SimulatorModelUsage {
  readonly input_tokens: number;
  readonly output_tokens: number;
  readonly cached_input_tokens: number;
  readonly total_tokens: number;
  readonly latency_ms: number;
  readonly cost_microunits: number;
}

export interface SimulatorUnderstandingTrace {
  readonly outcome: 'succeeded' | 'failed_closed';
  readonly language: string | null;
  readonly semantic_status: string | null;
  readonly intents: readonly SimulatorUnderstandingIntent[];
  readonly attempt_statuses: readonly string[];
  readonly usage: SimulatorModelUsage;
  readonly failure_reason: string | null;
}

export interface SimulatorReadTrace {
  readonly call_id: string;
  readonly intent_id: string;
  readonly tool_ref: VersionedReference;
  readonly status: string;
  readonly error_code: string | null;
  readonly evidence_ids: readonly string[];
}

export interface SimulatorIntentResult {
  readonly intent_id: string;
  readonly decision: string;
  readonly reason_codes: readonly string[];
  readonly evidence_ids: readonly string[];
  readonly text: string;
  readonly action_executed: false;
}

export interface SimulatorRunResponse {
  readonly tenant_id: string;
  readonly simulation_id: string;
  readonly run_id: string;
  readonly status: 'completed' | 'failed_closed';
  readonly scenario_ref: VersionedReference;
  readonly understanding: SimulatorUnderstandingTrace;
  readonly reads: readonly SimulatorReadTrace[];
  readonly aggregate_decision: string | null;
  readonly partial: boolean;
  readonly clarification_required: boolean;
  readonly handoff_required: boolean;
  readonly response_text: string | null;
  readonly intent_results: readonly SimulatorIntentResult[];
}
