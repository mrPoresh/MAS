import { provideRouter } from '@angular/router';
import { TestBed } from '@angular/core/testing';
import { of, Subject, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import { AdminRunInspection } from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { RunInspectorPage } from './run-inspector.page';

const TOOL = {
  kind: 'tool',
  definition_id: 'account-profile',
  version: '1.0.0',
  fingerprint: 'a'.repeat(64),
};

const INSPECTION: AdminRunInspection = {
  tenant_id: 'tenant-a',
  run_id: 'run-1',
  conversation_id: 'conversation-1',
  turn_id: 'turn-1',
  status: 'command_ready',
  reason_code: 'commit_fence_intact',
  created_at: '2026-08-17T12:01:00Z',
  audit: {
    disposition: 'enqueued',
    reason_code: 'commit_fence_intact',
    raw_input: 'хочу бонус',
    understanding: {
      outcome: 'succeeded',
      language: 'ru',
      semantic_status: 'complete',
      intents: [
        {
          intent_id: 'bonus_request',
          confidence: 0.94,
          explicit_action_requested: true,
          missing_fields: [],
        },
      ],
      model_calls_used: 1,
      usage: {
        input_tokens: 20,
        output_tokens: 8,
        total_tokens: 28,
        latency_ms: 120,
        cost_microunits: 40,
      },
      failure_reason: null,
    },
    reads: [
      {
        call_id: 'call-1',
        intent_id: 'bonus_request',
        tool_ref: TOOL,
        status: 'completed',
        error_code: null,
        evidence_ids: ['evidence-1'],
        duration_ms: 12,
      },
    ],
    evidence: [
      {
        evidence_id: 'evidence-1',
        intent_id: 'bonus_request',
        source_ref: TOOL,
        classification: 'account.roles',
        resource_id: 'user-1',
        source_revision: 7,
        fact_count: 3,
      },
    ],
    verification: {
      verifier_ref: TOOL,
      aggregate_decision: 'approved',
      intent_results: [
        {
          intent_id: 'bonus_request',
          decision: 'approved',
          reason_codes: ['bonus.eligible_request_not_submitted'],
          evidence_ids: ['evidence-1'],
          action_allowed: true,
        },
      ],
    },
    authorization: {
      proposal_id: 'proposal-1',
      intent_id: 'bonus_request',
      action: 'request_bonus',
      risk_level: 'medium',
      decision: 'allowed',
      reason_codes: ['policy_grant_matched'],
      policy_refs: [TOOL],
      emergency_deny_epoch: 0,
      command_id: 'command-1',
    },
    response_text: 'Заявка подготовлена.',
  },
  commands: [
    {
      command_id: 'command-1',
      action: 'request_bonus',
      status: 'completed',
      attempt_count: 1,
      idempotency_key: 'key-1',
      last_reason_code: 'bonus_request_added',
    },
  ],
  receipts: [
    {
      receipt_id: 'receipt-1',
      command_id: 'command-1',
      status: 'completed',
      result_code: 'bonus_request_added',
      reconciliation_required: false,
      before_subject_revision: 7,
      after_subject_revision: 8,
      before_conversation_revision: 4,
      after_conversation_revision: 4,
    },
  ],
};

describe('RunInspectorPage', () => {
  const getRun = vi.fn((_id: string) => of(INSPECTION));

  function render(runId = 'run-1', configure = true) {
    if (configure) {
      const session = TestBed.inject(AdminSessionService);
      session.setTenant('tenant-a');
      session.setBearerToken('token-value');
    }
    const fixture = TestBed.createComponent(RunInspectorPage);
    fixture.componentRef.setInput('runId', runId);
    fixture.detectChanges();
    return fixture;
  }

  beforeEach(() => {
    getRun.mockClear();
    TestBed.configureTestingModule({
      imports: [RunInspectorPage],
      providers: [
        provideRouter([]),
        { provide: AdminApiService, useValue: { getRun } },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('loads the run named by the route', () => {
    const fixture = render();

    expect(getRun).toHaveBeenCalledWith('run-1');
    expect(fixture.componentInstance.run()?.run_id).toBe('run-1');
  });

  it('renders every stage separately', () => {
    const text = render().nativeElement.textContent as string;

    expect(text).toContain('Raw input');
    expect(text).toContain('Inference');
    expect(text).toContain('Evidence');
    expect(text).toContain('Verification');
    expect(text).toContain('Authorization');
    expect(text).toContain('Commands');
    expect(text).toContain('Receipts');
  });

  it('shows evidence provenance but never a value', () => {
    const text = render().nativeElement.textContent as string;

    expect(text).toContain('evidence-1');
    expect(text).toContain('account.roles');
    expect(text).toContain('3 fact(s)');
    // The projection carries no values, so none can appear on screen.
    expect(text).not.toContain('raw_value');
  });

  it('reloads when the route moves to another run', () => {
    const fixture = render();

    fixture.componentRef.setInput('runId', 'run-2');
    fixture.detectChanges();

    expect(getRun).toHaveBeenCalledTimes(2);
    expect(getRun).toHaveBeenLastCalledWith('run-2');
  });

  it('clears the old trace and reloads when the authenticated tenant changes', () => {
    const fixture = render();
    const tenantB = new Subject<AdminRunInspection>();
    getRun.mockReturnValueOnce(tenantB.asObservable());

    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    TestBed.flushEffects();

    expect(getRun).toHaveBeenCalledTimes(2);
    expect(getRun).toHaveBeenLastCalledWith('run-1');
    expect(fixture.componentInstance.run()).toBeNull();

    tenantB.next({ ...INSPECTION, tenant_id: 'tenant-b' });
    expect(fixture.componentInstance.run()?.tenant_id).toBe('tenant-b');
  });

  it('does not leave the previous trace visible when the next route fails', () => {
    const fixture = render();
    expect(fixture.componentInstance.run()?.run_id).toBe('run-1');
    getRun.mockReturnValueOnce(throwError(() => new Error('missing')));

    fixture.componentRef.setInput('runId', 'run-2');
    fixture.detectChanges();

    expect(fixture.componentInstance.run()).toBeNull();
    expect(fixture.componentInstance.error()).not.toBe('');
  });

  it('refuses a run that belongs to another tenant', () => {
    getRun.mockReturnValueOnce(of({ ...INSPECTION, tenant_id: 'tenant-b' }));
    const fixture = render();

    expect(fixture.componentInstance.run()).toBeNull();
    expect(fixture.componentInstance.error()).toContain('another tenant');
  });

  it('explains a run recorded before the audit existed', () => {
    getRun.mockReturnValueOnce(of({ ...INSPECTION, audit: null }));
    const text = render().nativeElement.textContent as string;

    expect(text).toContain('no trace');
    expect(text).not.toContain('Raw input');
  });

  it('surfaces a failed load', () => {
    getRun.mockReturnValueOnce(throwError(() => new Error('boom')));
    const fixture = render();

    expect(fixture.componentInstance.run()).toBeNull();
    expect(fixture.componentInstance.error()).not.toBe('');
  });

  it('does not call the API without a configured session', () => {
    render('run-1', false);

    expect(getRun).not.toHaveBeenCalled();
  });
});
