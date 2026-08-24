import { HttpClient, HttpHeaders, HttpParams } from '@angular/common/http';
import { inject, Injectable } from '@angular/core';
import { Observable } from 'rxjs';

import {
  AdminConversationDetail,
  AdminConversationPage,
  AdminPromotion,
  AdminPromotionPage,
  AdminRunInspection,
  AdminUser,
  AdminUserPage,
  CreateAdminPromotionRequest,
  CreateAdminUserRequest,
  CreateSimulatorRunRequest,
  HealthResponse,
  IngressMessageRequest,
  IngressMessageResponse,
  PublicConfigResponse,
  ScenarioCompilationResponse,
  ScenarioCompilerCatalog,
  ScenarioDraft,
  SetAdminPromotionEnabledRequest,
  SimulatorRunResponse,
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

  createUser(payload: CreateAdminUserRequest): Observable<AdminUser> {
    return this.http.post<AdminUser>(`${this.baseUrl}/v1/admin/users`, payload);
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

  createPromotion(payload: CreateAdminPromotionRequest): Observable<AdminPromotion> {
    return this.http.post<AdminPromotion>(
      `${this.baseUrl}/v1/admin/promotions`,
      payload,
    );
  }

  setPromotionEnabled(
    promotionId: string,
    enabled: boolean,
  ): Observable<AdminPromotion> {
    const payload: SetAdminPromotionEnabledRequest = { enabled };
    return this.http.post<AdminPromotion>(
      `${this.baseUrl}/v1/admin/promotions/${encodeURIComponent(promotionId)}/enabled`,
      payload,
    );
  }

  listConversations(
    afterConversationId: string | null,
    limit = 25,
  ): Observable<AdminConversationPage> {
    let params = new HttpParams().set('limit', limit);
    if (afterConversationId) {
      params = params.set('after_conversation_id', afterConversationId);
    }
    return this.http.get<AdminConversationPage>(
      `${this.baseUrl}/v1/admin/conversations`,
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
}
