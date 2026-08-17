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
});
