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

export interface ReplaceAdminUserProfileRequest {
  readonly country: string;
  readonly roles: readonly string[];
  readonly turnover: string;
  readonly total_deposit: string;
  readonly expected_revision: number;
}

export interface SetAdminUserActiveRequest {
  readonly active: boolean;
  readonly expected_revision: number;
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
  readonly expected_revision: number;
}

/** Authoritative catalog metadata; this shape is not an eligibility decision. */
export interface AdminBonus {
  readonly tenant_id: string;
  readonly bonus_id: string;
  readonly country: string;
  readonly required_roles: readonly string[];
  readonly active: boolean;
  readonly revision: number;
}

export interface AdminBonusPage {
  readonly tenant_id: string;
  readonly items: readonly AdminBonus[];
  readonly next_after_bonus_id: string | null;
}

export interface CreateAdminBonusRequest {
  readonly bonus_id: string;
  readonly country: string;
  readonly required_roles: readonly string[];
  readonly active: boolean;
}

export interface SetAdminBonusActiveRequest {
  readonly active: boolean;
  readonly expected_revision: number;
}

export type AdminConfigResourceKind = 'user' | 'promotion' | 'bonus';
export type AdminConfigOperation =
  | 'create'
  | 'replace_profile'
  | 'set_active'
  | 'set_enabled';
export type AdminConfigReceiptStatus =
  | 'completed'
  | 'failed'
  | 'ambiguous'
  | 'rejected_stale'
  | 'cancelled';

export interface AdminConfigTargetRef {
  readonly schema_version: '1.0';
  readonly tenant_id: string;
  readonly resource_kind: AdminConfigResourceKind;
  readonly resource_id: string;
}

export interface AdminConfigArtifactRef {
  readonly schema_version: '1.0';
  readonly artifact_id: string;
  readonly artifact_kind:
    | 'admin_config_proposal'
    | 'admin_config_authorization'
    | 'admin_config_command'
    | 'admin_config_receipt';
  readonly tenant_id: string;
  readonly fingerprint: string;
}

export interface AdminConfigReceipt {
  readonly schema_version: '1.0';
  readonly receipt_id: string;
  readonly tenant_id: string;
  readonly command_ref: AdminConfigArtifactRef;
  readonly operation: AdminConfigOperation;
  readonly target: AdminConfigTargetRef;
  readonly idempotency_key: string;
  readonly status: AdminConfigReceiptStatus;
  readonly before_revision: number;
  readonly after_revision: number;
  readonly result_fingerprint: string | null;
  readonly result_code: string;
  readonly completed_at: string;
}

export interface AdminBonusMutationResponse {
  readonly receipt: AdminConfigReceipt;
  readonly bonus: AdminBonus | null;
}

export interface AdminUserMutationResponse {
  readonly receipt: AdminConfigReceipt;
  readonly user: AdminUser | null;
}

export interface AdminPromotionMutationResponse {
  readonly receipt: AdminConfigReceipt;
  readonly promotion: AdminPromotion | null;
}

export interface AdminConversationSummary {
  readonly tenant_id: string;
  readonly conversation_id: string;
  readonly user_id: string;
  readonly user_email: string;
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
  readonly sort_by: AdminConversationSortField;
  readonly sort_direction: AdminSortDirection;
  readonly next_cursor: string | null;
}

export type AdminConversationSortField = 'updated_at' | 'conversation_id';
export type AdminSortDirection = 'asc' | 'desc';

export interface AdminConversationListQuery {
  readonly cursor: string | null;
  readonly limit?: number;
  readonly email?: string;
  readonly userId?: string;
  readonly conversationId?: string;
  readonly requiresOperator?: boolean;
  readonly preferredLanguage?: string;
  readonly sortBy: AdminConversationSortField;
  readonly sortDirection: AdminSortDirection;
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

export type AdminReplyDeliveryStatus = 'pending' | 'delivered' | 'failed' | 'missing';

/** Durable StoreReply outcome. Message content exists only with exact receipt proof. */
export interface AdminReplyDeliverySummary {
  readonly status: AdminReplyDeliveryStatus;
  readonly reason_code: string;
  readonly child_run_id: string | null;
  readonly receipt_id: string | null;
  readonly message_id: string | null;
  readonly message_sequence: number | null;
  readonly text: string | null;
  readonly language: string | null;
  readonly delivered_at: string | null;
}

export interface AdminRunSummary {
  readonly run_id: string;
  readonly turn_id: string;
  readonly status: string;
  readonly reason_code: string;
  readonly action: AdminRunAction | null;
  /** What the run composed. Not proof that anything was delivered. */
  readonly response_text: string | null;
  /** Receipt-backed projection; only `delivered` may expose stored message text. */
  readonly delivery: AdminReplyDeliverySummary;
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
  readonly messages_has_more: boolean;
  readonly turns_has_more: boolean;
  readonly runs_has_more: boolean;
}

export type AdminWorkerWindow = '15m' | '1h' | '24h';
export type AdminWorkerRuntimeState =
  | 'online'
  | 'busy'
  | 'stale'
  | 'stopped'
  | 'failed'
  | 'unknown'
  | 'instance_conflict';

export interface AdminWorkerCoverage {
  readonly scan_cap: number;
  readonly scanned_runs: number;
  readonly complete: boolean;
}

export interface AdminWorkerRuntimeStatus {
  readonly authority: 'diagnostic';
  readonly state: AdminWorkerRuntimeState;
  readonly worker_id: string | null;
  readonly instance_id: string | null;
  readonly started_at: string | null;
  readonly last_tick_started_at: string | null;
  readonly last_tick_finished_at: string | null;
  readonly current_stage: string | null;
  readonly last_status: string | null;
  readonly poll_seconds: number | null;
  readonly lease_seconds: number | null;
  readonly action_path_enabled: boolean | null;
  readonly active_instances: number;
}

export interface AdminWorkerQueueLane {
  readonly authority: 'durable';
  readonly ready: number;
  readonly scheduled: number;
  readonly leased_live: number;
  readonly expired_leases: number;
  readonly retries: number;
  readonly dead_letters: number;
  readonly oldest_due_at: string | null;
  readonly oldest_due_age_ms: number | null;
  readonly truncated: boolean;
}

export interface AdminWorkerQueues {
  readonly assembly_events: AdminWorkerQueueLane;
  readonly turn_candidates: AdminWorkerQueueLane;
  readonly run_launch: AdminWorkerQueueLane;
  readonly action_outbox: AdminWorkerQueueLane;
}

export interface AdminWorkerActivity {
  readonly authority: 'durable';
  readonly ingress_accepted: number;
  readonly turns_sealed: number;
  readonly runs_recorded: number;
  readonly commands_completed: number;
  readonly replies_delivered: number;
  readonly complete: boolean;
}

export interface AdminWorkerUsage {
  readonly authority: 'durable';
  readonly runs_with_usage: number;
  readonly model_calls: number;
  readonly model_call_ceiling: number;
  readonly max_model_calls_observed: number;
  readonly model_call_ceiling_violations: number;
  readonly input_tokens: number;
  readonly output_tokens: number;
  readonly total_tokens: number;
  readonly cached_input_tokens: number | null;
  readonly cost_microunits: number;
  readonly model_latency_ms: number;
  readonly read_calls: number;
  readonly max_parallel_reads: number;
  readonly complete: boolean;
}

export interface AdminWorkerFailure {
  readonly stage: string;
  readonly reason_code: string;
  readonly observed_at: string;
  readonly run_id: string | null;
  readonly command_id: string | null;
}

export interface AdminWorkerFailures {
  readonly authority: 'durable';
  readonly retries: number;
  readonly dead_letters: number;
  readonly reconciliation_required: number;
  readonly recent: readonly AdminWorkerFailure[];
  readonly complete: boolean;
}

export interface AdminWorkerTelemetry {
  readonly authority: 'diagnostic';
  readonly available: boolean;
  readonly grafana_url: string | null;
  readonly logs_url: string | null;
  readonly traces_url: string | null;
}

export interface AdminWorkerOperationsSnapshot {
  readonly tenant_id: string;
  readonly generated_at: string;
  readonly window: AdminWorkerWindow;
  readonly coverage: AdminWorkerCoverage;
  readonly runtime: AdminWorkerRuntimeStatus;
  readonly queues: AdminWorkerQueues;
  readonly activity: AdminWorkerActivity;
  readonly usage: AdminWorkerUsage;
  readonly failures: AdminWorkerFailures;
  readonly telemetry: AdminWorkerTelemetry;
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

export type SimulatorActionPreviewDisposition =
  | 'no_action'
  | 'denied'
  | 'approval_required'
  | 'authorized';

export type SimulatorActionName =
  | 'request_bonus'
  | 'mark_operator_required'
  | 'store_reply';

export type SimulatorAuthorizationDecision =
  | 'allowed'
  | 'denied'
  | 'approval_required'
  | 'expired'
  | 'revoked';

/** Product proposal/policy projection that cannot cross the commit boundary. */
export interface SimulatorActionPreview {
  readonly dry_run: true;
  readonly disposition: SimulatorActionPreviewDisposition;
  readonly reason_code: string;
  readonly action: SimulatorActionName | null;
  readonly authorization_decision: SimulatorAuthorizationDecision | null;
  readonly proposal_id: string | null;
  readonly authorization_id: string | null;
  readonly commit_attempted: false;
  readonly command_prepared: false;
  readonly receipt_created: false;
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
  readonly action_preview: SimulatorActionPreview | null;
}

export type ScenarioIntentId =
  | 'bonus_eligibility'
  | 'bonus_request'
  | 'bonus_request_status'
  | 'promotions'
  | 'payout_status'
  | 'document_status'
  | 'technical_issue'
  | 'human_operator'
  | 'greeting'
  | 'unknown';

export interface ScenarioCompilerCeilings {
  readonly max_intents_per_run: number;
  readonly max_read_calls_per_run: number;
  readonly max_parallel_reads_per_run: number;
}

export interface ScenarioCatalogBaseProfile {
  readonly profile_id: string;
  readonly allowed_intents: readonly ScenarioIntentId[];
  /** Exact authoring grants; tool-level purpose unions cannot grant an intent a read. */
  readonly read_capabilities: readonly ScenarioCatalogReadCapability[];
}

export interface ScenarioCatalogReadCapability {
  readonly intent_id: ScenarioIntentId;
  readonly tool_ref: VersionedReference;
  readonly purpose: string;
}

export interface ScenarioCatalogTool {
  readonly tool_ref: VersionedReference;
  readonly input_schema_ref: VersionedReference;
  readonly output_schema_ref: VersionedReference;
  readonly input_artifact_kinds: readonly string[];
  /** Exact tenant grant values. The editor never accepts a free-form purpose. */
  readonly purposes: readonly string[];
}

export interface ScenarioCompilerCatalog {
  readonly tenant_id: string;
  readonly compiler_ref: VersionedReference;
  readonly base_profiles: readonly ScenarioCatalogBaseProfile[];
  readonly tools: readonly ScenarioCatalogTool[];
  readonly ceilings: ScenarioCompilerCeilings;
}

export interface ScenarioDraftReadBinding {
  readonly binding_id: string;
  readonly intent_id: ScenarioIntentId;
  readonly tool_ref: VersionedReference;
  readonly purpose: string;
  readonly input_schema_ref: VersionedReference;
  readonly output_schema_ref: VersionedReference;
  readonly argument_artifact_kinds: readonly string[];
  readonly depends_on: readonly string[];
  readonly timeout_ms: number;
  readonly output_limit_bytes: number;
}

export interface ScenarioDraft {
  readonly definition_id: string;
  readonly version: string;
  readonly base_profile_id: string;
  readonly supported_intents: readonly ScenarioIntentId[];
  readonly read_bindings: readonly ScenarioDraftReadBinding[];
}

export type ScenarioCompilationDiagnosticCode =
  | 'unknown_base_profile'
  | 'duplicate_supported_intent'
  | 'unsupported_intent'
  | 'duplicate_binding_id'
  | 'binding_intent_not_supported'
  | 'tool_not_allowlisted'
  | 'tool_reference_mismatch'
  | 'tool_outside_base_profile'
  | 'read_capability_not_allowed'
  | 'schema_mismatch'
  | 'argument_shape_mismatch'
  | 'tenant_grant_denied'
  | 'duplicate_dependency'
  | 'unknown_dependency'
  | 'dependency_cycle'
  | 'dependency_depth_exceeded'
  | 'cross_intent_dependency'
  | 'read_call_limit_exceeded'
  | 'parallel_read_limit_exceeded'
  | 'invalid_scenario_definition';

export interface ScenarioCompilationDiagnostic {
  readonly code: ScenarioCompilationDiagnosticCode;
  readonly path: readonly string[];
  readonly message: string;
}

export interface ScenarioActionBindingLock {
  readonly action: string;
  readonly action_ref: VersionedReference;
  readonly binding_ref: VersionedReference;
  readonly executor_ref: VersionedReference;
}

export interface ScenarioDependencyLock {
  readonly scenario: VersionedReference;
  readonly prompt_bundle: VersionedReference;
  readonly model_profile: VersionedReference;
  readonly policies: readonly VersionedReference[];
  readonly tools: readonly VersionedReference[];
  readonly verifiers: readonly VersionedReference[];
  readonly authenticators: readonly VersionedReference[];
  readonly approval_roles: readonly string[];
  readonly actions: readonly VersionedReference[];
  readonly action_bindings: readonly ScenarioActionBindingLock[];
}

export interface CompiledScenarioDefinition {
  readonly tenant_id: string;
  readonly scenario_ref: VersionedReference;
  readonly lifecycle_status: 'active' | 'inactive';
  readonly publication_status: 'draft' | 'published';
  readonly supported_intents: readonly ScenarioIntentId[];
  readonly dependency_lock: ScenarioDependencyLock;
  readonly read_bindings: readonly ScenarioDraftReadBinding[];
}

export interface ScenarioCompilationAudit {
  readonly compilation_id: string;
  readonly tenant_id: string;
  readonly compiler_ref: VersionedReference;
  readonly base_profile_id: string;
  readonly draft_fingerprint: string;
  readonly catalog_fingerprint: string;
  readonly created_at: string;
}

export interface ScenarioCompilationResponse {
  readonly status: 'compiled' | 'rejected';
  readonly audit_trace: ScenarioCompilationAudit;
  readonly diagnostics: readonly ScenarioCompilationDiagnostic[];
  readonly scenario: CompiledScenarioDefinition | null;
}

export type ScenarioLifecycleOperation =
  | 'create_draft'
  | 'publish'
  | 'activate'
  | 'rollback'
  | 'revoke';

export interface AdminScenarioVersion {
  readonly schema_version: '1.0';
  readonly tenant_id: string;
  readonly lane: 'read-runtime';
  readonly provenance: 'authority-free';
  readonly definition: CompiledScenarioDefinition;
  readonly definition_fingerprint: string;
  readonly record_fingerprint: string;
  readonly lifecycle_status: 'active' | 'inactive' | 'revoked';
  readonly publication_status: 'draft' | 'published';
  readonly state_revision: number;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface AdminScenarioVersionPage {
  readonly schema_version: '1.0';
  readonly tenant_id: string;
  readonly lane: 'read-runtime';
  readonly items: readonly AdminScenarioVersion[];
  readonly next_after_scenario_ref: VersionedReference | null;
}

export interface AdminScenarioAssignment {
  readonly tenant_id: string;
  readonly assignment_key: string;
  readonly scenario_ref: VersionedReference | null;
  readonly scenario_state_revision: number | null;
  readonly assignment_revision: number;
  readonly created_at: string;
  readonly updated_at: string;
}

export interface AdminScenarioAssignmentResponse {
  readonly assignment: AdminScenarioAssignment | null;
}

export interface AdminScenarioLifecycleReceipt {
  readonly receipt_id: string;
  readonly tenant_id: string;
  readonly command_ref: {
    readonly artifact_id: string;
    readonly artifact_kind: 'scenario_lifecycle_command';
    readonly tenant_id: string;
    readonly fingerprint: string;
  };
  readonly operation: ScenarioLifecycleOperation;
  readonly scenario_ref: VersionedReference;
  readonly idempotency_key: string;
  readonly status:
    | 'completed'
    | 'failed'
    | 'ambiguous'
    | 'rejected_stale'
    | 'cancelled';
  readonly before_revision: number;
  readonly after_revision: number;
  readonly result_fingerprint: string | null;
  readonly result_code: string;
  readonly completed_at: string;
}

export interface AdminScenarioLifecycleResponse {
  readonly receipt: AdminScenarioLifecycleReceipt;
  readonly version: AdminScenarioVersion | null;
}

export interface AdminScenarioLifecycleRequest {
  readonly scenario_ref: VersionedReference;
  readonly expected_revision: number;
}
