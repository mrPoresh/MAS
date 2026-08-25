import { DatePipe, DecimalPipe } from '@angular/common';
import { Component, computed, effect, inject, signal } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { finalize, interval } from 'rxjs';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import {
  AdminWorkerOperationsSnapshot,
  AdminWorkerQueueLane,
  AdminWorkerWindow,
} from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';

const REFRESH_MS = 5_000;

interface QueueRow {
  readonly label: string;
  readonly lane: AdminWorkerQueueLane;
}

@Component({
  selector: 'mas-worker-operations-page',
  standalone: true,
  imports: [DatePipe, DecimalPipe, FormsModule, RouterLink],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Operations</p>
        <h1>Worker operations</h1>
        <p class="subtitle">
          Live process diagnostics beside durable queue, run, receipt and model-usage facts.
          Diagnostic heartbeat never replaces authoritative stored outcomes.
        </p>
      </div>
      <div class="toolbar">
        <label for="worker-window">Window
          <select id="worker-window" [(ngModel)]="window" (ngModelChange)="reload()">
            <option value="15m">15 minutes</option>
            <option value="1h">1 hour</option>
            <option value="24h">24 hours</option>
          </select>
        </label>
        <button class="btn" type="button" (click)="reload()" [disabled]="loading()">
          {{ loading() ? 'Refreshing…' : 'Refresh' }}
        </button>
        <button class="btn ghost" type="button" (click)="live.update(toggle)">
          {{ live() ? 'Pause live' : 'Resume live' }}
        </button>
      </div>
    </header>

    @if (!session.configured()) {
      <p class="notice" role="status">Configure an Admin session before reading worker operations.</p>
    }
    @if (error()) { <p class="error" role="alert">{{ error() }}</p> }

    @if (snapshot(); as data) {
      <section class="runtime-band" aria-live="polite">
        <div [class]="'runtime-state ' + data.runtime.state">
          <span class="status-dot" [class.ready]="data.runtime.state === 'online' || data.runtime.state === 'busy'"></span>
          <div>
            <small>Diagnostic runtime</small>
            <strong>{{ data.runtime.state }}</strong>
          </div>
        </div>
        <dl>
          <div><dt>Worker</dt><dd class="mono">{{ data.runtime.worker_id || 'unknown' }}</dd></div>
          <div><dt>Stage</dt><dd>{{ data.runtime.current_stage || 'idle / unknown' }}</dd></div>
          <div><dt>Last tick</dt><dd>{{ data.runtime.last_tick_finished_at ? (data.runtime.last_tick_finished_at | date: 'medium') : 'not observed' }}</dd></div>
          <div><dt>Action path</dt><dd>{{ data.runtime.action_path_enabled === null ? 'unknown' : (data.runtime.action_path_enabled ? 'enabled' : 'disabled') }}</dd></div>
          <div><dt>Instances</dt><dd>{{ data.runtime.active_instances }}</dd></div>
          <div><dt>Generated</dt><dd>{{ data.generated_at | date: 'mediumTime' }}</dd></div>
        </dl>
      </section>

      @if (!data.coverage.complete) {
        <p class="notice warn" role="status">
          Results reached the bounded scan cap ({{ data.coverage.scanned_runs | number }} of
          {{ data.coverage.scan_cap | number }}). Counts marked incomplete are lower bounds.
        </p>
      }

      @if (data.usage.model_call_ceiling_violations > 0) {
        <p class="notice warn" role="alert">
          Model-call ceiling violation detected in
          {{ data.usage.model_call_ceiling_violations | number }} scanned run(s): maximum
          {{ data.usage.max_model_calls_observed | number }} calls in one run, accepted ceiling
          {{ data.usage.model_call_ceiling | number }}.
        </p>
      }

      <div class="metric-grid">
        <article class="metric"><span>Runs with usage</span><strong>{{ data.usage.runs_with_usage | number }}</strong><small>durable · {{ data.window }}</small></article>
        <article class="metric"><span>Model calls</span><strong>{{ data.usage.model_calls | number }}</strong><small>max {{ data.usage.max_model_calls_observed | number }}/run · ceiling {{ data.usage.model_call_ceiling | number }}</small></article>
        <article class="metric"><span>Total tokens</span><strong>{{ data.usage.total_tokens | number }}</strong><small>{{ data.usage.input_tokens | number }} in · {{ data.usage.output_tokens | number }} out</small></article>
        <article class="metric"><span>Cost microunits</span><strong>{{ data.usage.cost_microunits | number }}</strong><small>persisted run audit</small></article>
        <article class="metric"><span>Retries</span><strong>{{ data.failures.retries | number }}</strong><small>{{ data.failures.dead_letters | number }} dead letters</small></article>
        <article class="metric"><span>Reply receipts</span><strong>{{ data.activity.replies_delivered | number }}</strong><small>{{ data.activity.commands_completed | number }} completed commands</small></article>
      </div>

      <div class="grid operations-grid">
        <section class="card" aria-labelledby="worker-queues-heading">
          <div class="card-header">
            <div><h2 id="worker-queues-heading">Durable queues</h2><small class="muted">Authoritative storage snapshot</small></div>
            <span class="pill">{{ queuePressure() | number }} ready</span>
          </div>
          <div class="table-wrap"><table>
            <thead><tr><th>Lane</th><th>Ready</th><th>Scheduled</th><th>Leased</th><th>Retries / DLQ</th><th>Oldest</th></tr></thead>
            <tbody>
              @for (row of queueRows(); track row.label) {
                <tr>
                  <td><strong>{{ row.label }}</strong>@if (row.lane.truncated) { <span class="pill bad">capped</span> }</td>
                  <td>{{ row.lane.ready | number }}</td>
                  <td>{{ row.lane.scheduled | number }}</td>
                  <td>{{ row.lane.leased_live | number }}@if (row.lane.expired_leases) { <small class="bad-text"> +{{ row.lane.expired_leases }} expired</small> }</td>
                  <td>{{ row.lane.retries | number }} / {{ row.lane.dead_letters | number }}</td>
                  <td>{{ age(row.lane.oldest_due_age_ms) }}</td>
                </tr>
              }
            </tbody>
          </table></div>
        </section>

        <section class="card" aria-labelledby="worker-activity-heading">
          <div class="card-header"><div><h2 id="worker-activity-heading">Activity</h2><small class="muted">Durable · {{ data.window }}</small></div></div>
          <dl class="activity-list">
            <div><dt>Ingress accepted</dt><dd>{{ data.activity.ingress_accepted | number }}</dd></div>
            <div><dt>Turns sealed</dt><dd>{{ data.activity.turns_sealed | number }}</dd></div>
            <div><dt>Runs recorded</dt><dd>{{ data.activity.runs_recorded | number }}</dd></div>
            <div><dt>Commands completed</dt><dd>{{ data.activity.commands_completed | number }}</dd></div>
            <div><dt>Replies delivered</dt><dd>{{ data.activity.replies_delivered | number }}</dd></div>
          </dl>
        </section>
      </div>

      <div class="grid operations-grid lower">
        <section class="card" aria-labelledby="worker-failures-heading">
          <div class="card-header">
            <div><h2 id="worker-failures-heading">Recent failures</h2><small class="muted">Reason codes only; no payloads or secrets</small></div>
            <span class="pill" [class.bad]="data.failures.reconciliation_required > 0">{{ data.failures.reconciliation_required }} reconcile</span>
          </div>
          @if (!data.failures.recent.length) {
            <div class="empty compact">No bounded failure records in this window.</div>
          } @else {
            <ul class="failure-list">
              @for (failure of data.failures.recent; track failure.observed_at + failure.reason_code) {
                <li>
                  <div><strong>{{ failure.stage }}</strong><span class="mono">{{ failure.reason_code }}</span></div>
                  <small>{{ failure.observed_at | date: 'medium' }}</small>
                  @if (failure.run_id) { <a [routerLink]="['/runs', failure.run_id]">Inspect run</a> }
                </li>
              }
            </ul>
          }
        </section>

        <section class="card" aria-labelledby="worker-telemetry-heading">
          <div class="card-header"><div><h2 id="worker-telemetry-heading">Observability</h2><small class="muted">Diagnostic, never delivery proof</small></div></div>
          @if (!data.telemetry.available) {
            <div class="empty compact">The telemetry stack is not advertised by this runtime.</div>
          } @else {
            <div class="telemetry-links">
              @if (data.telemetry.grafana_url) { <a class="btn ghost" [href]="data.telemetry.grafana_url" target="_blank" rel="noopener">Open Grafana</a> }
              @if (data.telemetry.logs_url) { <a class="btn ghost" [href]="data.telemetry.logs_url" target="_blank" rel="noopener">Explore logs</a> }
              @if (data.telemetry.traces_url) { <a class="btn ghost" [href]="data.telemetry.traces_url" target="_blank" rel="noopener">Explore traces</a> }
            </div>
          }
          <p class="hint">Token and cost totals above come from persisted run audits. Telemetry panels may sample, retry, or aggregate events differently.</p>
        </section>
      </div>
    } @else if (loading()) {
      <div class="card empty">Loading worker operations…</div>
    }
  `,
  styles: `
    .toolbar { display: flex; align-items: end; flex-wrap: wrap; gap: 9px; }
    .toolbar label { min-width: 150px; }
    .runtime-band { display: grid; grid-template-columns: 220px 1fr; gap: 18px; align-items: center; margin-bottom: 18px; padding: 16px 18px; border: 1px solid var(--line); border-radius: 12px; background: white; }
    .runtime-state { display: flex; gap: 11px; align-items: center; }
    .runtime-state small, .runtime-state strong { display: block; }
    .runtime-state strong { margin-top: 4px; text-transform: uppercase; letter-spacing: .08em; }
    .runtime-state.stale strong, .runtime-state.stopped strong,
    .runtime-state.failed strong, .runtime-state.instance_conflict strong { color: #9a4a3d; }
    .runtime-band dl { display: grid; grid-template-columns: repeat(6, minmax(100px, 1fr)); gap: 12px; margin: 0; }
    .runtime-band dl div { min-width: 0; }
    dt { color: var(--muted); font-size: 9px; text-transform: uppercase; letter-spacing: .07em; }
    dd { margin: 5px 0 0; overflow-wrap: anywhere; }
    .metric-grid { display: grid; grid-template-columns: repeat(6, 1fr); gap: 12px; margin-bottom: 18px; }
    .metric { padding: 15px; border: 1px solid var(--line); border-radius: 11px; background: white; }
    .metric span, .metric small, .metric strong { display: block; }
    .metric span, .metric small { color: var(--muted); font-size: 10px; }
    .metric strong { margin: 7px 0; font-size: 24px; }
    .operations-grid { grid-template-columns: minmax(650px, 1.45fr) minmax(280px, .55fr); }
    .operations-grid.lower { margin-top: 18px; grid-template-columns: 1fr 1fr; }
    .activity-list { display: grid; gap: 10px; margin: 0; }
    .activity-list div { display: flex; justify-content: space-between; gap: 15px; padding-bottom: 9px; border-bottom: 1px solid var(--line); }
    .activity-list dd { margin: 0; font-weight: 800; }
    .failure-list { list-style: none; display: grid; gap: 8px; margin: 0; padding: 0; }
    .failure-list li { display: grid; grid-template-columns: 1fr auto auto; align-items: center; gap: 12px; padding: 10px; border: 1px solid var(--line); border-radius: 9px; }
    .failure-list li div { display: grid; gap: 4px; }
    .failure-list small { color: var(--muted); }
    .telemetry-links { display: flex; flex-wrap: wrap; gap: 8px; }
    .hint { margin: 14px 0 0; color: var(--muted); font-size: 10px; line-height: 1.6; }
    .warn { border-color: #d8b467; background: #fff9eb; }
    .bad-text { color: #9a4a3d; display: block; margin-top: 4px; }
    .compact { padding: 18px; }
    @media (max-width: 1300px) { .metric-grid { grid-template-columns: repeat(3, 1fr); } .runtime-band dl { grid-template-columns: repeat(3, 1fr); } }
    @media (max-width: 1050px) { .operations-grid, .operations-grid.lower { grid-template-columns: 1fr; } }
    @media (max-width: 720px) { .runtime-band { grid-template-columns: 1fr; } .runtime-band dl, .metric-grid { grid-template-columns: 1fr 1fr; } }
  `,
})
export class WorkerOperationsPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly snapshot = signal<AdminWorkerOperationsSnapshot | null>(null);
  readonly loading = signal(false);
  readonly error = signal('');
  readonly live = signal(true);
  window: AdminWorkerWindow = '15m';
  private loadedTenant = '';
  private generation = 0;
  private refreshInFlight = false;
  private refreshQueued = false;
  readonly toggle = (value: boolean): boolean => !value;

  readonly queueRows = computed<readonly QueueRow[]>(() => {
    const queues = this.snapshot()?.queues;
    return queues ? [
      { label: 'Assembly events', lane: queues.assembly_events },
      { label: 'Turn candidates', lane: queues.turn_candidates },
      { label: 'Run launch', lane: queues.run_launch },
      { label: 'Action outbox', lane: queues.action_outbox },
    ] : [];
  });
  readonly queuePressure = computed(() => this.queueRows().reduce((total, row) => total + row.lane.ready, 0));

  private readonly tenantReload = effect(() => {
    const tenantId = this.session.tenantId();
    if (!tenantId) {
      this.loadedTenant = '';
      this.generation += 1;
      this.snapshot.set(null);
      this.loading.set(false);
      this.refreshQueued = false;
    } else if (tenantId !== this.loadedTenant) {
      this.loadedTenant = tenantId;
      this.snapshot.set(null);
      this.reload();
    }
  });

  constructor() {
    interval(REFRESH_MS).pipe(takeUntilDestroyed()).subscribe(() => {
      if (this.live()) this.reload();
    });
  }

  reload(): void {
    if (!this.session.configured()) return;
    if (this.snapshot()?.window !== this.window) this.snapshot.set(null);
    if (this.refreshInFlight) {
      this.refreshQueued = true;
      return;
    }
    this.refreshInFlight = true;
    const expectedTenant = this.session.tenantId();
    const expectedWindow = this.window;
    const generation = ++this.generation;
    this.loading.set(true);
    this.api.getWorkerOperations(expectedWindow).pipe(finalize(() => {
      this.refreshInFlight = false;
      if (this.refreshQueued) {
        this.refreshQueued = false;
        queueMicrotask(() => this.reload());
      }
    })).subscribe({
      next: (snapshot) => {
        if (generation !== this.generation) return;
        this.loading.set(false);
        if (this.session.tenantId() !== expectedTenant || this.window !== expectedWindow ||
          snapshot.tenant_id !== expectedTenant || snapshot.window !== expectedWindow) {
          this.snapshot.set(null);
          this.error.set('The API returned a worker snapshot outside this tenant or time window.');
          return;
        }
        this.error.set('');
        this.snapshot.set(snapshot);
      },
      error: (error: unknown) => {
        if (generation !== this.generation) return;
        this.loading.set(false);
        this.snapshot.set(null);
        this.error.set(apiErrorMessage(error, 'Unable to load worker operations'));
      },
    });
  }

  age(milliseconds: number | null): string {
    if (milliseconds === null) return '—';
    if (milliseconds < 1_000) return `${milliseconds} ms`;
    if (milliseconds < 60_000) return `${Math.floor(milliseconds / 1_000)} s`;
    if (milliseconds < 3_600_000) return `${Math.floor(milliseconds / 60_000)} min`;
    return `${Math.floor(milliseconds / 3_600_000)} h`;
  }
}
