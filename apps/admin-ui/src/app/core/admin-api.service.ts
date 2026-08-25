import { HttpClient, HttpHeaders, HttpParams } from '@angular/common/http';
import { inject, Injectable } from '@angular/core';
import { Observable } from 'rxjs';

import {
  AdminBonus,
  AdminBonusMutationResponse,
  AdminBonusPage,
  AdminConversationDetail,
  AdminConversationListQuery,
  AdminConversationPage,
  AdminPromotion,
  AdminPromotionMutationResponse,
  AdminPromotionPage,
  AdminRunInspection,
  AdminScenarioAssignmentResponse,
  AdminScenarioLifecycleRequest,
  AdminScenarioLifecycleResponse,
  AdminScenarioVersionPage,
  AdminUser,
  AdminUserMutationResponse,
  AdminUserPage,
  AdminWorkerOperationsSnapshot,
  AdminWorkerWindow,
  CreateAdminBonusRequest,
  CreateAdminPromotionRequest,
  CreateAdminUserRequest,
  CreateSimulatorRunRequest,
  HealthResponse,
  IngressMessageRequest,
  IngressMessageResponse,
  PublicConfigResponse,
  ReplaceAdminUserProfileRequest,
  ScenarioCompilationResponse,
  ScenarioCompilerCatalog,
  ScenarioDraft,
  ScenarioLifecycleOperation,
  SetAdminBonusActiveRequest,
  SetAdminPromotionEnabledRequest,
  SetAdminUserActiveRequest,
  SimulatorRunResponse,
  VersionedReference,
} from './api.models';
import { RUNTIME_CONFIG } from './runtime-config';

@Injectable({ providedIn: 'root' })
export class AdminApiService {
  private readonly http = inject(HttpClient);
  private readonly baseUrl = inject(RUNTIME_CONFIG).apiBaseUrl;

  getLiveness(): Observable<HealthResponse> {
    return this.http.get<HealthResponse>(`${this.baseUrl}/health/live`);
  }

  getPublicConfig(): Observable<PublicConfigResponse> {
    return this.http.get<PublicConfigResponse>(`${this.baseUrl}/health/config`);
  }

  listUsers(afterUserId: string | null, limit = 25): Observable<AdminUserPage> {
    let params = new HttpParams().set('limit', limit);
    if (afterUserId) {
      params = params.set('after_user_id', afterUserId);
    }
    return this.http.get<AdminUserPage>(`${this.baseUrl}/v1/admin/users`, {
      params,
    });
  }

  searchUsers(emailPrefix: string, limit = 25): Observable<AdminUserPage> {
    const params = new HttpParams()
      .set('limit', limit)
      .set('email_prefix', emailPrefix);
    return this.http.get<AdminUserPage>(`${this.baseUrl}/v1/admin/users`, {
      params,
    });
  }

  getUser(userId: string): Observable<AdminUser> {
    return this.http.get<AdminUser>(
      `${this.baseUrl}/v1/admin/users/${encodeURIComponent(userId)}`,
    );
  }

  createUser(
    payload: CreateAdminUserRequest,
    idempotencyKey: string,
  ): Observable<AdminUserMutationResponse> {
    return this.http.post<AdminUserMutationResponse>(
      `${this.baseUrl}/v1/admin/users`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }

  replaceUserProfile(
    userId: string,
    payload: ReplaceAdminUserProfileRequest,
    idempotencyKey: string,
  ): Observable<AdminUserMutationResponse> {
    return this.http.post<AdminUserMutationResponse>(
      `${this.baseUrl}/v1/admin/users/${encodeURIComponent(userId)}/profile`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }

  setUserActive(
    userId: string,
    active: boolean,
    expectedRevision: number,
    idempotencyKey: string,
  ): Observable<AdminUserMutationResponse> {
    const payload: SetAdminUserActiveRequest = {
      active,
      expected_revision: expectedRevision,
    };
    return this.http.post<AdminUserMutationResponse>(
      `${this.baseUrl}/v1/admin/users/${encodeURIComponent(userId)}/active`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }

  listPromotions(
    afterPromotionId: string | null,
    limit = 25,
  ): Observable<AdminPromotionPage> {
    let params = new HttpParams().set('limit', limit);
    if (afterPromotionId) {
      params = params.set('after_promotion_id', afterPromotionId);
    }
    return this.http.get<AdminPromotionPage>(`${this.baseUrl}/v1/admin/promotions`, {
      params,
    });
  }

  createPromotion(
    payload: CreateAdminPromotionRequest,
    idempotencyKey: string,
  ): Observable<AdminPromotionMutationResponse> {
    return this.http.post<AdminPromotionMutationResponse>(
      `${this.baseUrl}/v1/admin/promotions`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }

  setPromotionEnabled(
    promotionId: string,
    enabled: boolean,
    expectedRevision: number,
    idempotencyKey: string,
  ): Observable<AdminPromotionMutationResponse> {
    const payload: SetAdminPromotionEnabledRequest = {
      enabled,
      expected_revision: expectedRevision,
    };
    return this.http.post<AdminPromotionMutationResponse>(
      `${this.baseUrl}/v1/admin/promotions/${encodeURIComponent(promotionId)}/enabled`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }

  listBonuses(afterBonusId: string | null, limit = 25): Observable<AdminBonusPage> {
    let params = new HttpParams().set('limit', limit);
    if (afterBonusId) {
      params = params.set('after_bonus_id', afterBonusId);
    }
    return this.http.get<AdminBonusPage>(`${this.baseUrl}/v1/admin/bonuses`, {
      params,
    });
  }

  createBonus(
    payload: CreateAdminBonusRequest,
    idempotencyKey: string,
  ): Observable<AdminBonusMutationResponse> {
    return this.http.post<AdminBonusMutationResponse>(
      `${this.baseUrl}/v1/admin/bonuses`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }

  setBonusActive(
    bonusId: string,
    active: boolean,
    expectedRevision: number,
    idempotencyKey: string,
  ): Observable<AdminBonusMutationResponse> {
    const payload: SetAdminBonusActiveRequest = {
      active,
      expected_revision: expectedRevision,
    };
    return this.http.post<AdminBonusMutationResponse>(
      `${this.baseUrl}/v1/admin/bonuses/${encodeURIComponent(bonusId)}/active`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }

  listConversations(query: AdminConversationListQuery): Observable<AdminConversationPage> {
    let params = new HttpParams()
      .set('limit', query.limit ?? 25)
      .set('sort_by', query.sortBy)
      .set('sort_direction', query.sortDirection);
    if (query.cursor) {
      params = params.set('cursor', query.cursor);
    }
    if (query.email) {
      params = params.set('email', query.email);
    }
    if (query.userId) {
      params = params.set('user_id', query.userId);
    }
    if (query.conversationId) {
      params = params.set('conversation_id', query.conversationId);
    }
    if (query.requiresOperator !== undefined) {
      params = params.set('requires_operator', query.requiresOperator);
    }
    if (query.preferredLanguage) {
      params = params.set('preferred_language', query.preferredLanguage);
    }
    return this.http.get<AdminConversationPage>(
      `${this.baseUrl}/v1/admin/conversations`,
      { params },
    );
  }

  getWorkerOperations(
    window: AdminWorkerWindow,
  ): Observable<AdminWorkerOperationsSnapshot> {
    const params = new HttpParams().set('window', window);
    return this.http.get<AdminWorkerOperationsSnapshot>(
      `${this.baseUrl}/v1/admin/operations/worker`,
      { params },
    );
  }

  getConversation(conversationId: string): Observable<AdminConversationDetail> {
    return this.http.get<AdminConversationDetail>(
      `${this.baseUrl}/v1/admin/conversations/${encodeURIComponent(conversationId)}`,
    );
  }

  getRun(runId: string): Observable<AdminRunInspection> {
    return this.http.get<AdminRunInspection>(
      `${this.baseUrl}/v1/admin/runs/${encodeURIComponent(runId)}`,
    );
  }

  sendIngressMessage(
    payload: IngressMessageRequest,
    trustedEmail: string,
    sourceLanguage: string,
  ): Observable<IngressMessageResponse> {
    const headers = new HttpHeaders({
      'X-MAS-Trusted-Email': trustedEmail,
      'X-MAS-Source-Language': sourceLanguage,
    });
    return this.http.post<IngressMessageResponse>(
      `${this.baseUrl}/v1/ingress/messages`,
      payload,
      { headers },
    );
  }

  createSimulatorRun(
    payload: CreateSimulatorRunRequest,
    trustedEmail: string,
    sourceLanguage: string,
  ): Observable<SimulatorRunResponse> {
    const headers = new HttpHeaders({
      'X-MAS-Trusted-Email': trustedEmail,
      'X-MAS-Source-Language': sourceLanguage,
    });
    return this.http.post<SimulatorRunResponse>(
      `${this.baseUrl}/v1/admin/simulator/runs`,
      payload,
      { headers },
    );
  }

  getScenarioEditorCatalog(): Observable<ScenarioCompilerCatalog> {
    return this.http.get<ScenarioCompilerCatalog>(
      `${this.baseUrl}/v1/admin/scenario-editor/catalog`,
    );
  }

  compileScenarioDraft(
    payload: ScenarioDraft,
  ): Observable<ScenarioCompilationResponse> {
    return this.http.post<ScenarioCompilationResponse>(
      `${this.baseUrl}/v1/admin/scenario-editor/compile`,
      payload,
    );
  }

  listScenarioVersions(
    after: VersionedReference | null,
    limit = 25,
  ): Observable<AdminScenarioVersionPage> {
    let params = new HttpParams().set('limit', limit);
    if (after) {
      params = params
        .set('after_definition_id', after.definition_id)
        .set('after_version', after.version)
        .set('after_fingerprint', after.fingerprint);
    }
    return this.http.get<AdminScenarioVersionPage>(
      `${this.baseUrl}/v1/admin/scenario-editor/versions`,
      { params },
    );
  }

  getActiveScenarioAssignment(): Observable<AdminScenarioAssignmentResponse> {
    return this.http.get<AdminScenarioAssignmentResponse>(
      `${this.baseUrl}/v1/admin/scenario-editor/active`,
    );
  }

  createScenarioDraft(
    payload: ScenarioDraft,
    idempotencyKey: string,
  ): Observable<AdminScenarioLifecycleResponse> {
    return this.http.post<AdminScenarioLifecycleResponse>(
      `${this.baseUrl}/v1/admin/scenario-editor/drafts`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }

  transitionScenario(
    operation: Exclude<ScenarioLifecycleOperation, 'create_draft'>,
    payload: AdminScenarioLifecycleRequest,
    idempotencyKey: string,
  ): Observable<AdminScenarioLifecycleResponse> {
    return this.http.post<AdminScenarioLifecycleResponse>(
      `${this.baseUrl}/v1/admin/scenario-editor/${operation}`,
      payload,
      { headers: new HttpHeaders({ 'Idempotency-Key': idempotencyKey }) },
    );
  }
}
