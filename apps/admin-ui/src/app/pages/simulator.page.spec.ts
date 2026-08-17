import { TestBed } from '@angular/core/testing';
import { of } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  CreateSimulatorRunRequest,
  SimulatorRunResponse,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { SimulatorPage } from './simulator.page';

const RESULT: SimulatorRunResponse = {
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
  response_text: 'The payout is pending.',
  partial: false,
  clarification_required: false,
  handoff_required: false,
  intent_results: [
    {
      intent_id: 'payout_status',
      decision: 'approved',
      reason_codes: ['payout.pending'],
      evidence_ids: ['evidence-1'],
      text: 'The payout is pending.',
      action_executed: false,
    },
  ],
};

describe('SimulatorPage', () => {
  const createSimulatorRun = vi.fn(
    (
      _payload: CreateSimulatorRunRequest,
      _trustedEmail: string,
      _sourceLanguage: string,
    ) => of(RESULT),
  );

  beforeEach(() => {
    createSimulatorRun.mockClear();
    TestBed.configureTestingModule({
      imports: [SimulatorPage],
      providers: [
        { provide: AdminApiService, useValue: { createSimulatorRun } },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('submits trusted headers separately from the bounded turn body', () => {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(SimulatorPage);
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.trustedEmail = 'user@example.test';
    page.sourceLanguage = 'en';
    page.history = [
      { role: 'assistant', text: 'How can I help?' },
    ];
    page.turnMessages = [
      { messageId: 'message-1', text: 'When is my payout' },
      { messageId: 'message-2', text: 'and can I get a bonus?' },
    ];

    page.run();

    expect(createSimulatorRun).toHaveBeenCalledWith(
      {
        simulation_id: page.simulationId,
        conversation_key: page.conversationKey,
        history: [
          { role: 'assistant', text: 'How can I help?' },
        ],
        turn_messages: [
          { message_id: 'message-1', text: 'When is my payout' },
          { message_id: 'message-2', text: 'and can I get a bonus?' },
        ],
      },
      'user@example.test',
      'en',
    );
    expect(page.result()).toEqual(RESULT);
  });

  it('rejects turns above the ten-message ceiling before the API call', () => {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const page = TestBed.createComponent(SimulatorPage).componentInstance;
    page.trustedEmail = 'user@example.test';
    page.turnMessages = Array.from({ length: 11 }, (_, index) => ({
      messageId: `message-${index}`,
      text: 'fragment',
    }));

    page.run();

    expect(createSimulatorRun).not.toHaveBeenCalled();
    expect(page.error()).toContain('between 1 and 10 messages');
  });
});
