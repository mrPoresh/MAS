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

  it('uses the backend keyset names for promotion pages', () => {
    api.listPromotions('promo-a', 25).subscribe();

    const request = http.expectOne(
      '/api/v1/admin/promotions?limit=25&after_promotion_id=promo-a',
    );
    expect(request.request.method).toBe('GET');
    request.flush({ tenant_id: 'tenant-a', items: [], next_after_promotion_id: null });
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
    api.setPromotionEnabled('promo/../admin', false).subscribe();

    const request = http.expectOne(
      '/api/v1/admin/promotions/promo%2F..%2Fadmin/enabled',
    );
    expect(request.request.method).toBe('POST');
    expect(request.request.body).toEqual({ enabled: false });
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
});
