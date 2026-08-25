import { Component, OnInit, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { forkJoin } from 'rxjs';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import { PublicConfigResponse } from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';
import { RUNTIME_CONFIG } from '../core/runtime-config';

@Component({
  selector: 'mas-environment-page',
  standalone: true,
  imports: [FormsModule],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Runtime boundary</p>
        <h1>Environment & health</h1>
        <p class="subtitle">
          Configure separate local Admin and ingress credentials, then inspect only the
          backend's public, non-secret runtime state.
        </p>
      </div>
      <button class="btn" type="button" (click)="refresh()" [disabled]="loading()">
        {{ loading() ? 'Checking…' : 'Refresh health' }}
      </button>
    </header>

    <div class="grid two">
      <section class="card" aria-labelledby="session-heading">
        <div class="card-header">
          <h2 id="session-heading">Admin session</h2>
          <span class="pill" [class.good]="session.liveChatConfigured()">
            {{ session.liveChatConfigured() ? 'admin + ingress ready' : (session.configured() ? 'admin only' : 'not configured') }}
          </span>
        </div>
        <form class="form-grid" (ngSubmit)="saveSession()">
          <label class="wide" for="session-tenant">
            Tenant ID
            <input
              id="session-tenant"
              name="tenant"
              autocomplete="off"
              [(ngModel)]="tenantId"
              placeholder="tenant-a"
              required
            />
          </label>
          <label class="wide" for="session-token">
            Admin bearer token
            <input
              id="session-token"
              name="token"
              type="password"
              autocomplete="off"
              [(ngModel)]="bearerToken"
              placeholder="Paste MAS_LOCAL_ADMIN_OWNER_TOKEN or MAS_LOCAL_ADMIN_TESTER_TOKEN"
              required
            />
          </label>
          <label class="wide" for="session-ingress-token">
            Ingress bearer token
            <input
              id="session-ingress-token"
              name="ingressToken"
              type="password"
              autocomplete="off"
              [(ngModel)]="ingressBearerToken"
              placeholder="Paste MAS_LOCAL_INGRESS_TOKEN"
              required
            />
          </label>
          <div class="wide actions">
            <button class="btn primary" type="submit">Save for this browser tab</button>
            <button class="btn ghost" type="button" (click)="clearSession()">
              Clear session
            </button>
          </div>
        </form>
        <p class="notice">
          Both tokens are stored only in <code>sessionStorage</code>; closing the tab removes the
          browser session. The ingress credential is sent only to <code>/v1/ingress/*</code>;
          the Admin credential is used for Admin API requests.
        </p>
        @if (sessionMessage()) {
          <p class="success" role="status">{{ sessionMessage() }}</p>
        }
        @if (sessionError()) {
          <p class="error" role="alert">{{ sessionError() }}</p>
        }
      </section>

      <section class="card" aria-labelledby="health-heading" aria-live="polite">
        <div class="card-header">
          <h2 id="health-heading">Backend signal</h2>
          <span class="pill" [class.good]="live()" [class.bad]="!live()">
            {{ live() ? 'live' : 'unavailable' }}
          </span>
        </div>
        <dl class="facts">
          <div><dt>API base</dt><dd class="mono">{{ runtime.apiBaseUrl }}</dd></div>
          <div><dt>Environment</dt><dd>{{ config()?.environment ?? '—' }}</dd></div>
          <div><dt>Mongo database</dt><dd class="mono">{{ config()?.mongo_database ?? '—' }}</dd></div>
          <div><dt>GPT configured</dt><dd>{{ config()?.openai_configured ? 'yes' : 'no' }}</dd></div>
          <div><dt>GPT model</dt><dd class="mono">{{ config()?.openai_model ?? '—' }}</dd></div>
          <div><dt>Ingress source</dt><dd class="mono">{{ config()?.ingress_source ?? '—' }}</dd></div>
          <div><dt>Ingress ceiling</dt><dd>{{ requestCeiling('ingress') }}</dd></div>
          <div><dt>Simulator ceiling</dt><dd>{{ requestCeiling('simulator') }}</dd></div>
        </dl>
        @if (healthError()) {
          <p class="error" role="alert">{{ healthError() }}</p>
        }
      </section>
    </div>
  `,
  styles: `
    .facts { display: grid; gap: 0; margin: 0; }
    .facts div {
      display: grid;
      grid-template-columns: minmax(120px, .8fr) minmax(0, 1.2fr);
      gap: 16px;
      padding: 12px 0;
      border-bottom: 1px solid #edf1ef;
    }
    .facts div:last-child { border-bottom: 0; }
    dt { color: var(--muted); font-size: 11px; }
    dd { margin: 0; overflow-wrap: anywhere; font-size: 12px; font-weight: 750; }
  `,
})
export class EnvironmentPage implements OnInit {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly runtime = inject(RUNTIME_CONFIG);
  readonly loading = signal(false);
  readonly live = signal(false);
  readonly config = signal<PublicConfigResponse | null>(null);
  readonly healthError = signal('');
  readonly sessionMessage = signal('');
  readonly sessionError = signal('');
  tenantId = this.session.tenantId();
  bearerToken = '';
  ingressBearerToken = '';

  ngOnInit(): void {
    this.refresh();
  }

  requestCeiling(kind: 'ingress' | 'simulator'): string {
    const config = this.config();
    const bytes =
      kind === 'ingress'
        ? config?.ingress_max_request_bytes
        : config?.simulator_max_request_bytes;
    return bytes === undefined ? '—' : `${Math.round(bytes / 1024)} KiB`;
  }

  refresh(): void {
    this.loading.set(true);
    this.healthError.set('');
    forkJoin({ live: this.api.getLiveness(), config: this.api.getPublicConfig() }).subscribe({
      next: ({ live, config }) => {
        this.live.set(live.status === 'ok');
        this.config.set(config);
        this.loading.set(false);
      },
      error: (error: unknown) => {
        this.live.set(false);
        this.loading.set(false);
        this.healthError.set(apiErrorMessage(error, 'Unable to read backend health'));
      },
    });
  }

  saveSession(): void {
    this.sessionError.set('');
    this.sessionMessage.set('');
    try {
      if (!this.bearerToken.trim()) throw new Error('Admin bearer token is required');
      if (!this.ingressBearerToken.trim()) throw new Error('Ingress bearer token is required');
      this.session.setTenant(this.tenantId);
      this.session.setBearerToken(this.bearerToken);
      this.session.setIngressBearerToken(this.ingressBearerToken);
      this.bearerToken = '';
      this.ingressBearerToken = '';
      this.tenantId = this.session.tenantId();
      this.sessionMessage.set('Tenant, Admin token and ingress token saved for this tab.');
    } catch (error: unknown) {
      this.sessionError.set(
        error instanceof Error ? error.message : 'Unable to configure the session',
      );
    }
  }

  clearSession(): void {
    this.session.clear();
    this.tenantId = '';
    this.bearerToken = '';
    this.ingressBearerToken = '';
    this.sessionError.set('');
    this.sessionMessage.set('Browser-tab session cleared.');
  }
}
