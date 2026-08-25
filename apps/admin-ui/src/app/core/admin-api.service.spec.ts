import { provideHttpClient } from '@angular/common/http';
import {
  HttpTestingController,
  provideHttpClientTesting,
} from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { AdminApiService } from './admin-api.service';
import { RUNTIME_CONFIG } from './runtime-config';

describe('AdminApiService', () => {
  let api: AdminApiService;
  let http: HttpTestingController;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: RUNTIME_CONFIG, useValue: { apiBaseUrl: '/api' } },
      ],
    });
    api = TestBed.inject(AdminApiService);
    http = TestBed.inject(HttpTestingController);
  });

  afterEach(() => http.verify());

  it('uses the backend keyset names for user pages', () => {
    api.listUsers('user-10', 25).subscribe();

    const request = http.expectOne(
      '/api/v1/admin/users?limit=25&after_user_id=user-10',
    );
    expect(request.request.method).toBe('GET');
    request.flush({ tenant_id: 'tenant-a', items: [], next_after_user_id: null });
  });

  it('uses the bounded indexed email-prefix user search contract', () => {
    api.searchUsers('customer+', 25).subscribe();

    const request = http.expectOne(
      '/api/v1/admin/users?limit=25&email_prefix=customer%2B',
    );
    expect(request.request.method).toBe('GET');
    expect(request.request.params.has('after_user_id')).toBe(false);
    request.flush({ tenant_id: 'tenant-a', items: [], next_after_user_id: null });
  });

  it('uses bounded user profile and active mutation routes', () => {
    api.getUser('user/1').subscribe();
    const get = http.expectOne('/api/v1/admin/users/user%2F1');
    expect(get.request.method).toBe('GET');
    get.flush({});

    const profile = {
      country: 'PL', roles: ['vip'], turnover: '10', total_deposit: '5',
      expected_revision: 3,
    };
    api.replaceUserProfile('user/1', profile, 'profile-key').subscribe();
    const replace = http.expectOne('/api/v1/admin/users/user%2F1/profile');
    expect(replace.request.method).toBe('POST');
    expect(replace.request.body).toEqual(profile);
    expect(replace.request.headers.get('Idempotency-Key')).toBe('profile-key');
    replace.flush({ receipt: {}, user: null });

    api.setUserActive('user/1', false, 4, 'active-key').subscribe();
    const active = http.expectOne('/api/v1/admin/users/user%2F1/active');
    expect(active.request.method).toBe('POST');
    expect(active.request.body).toEqual({ active: false, expected_revision: 4 });
    expect(active.request.headers.get('Idempotency-Key')).toBe('active-key');
    active.flush({ receipt: {}, user: null });
  });

  it('sends only allowlisted conversation filters and the opaque cursor', () => {
    api.listConversations({ cursor: 'opaque', limit: 25,
      email: 'user@example.test', userId: 'user-1', conversationId: 'conversation-1',
      requiresOperator: true, preferredLanguage: 'pl',
      sortBy: 'updated_at', sortDirection: 'desc' }).subscribe();

    const request = http.expectOne((candidate) =>
      candidate.url === '/api/v1/admin/conversations' &&
      candidate.params.get('cursor') === 'opaque' &&
      candidate.params.get('email') === 'user@example.test' &&
      candidate.params.get('user_id') === 'user-1' &&
      candidate.params.get('conversation_id') === 'conversation-1' &&
      candidate.params.get('requires_operator') === 'true' &&
      candidate.params.get('preferred_language') === 'pl' &&
      candidate.params.get('sort_by') === 'updated_at' &&
      candidate.params.get('sort_direction') === 'desc');
    expect(request.request.method).toBe('GET');
    expect(request.request.params.has('after_conversation_id')).toBe(false);
    request.flush({ tenant_id: 'tenant-a', items: [], sort_by: 'updated_at',
      sort_direction: 'desc', next_cursor: null });
  });

  it('loads the tenant-scoped worker snapshot with an allowlisted window', () => {
    api.getWorkerOperations('1h').subscribe();
    const request = http.expectOne('/api/v1/admin/operations/worker?window=1h');
    expect(request.request.method).toBe('GET');
    request.flush({});
  });

  it('uses the backend keyset names for promotion pages', () => {
    api.listPromotions('promo-a', 25).subscribe();

    const request = http.expectOne(
      '/api/v1/admin/promotions?limit=25&after_promotion_id=promo-a',
    );
    expect(request.request.method).toBe('GET');
    request.flush({ tenant_id: 'tenant-a', items: [], next_after_promotion_id: null });
  });

  it('sends receipt-backed user and promotion mutations with exact keys and CAS', () => {
    const user = {
      email: 'user@example.test',
      country: 'PL',
      roles: ['vip'],
      turnover: '0',
      total_deposit: '0',
      is_active: true,
    };
    api.createUser(user, 'user-create-key').subscribe();
    const userCreate = http.expectOne('/api/v1/admin/users');
    expect(userCreate.request.body).toEqual(user);
    expect(userCreate.request.headers.get('Idempotency-Key')).toBe('user-create-key');
    userCreate.flush({ receipt: {}, user: null });

    const promotion = {
      promotion_id: 'promo-a',
      eligible_countries: ['PL'],
      presentations: [{ language: 'pl', name: 'A', description: 'B' }],
      enabled: true,
      active_from: '2026-08-17T12:00:00Z',
      active_until: null,
    };
    api.createPromotion(promotion, 'promotion-create-key').subscribe();
    const promotionCreate = http.expectOne('/api/v1/admin/promotions');
    expect(promotionCreate.request.body).toEqual(promotion);
    expect(promotionCreate.request.headers.get('Idempotency-Key')).toBe(
      'promotion-create-key',
    );
    promotionCreate.flush({ receipt: {}, promotion: null });

    api
      .setPromotionEnabled('promo-a', false, 7, 'promotion-toggle-key')
      .subscribe();
    const toggle = http.expectOne('/api/v1/admin/promotions/promo-a/enabled');
    expect(toggle.request.body).toEqual({ enabled: false, expected_revision: 7 });
    expect(toggle.request.headers.get('Idempotency-Key')).toBe(
      'promotion-toggle-key',
    );
    toggle.flush({ receipt: {}, promotion: null });
  });

  it('uses bounded bonus paths and escapes the bonus id', () => {
    api.listBonuses('bonus-a', 25).subscribe();
    const list = http.expectOne(
      '/api/v1/admin/bonuses?limit=25&after_bonus_id=bonus-a',
    );
    expect(list.request.method).toBe('GET');
    list.flush({ tenant_id: 'tenant-a', items: [], next_after_bonus_id: null });

    const payload = {
      bonus_id: 'bonus-a',
      country: 'PL',
      required_roles: ['vip'],
      active: true,
    };
    api.createBonus(payload, 'bonus-create-key').subscribe();
    const create = http.expectOne('/api/v1/admin/bonuses');
    expect(create.request.method).toBe('POST');
    expect(create.request.body).toEqual(payload);
    expect(create.request.headers.get('Idempotency-Key')).toBe('bonus-create-key');
    expect(create.request.body).not.toHaveProperty('tenant_id');
    create.flush({ tenant_id: 'tenant-a', ...payload, revision: 1 });

    api
      .setBonusActive('bonus/../admin', false, 4, 'bonus-active-key')
      .subscribe();
    const toggle = http.expectOne(
      '/api/v1/admin/bonuses/bonus%2F..%2Fadmin/active',
    );
    expect(toggle.request.method).toBe('POST');
    expect(toggle.request.body).toEqual({ active: false, expected_revision: 4 });
    expect(toggle.request.headers.get('Idempotency-Key')).toBe('bonus-active-key');
    toggle.flush({
      tenant_id: 'tenant-a',
      bonus_id: 'bonus/../admin',
      country: 'PL',
      required_roles: [],
      active: false,
      revision: 2,
    });
  });

  it('carries the trusted ingress context in headers, never in the body', () => {
    api
      .sendIngressMessage(
        {
          source_event_id: 'event-1',
          conversation_key: 'chat-1',
          message_text: 'Привет',
          idempotency_key: 'event-1',
        },
        'shared@example.test',
        'ru',
      )
      .subscribe();

    const request = http.expectOne('/api/v1/ingress/messages');
    expect(request.request.method).toBe('POST');
    expect(request.request.headers.get('X-MAS-Trusted-Email')).toBe('shared@example.test');
    expect(request.request.headers.get('X-MAS-Source-Language')).toBe('ru');
    // Identity is trusted context, so it must not be something the body can claim.
    expect(request.request.body).not.toHaveProperty('trusted_email');
    request.flush({
      disposition: 'accepted',
      receipt_id: 'receipt-1',
      message_id: 'message-1',
      conversation_id: 'conversation-1',
    });
  });

  it('escapes the promotion id in the enable path', () => {
    api
      .setPromotionEnabled('promo/../admin', false, 1, 'promotion-toggle-key')
      .subscribe();

    const request = http.expectOne(
      '/api/v1/admin/promotions/promo%2F..%2Fadmin/enabled',
    );
    expect(request.request.method).toBe('POST');
    expect(request.request.body).toEqual({ enabled: false, expected_revision: 1 });
    expect(request.request.headers.get('Idempotency-Key')).toBe(
      'promotion-toggle-key',
    );
    request.flush({
      tenant_id: 'tenant-a',
      promotion_id: 'promo/../admin',
      eligible_countries: ['PL'],
      presentations: [{ language: 'ru', name: 'A', description: 'B' }],
      enabled: false,
      active_from: '2026-08-17T12:00:00Z',
      active_until: null,
      revision: 2,
    });
  });

  it('keeps trusted identity context in simulator headers', () => {
    const payload = {
      simulation_id: 'simulation-1',
      conversation_key: 'conversation-1',
      history: [],
      turn_messages: [{ message_id: 'message-1', text: 'When is my payout?' }],
    };
    api.createSimulatorRun(payload, 'user@example.test', 'en').subscribe();

    const request = http.expectOne('/api/v1/admin/simulator/runs');
    expect(request.request.method).toBe('POST');
    expect(request.request.headers.get('X-MAS-Trusted-Email')).toBe(
      'user@example.test',
    );
    expect(request.request.headers.get('X-MAS-Source-Language')).toBe('en');
    expect(request.request.body).toEqual(payload);
    request.flush({
      tenant_id: 'tenant-a',
      simulation_id: 'simulation-1',
      run_id: 'run-1',
      status: 'completed',
      scenario_ref: {
        kind: 'scenario',
        definition_id: 'support',
        version: '1.0.0',
        fingerprint: 'a'.repeat(64),
      },
      understanding: {
        outcome: 'succeeded',
        language: 'en',
        semantic_status: 'complete',
        intents: [],
        attempt_statuses: ['completed'],
        usage: {
          input_tokens: 10,
          output_tokens: 5,
          cached_input_tokens: 0,
          total_tokens: 15,
          latency_ms: 10,
          cost_microunits: 20,
        },
        failure_reason: null,
      },
      reads: [],
      aggregate_decision: 'approved',
      response_text: 'Pending.',
      partial: false,
      clarification_required: false,
      handoff_required: false,
      intent_results: [],
    });
  });

  it('loads the tenant-filtered scenario editor catalog', () => {
    api.getScenarioEditorCatalog().subscribe();

    const request = http.expectOne('/api/v1/admin/scenario-editor/catalog');
    expect(request.request.method).toBe('GET');
    request.flush({
      tenant_id: 'tenant-a',
      compiler_ref: {
        kind: 'scenario-compiler',
        definition_id: 'bounded',
        version: '1.0.0',
        fingerprint: 'a'.repeat(64),
      },
      base_profiles: [],
      tools: [],
      ceilings: {
        max_intents_per_run: 3,
        max_read_calls_per_run: 4,
        max_parallel_reads_per_run: 4,
      },
    });
  });

  it('posts only the structured scenario draft to the compiler', () => {
    const payload = {
      definition_id: 'customer-support',
      version: '1.0.0',
      base_profile_id: 'read-only',
      supported_intents: ['greeting' as const],
      read_bindings: [],
    };
    api.compileScenarioDraft(payload).subscribe();

    const request = http.expectOne('/api/v1/admin/scenario-editor/compile');
    expect(request.request.method).toBe('POST');
    expect(request.request.body).toEqual(payload);
    expect(request.request.body).not.toHaveProperty('tenant_id');
    expect(request.request.body).not.toHaveProperty('lifecycle_status');
    expect(request.request.body).not.toHaveProperty('publication_status');
    request.flush({
      status: 'rejected',
      audit_trace: {
        compilation_id: 'compile-1',
        tenant_id: 'tenant-a',
        compiler_ref: {
          kind: 'scenario-compiler',
          definition_id: 'bounded',
          version: '1.0.0',
          fingerprint: 'a'.repeat(64),
        },
        base_profile_id: 'read-only',
        draft_fingerprint: 'b'.repeat(64),
        catalog_fingerprint: 'c'.repeat(64),
        created_at: '2026-08-24T12:00:00Z',
      },
      diagnostics: [
        {
          code: 'unsupported_intent',
          path: ['supported_intents', '0'],
          message: 'Intent is outside the profile.',
        },
      ],
      scenario: null,
    });
  });

  it('uses complete scenario cursors and idempotent authority-free lifecycle bodies', () => {
    const scenarioRef = {
      kind: 'scenario',
      definition_id: 'customer-support',
      version: '1.2.0',
      fingerprint: 'a'.repeat(64),
    };
    api.listScenarioVersions(scenarioRef, 25).subscribe();

    const list = http.expectOne(
      `/api/v1/admin/scenario-editor/versions?limit=25&after_definition_id=customer-support&after_version=1.2.0&after_fingerprint=${'a'.repeat(64)}`,
    );
    expect(list.request.method).toBe('GET');
    list.flush({
      tenant_id: 'tenant-a',
      items: [],
      next_after_scenario_ref: null,
    });

    api.getActiveScenarioAssignment().subscribe();
    const active = http.expectOne('/api/v1/admin/scenario-editor/active');
    expect(active.request.method).toBe('GET');
    active.flush({ assignment: null });

    const draft = {
      definition_id: 'customer-support',
      version: '1.2.0',
      base_profile_id: 'read-only',
      supported_intents: ['greeting' as const],
      read_bindings: [],
    };
    api.createScenarioDraft(draft, 'draft-key-1').subscribe();
    const create = http.expectOne('/api/v1/admin/scenario-editor/drafts');
    expect(create.request.method).toBe('POST');
    expect(create.request.headers.get('Idempotency-Key')).toBe('draft-key-1');
    expect(create.request.body).toEqual(draft);
    expect(create.request.body).not.toHaveProperty('tenant_id');
    expect(create.request.body).not.toHaveProperty('role');
    expect(create.request.body).not.toHaveProperty('publication_status');
    create.flush({ receipt: null, version: null });

    api.transitionScenario(
      'publish',
      { scenario_ref: scenarioRef, expected_revision: 3 },
      'publish-key-1',
    ).subscribe();
    const publish = http.expectOne('/api/v1/admin/scenario-editor/publish');
    expect(publish.request.method).toBe('POST');
    expect(publish.request.headers.get('Idempotency-Key')).toBe('publish-key-1');
    expect(publish.request.body).toEqual({
      scenario_ref: scenarioRef,
      expected_revision: 3,
    });
    expect(publish.request.body).not.toHaveProperty('tenant_id');
    expect(publish.request.body).not.toHaveProperty('role');
    publish.flush({ receipt: null, version: null });
  });
});
