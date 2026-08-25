import { provideRouter } from '@angular/router';
import { TestBed } from '@angular/core/testing';
import { Subject, of, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import { AdminWorkerOperationsSnapshot } from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { WorkerOperationsPage } from './worker-operations.page';

const LANE = { authority: 'durable' as const, ready: 1, scheduled: 2, leased_live: 1,
  expired_leases: 0, retries: 3, dead_letters: 0, oldest_due_at: '2026-08-25T10:00:00Z',
  oldest_due_age_ms: 60_000, truncated: false };

const SNAPSHOT: AdminWorkerOperationsSnapshot = {
  tenant_id: 'tenant-a', generated_at: '2026-08-25T10:10:00Z', window: '15m',
  coverage: { scan_cap: 5000, scanned_runs: 4, complete: true },
  runtime: { authority: 'diagnostic', state: 'online', worker_id: 'worker-a',
    instance_id: 'instance-a', started_at: '2026-08-25T10:00:00Z',
    last_tick_started_at: '2026-08-25T10:09:59Z', last_tick_finished_at: '2026-08-25T10:10:00Z',
    current_stage: 'launch', last_status: 'idle', poll_seconds: 0.5, lease_seconds: 30,
    action_path_enabled: true, active_instances: 1 },
  queues: { assembly_events: LANE, turn_candidates: { ...LANE, ready: 0 },
    run_launch: { ...LANE, ready: 2 }, action_outbox: { ...LANE, ready: 3 } },
  activity: { authority: 'durable', ingress_accepted: 8, turns_sealed: 6,
    runs_recorded: 4, commands_completed: 2, replies_delivered: 2, complete: true },
  usage: { authority: 'durable', runs_with_usage: 4, model_calls: 4, input_tokens: 100,
    model_call_ceiling: 2, max_model_calls_observed: 3, model_call_ceiling_violations: 1,
    output_tokens: 20, total_tokens: 120, cached_input_tokens: null, cost_microunits: 12,
    model_latency_ms: 240, read_calls: 5, max_parallel_reads: 2, complete: true },
  failures: { authority: 'durable', retries: 3, dead_letters: 0,
    reconciliation_required: 0, recent: [], complete: true },
  telemetry: { authority: 'diagnostic', available: false, grafana_url: null,
    logs_url: null, traces_url: null },
};

describe('WorkerOperationsPage', () => {
  const getWorkerOperations = vi.fn(() => of(SNAPSHOT));

  function configured(): WorkerOperationsPage {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(WorkerOperationsPage);
    fixture.detectChanges();
    return fixture.componentInstance;
  }

  beforeEach(() => {
    getWorkerOperations.mockReset();
    getWorkerOperations.mockImplementation(() => of(SNAPSHOT));
    TestBed.configureTestingModule({
      imports: [WorkerOperationsPage],
      providers: [provideRouter([]), { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
        { provide: AdminApiService, useValue: { getWorkerOperations } }],
    });
  });

  it('loads the bounded tenant snapshot and derives queue pressure', () => {
    const page = configured();
    expect(getWorkerOperations).toHaveBeenCalledWith('15m');
    expect(page.snapshot()?.runtime.state).toBe('online');
    expect(page.queuePressure()).toBe(6);
    expect(page.snapshot()?.usage.model_latency_ms).toBe(240);
  });

  it('renders an explicit model-call ceiling violation warning', () => {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(WorkerOperationsPage);
    fixture.detectChanges();

    expect(fixture.nativeElement.textContent).toContain('Model-call ceiling violation detected');
    expect(fixture.nativeElement.textContent).toContain('accepted ceiling 2');
  });

  it('reloads another allowlisted time window', () => {
    const page = configured();
    page.window = '1h';
    getWorkerOperations.mockReturnValueOnce(of({ ...SNAPSHOT, window: '1h' }));
    page.reload();
    expect(getWorkerOperations).toHaveBeenLastCalledWith('1h');
    expect(page.snapshot()?.window).toBe('1h');
  });

  it('rejects cross-tenant snapshots and surfaces API failures', () => {
    getWorkerOperations.mockReturnValueOnce(of({ ...SNAPSHOT, tenant_id: 'tenant-b' }));
    const page = configured();
    expect(page.snapshot()).toBeNull();
    expect(page.error()).toContain('outside this tenant');

    getWorkerOperations.mockReturnValueOnce(throwError(() => new Error('boom')));
    page.reload();
    expect(page.error()).not.toBe('');
    expect(page.snapshot()).toBeNull();
  });

  it('coalesces overlapping refreshes into one queued request', async () => {
    const page = configured();
    const slow = new Subject<AdminWorkerOperationsSnapshot>();
    getWorkerOperations.mockClear();
    getWorkerOperations.mockReturnValueOnce(slow).mockReturnValueOnce(of(SNAPSHOT));

    page.reload();
    page.reload();
    expect(getWorkerOperations).toHaveBeenCalledTimes(1);

    slow.next(SNAPSHOT);
    slow.complete();
    await Promise.resolve();

    expect(getWorkerOperations).toHaveBeenCalledTimes(2);
  });

  it('formats bounded due ages without inventing data', () => {
    const page = configured();
    expect(page.age(null)).toBe('—');
    expect(page.age(60_000)).toBe('1 min');
    expect(page.age(3_600_000)).toBe('1 h');
  });
});
