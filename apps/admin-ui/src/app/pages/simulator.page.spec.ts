import { TestBed } from '@angular/core/testing';
import { of, throwError } from 'rxjs';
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
  action_preview: {
    dry_run: true,
    disposition: 'authorized',
    reason_code: 'commit_fence_intact',
    action: 'request_bonus',
    authorization_decision: 'allowed',
    proposal_id: 'proposal-preview-1',
    authorization_id: 'authorization-preview-1',
    commit_attempted: false,
    command_prepared: false,
    receipt_created: false,
  },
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

  function readyPage(): SimulatorPage {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const page = TestBed.createComponent(SimulatorPage).componentInstance;
    page.trustedEmail = 'user@example.test';
    page.sourceLanguage = 'en';
    page.turnMessages = [{ messageId: 'message-1', text: 'When is my payout' }];
    return page;
  }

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

    const sentSimulationId = page.simulationId;
    const conversationKey = page.conversationKey;

    page.run();

    expect(createSimulatorRun).toHaveBeenCalledWith(
      {
        simulation_id: sentSimulationId,
        conversation_key: conversationKey,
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

  it('mints a fresh simulation id once a run has been sent', () => {
    const page = readyPage();
    const sent = page.simulationId;
    const conversationKey = page.conversationKey;

    page.run();

    expect(page.submittedSimulationId()).toBe(sent);
    expect(page.simulationId).not.toBe(sent);
    // The conversation is what carries continuity between turns, so it must survive.
    expect(page.conversationKey).toBe(conversationKey);
  });

  it('mints a fresh simulation id even when the run fails', () => {
    createSimulatorRun.mockReturnValueOnce(throwError(() => new Error('boom')));
    const page = readyPage();
    const sent = page.simulationId;

    page.run();

    // The backend claims the id before it can fail, so a retry needs a new one either way.
    expect(page.simulationId).not.toBe(sent);
    expect(page.error()).not.toBe('');
  });

  it('keeps the simulation id when the turn never leaves the browser', () => {
    const page = readyPage();
    page.turnMessages = [{ messageId: 'message-1', text: '   ' }];
    const untouched = page.simulationId;

    page.run();

    expect(createSimulatorRun).not.toHaveBeenCalled();
    expect(page.simulationId).toBe(untouched);
    expect(page.submittedSimulationId()).toBe('');
  });

  it('renders the pinned action scenario and an explicit mutation-free preview', () => {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(SimulatorPage);
    const page = fixture.componentInstance;
    page.trustedEmail = 'user@example.test';
    page.sourceLanguage = 'en';
    page.turnMessages = [{ messageId: 'message-1', text: 'Request my bonus' }];

    page.run();
    fixture.detectChanges();

    const text = (fixture.nativeElement.textContent as string).replace(/\s+/g, ' ');
    expect(text).toContain('Business action preview');
    expect(text).toContain('request_bonus');
    expect(text).toContain('authorized');
    expect(text).toContain('commit_fence_intact');
    expect(text).toContain('No commit, command, receipt, or business mutation occurred');
    expect(text).toContain('ACTION scenario');
    expect(text).toContain('support@1.0.0');
    expect(page.result()?.action_preview).toMatchObject({
      commit_attempted: false,
      command_prepared: false,
      receipt_created: false,
    });
  });
});
