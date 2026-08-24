import { Component, effect, inject, input, signal } from '@angular/core';
import { RouterLink } from '@angular/router';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import { AdminRunInspection } from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';

@Component({
  selector: 'mas-run-inspector-page',
  standalone: true,
  imports: [RouterLink],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">One run, stage by stage</p>
        <h1>Run inspector</h1>
        <p class="subtitle">
          Each stage is shown separately so an inference can never be mistaken for a
          decision, and a decision can never be mistaken for an effect.
        </p>
      </div>
      <a class="btn" routerLink="/conversations">Back to conversations</a>
    </header>

    @if (!session.configured()) {
      <p class="notice" role="status">
        Configure a tenant and bearer token on the Environment page first.
      </p>
    }
    @if (error()) {
      <p class="error" role="alert">{{ error() }}</p>
    }
    @if (loading()) {
      <div class="empty">Loading run…</div>
    }

    @if (run(); as inspection) {
      <section class="card">
        <div class="card-header">
          <div>
            <h2>{{ inspection.run_id }}</h2>
            <small class="muted mono">
              turn {{ inspection.turn_id }} · conversation {{ inspection.conversation_id }}
            </small>
          </div>
          <span class="pill">{{ inspection.status }}</span>
        </div>
        <p class="muted">{{ inspection.reason_code }}</p>
      </section>

      @if (!inspection.audit) {
        <section class="card">
          <p class="notice">
            This run was recorded before the audit projection existed, so it has no
            trace. Only its status and outcome are known.
          </p>
        </section>
      } @else {
        <section class="card" aria-labelledby="stage-input">
          <div class="card-header"><h2 id="stage-input">1 · Raw input</h2></div>
          <pre class="raw">{{ inspection.audit.raw_input }}</pre>
        </section>

        <section class="card" aria-labelledby="stage-inference">
          <div class="card-header">
            <h2 id="stage-inference">2 · Inference</h2>
            <span class="pill" [class.bad]="inspection.audit.understanding.outcome === 'failed_closed'">
              {{ inspection.audit.understanding.outcome }}
            </span>
          </div>
          <p class="muted">
            The model proposes meaning. It is never authority for a decision or an effect.
          </p>
          @if (inspection.audit.understanding.failure_reason) {
            <p class="error">{{ inspection.audit.understanding.failure_reason }}</p>
          } @else {
            <p>
              language <strong>{{ inspection.audit.understanding.language }}</strong> ·
              status <strong>{{ inspection.audit.understanding.semantic_status }}</strong> ·
              {{ inspection.audit.understanding.model_calls_used }} model call(s)
            </p>
            <div class="roles">
              @for (intent of inspection.audit.understanding.intents; track intent.intent_id) {
                <span class="pill">
                  {{ intent.intent_id }} · {{ intent.confidence }}
                </span>
              } @empty {
                <span class="muted">no intents</span>
              }
            </div>
          }
          <small class="muted">
            {{ inspection.audit.understanding.usage.total_tokens }} tokens ·
            {{ inspection.audit.understanding.usage.latency_ms }} ms
          </small>
        </section>

        <section class="card" aria-labelledby="stage-evidence">
          <div class="card-header">
            <h2 id="stage-evidence">3 · Evidence</h2>
            <span class="pill">{{ inspection.audit.evidence.length }}</span>
          </div>
          <p class="muted">
            Evidence is shown by identifier, source and revision. Values are never
            rendered here.
          </p>
          @if (!inspection.audit.reads.length && !inspection.audit.evidence.length) {
            <div class="empty">No authoritative read was needed.</div>
          } @else {
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Read</th><th>Evidence</th></tr>
                </thead>
                <tbody>
                  @for (read of inspection.audit.reads; track read.call_id) {
                    <tr>
                      <td>
                        <span class="mono">{{ read.tool_ref.definition_id }}</span><br />
                        <small class="muted">
                          {{ read.intent_id }} · {{ read.status }} · {{ read.duration_ms }} ms
                        </small>
                      </td>
                      <td>
                        <div class="roles">
                          @for (id of read.evidence_ids; track id) {
                            <span class="pill mono">{{ id }}</span>
                          } @empty {
                            <span class="muted">none</span>
                          }
                        </div>
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Item</th><th>Provenance</th></tr>
                </thead>
                <tbody>
                  @for (item of inspection.audit.evidence; track item.evidence_id) {
                    <tr>
                      <td>
                        <span class="mono">{{ item.evidence_id }}</span><br />
                        <small class="muted">{{ item.classification }}</small>
                      </td>
                      <td>
                        {{ item.source_ref.definition_id }} ·
                        {{ item.resource_id }} @ rev {{ item.source_revision }} ·
                        {{ item.fact_count }} fact(s)
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          }
        </section>

        <section class="card" aria-labelledby="stage-verification">
          <div class="card-header">
            <h2 id="stage-verification">4 · Verification</h2>
            @if (inspection.audit.verification) {
              <span class="pill">{{ inspection.audit.verification.aggregate_decision }}</span>
            }
          </div>
          @if (!inspection.audit.verification) {
            <div class="empty">The run never reached verification.</div>
          } @else {
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Intent</th><th>Decision</th><th>Action allowed</th></tr>
                </thead>
                <tbody>
                  @for (item of inspection.audit.verification.intent_results; track item.intent_id) {
                    <tr>
                      <td>{{ item.intent_id }}</td>
                      <td>
                        <span class="pill">{{ item.decision }}</span><br />
                        <small class="muted">{{ item.reason_codes.join(', ') }}</small>
                      </td>
                      <td>
                        <span class="pill" [class.good]="item.action_allowed">
                          {{ item.action_allowed ? 'yes' : 'no' }}
                        </span>
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          }
        </section>

        <section class="card" aria-labelledby="stage-authorization">
          <div class="card-header">
            <h2 id="stage-authorization">5 · Authorization</h2>
            @if (inspection.audit.authorization) {
              <span
                class="pill"
                [class.good]="inspection.audit.authorization.decision === 'allowed'"
                [class.bad]="inspection.audit.authorization.decision === 'denied'"
              >
                {{ inspection.audit.authorization.decision }}
              </span>
            }
          </div>
          @if (!inspection.audit.authorization) {
            <div class="empty">
              No action was proposed, so nothing needed authorizing.
              @if (inspection.audit.disposition) {
                <br /><small class="muted">{{ inspection.audit.disposition }}</small>
              }
            </div>
          } @else {
            <p>
              <strong>{{ inspection.audit.authorization.action }}</strong> ·
              risk {{ inspection.audit.authorization.risk_level }} ·
              intent {{ inspection.audit.authorization.intent_id }}
            </p>
            <p class="muted">{{ inspection.audit.authorization.reason_codes.join(', ') }}</p>
            <small class="muted mono">
              deny epoch {{ inspection.audit.authorization.emergency_deny_epoch }} ·
              {{ inspection.audit.authorization.policy_refs.length }} pinned policy ref(s)
            </small>
          }
        </section>

        <section class="card" aria-labelledby="stage-commands">
          <div class="card-header">
            <h2 id="stage-commands">6 · Commands</h2>
            <span class="pill">{{ inspection.commands.length }}</span>
          </div>
          @if (!inspection.commands.length) {
            <div class="empty">No durable command was enqueued.</div>
          } @else {
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Command</th><th>Dispatch</th></tr>
                </thead>
                <tbody>
                  @for (command of inspection.commands; track command.command_id) {
                    <tr>
                      <td>
                        <strong>{{ command.action }}</strong><br />
                        <small class="muted mono">{{ command.command_id }}</small>
                      </td>
                      <td>
                        <span class="pill">{{ command.status }}</span> ·
                        attempt {{ command.attempt_count }}<br />
                        <small class="muted">{{ command.last_reason_code }}</small>
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          }
        </section>

        <section class="card" aria-labelledby="stage-receipts">
          <div class="card-header">
            <h2 id="stage-receipts">7 · Receipts</h2>
            <span class="pill">{{ inspection.receipts.length }}</span>
          </div>
          <p class="muted">
            A receipt is the proof of what actually changed. A completed reply is only
            honest after one of these says the mutation happened.
          </p>
          @if (!inspection.receipts.length) {
            <div class="empty">Nothing was executed, so nothing was attested.</div>
          } @else {
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Receipt</th><th>Result</th><th>Revisions</th></tr>
                </thead>
                <tbody>
                  @for (receipt of inspection.receipts; track receipt.receipt_id) {
                    <tr>
                      <td>
                        <span class="mono">{{ receipt.receipt_id }}</span><br />
                        <small class="muted mono">{{ receipt.command_id }}</small>
                      </td>
                      <td>
                        <span
                          class="pill"
                          [class.good]="receipt.status === 'completed'"
                          [class.bad]="receipt.status === 'failed'"
                        >
                          {{ receipt.status }}
                        </span><br />
                        <small class="muted">{{ receipt.result_code }}</small>
                        @if (receipt.reconciliation_required) {
                          <br /><span class="pill bad">needs reconciliation</span>
                        }
                      </td>
                      <td>
                        subject {{ receipt.before_subject_revision }} →
                        {{ receipt.after_subject_revision }}<br />
                        conversation {{ receipt.before_conversation_revision }} →
                        {{ receipt.after_conversation_revision }}
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          }
        </section>

        @if (inspection.audit.response_text) {
          <section class="card" aria-labelledby="stage-response">
            <div class="card-header"><h2 id="stage-response">Composed reply</h2></div>
            <pre class="raw">{{ inspection.audit.response_text }}</pre>
          </section>
        }
      }
    }
  `,
  styles: `
    .card { margin-bottom: 14px; }
    .raw {
      margin: 0; padding: 12px; border-radius: 10px; background: #f4f6f8;
      border: 1px solid #e3e8eb; white-space: pre-wrap; font-size: 13px;
    }
    .roles { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
    h2 { font-size: 15px; }
    small { display: inline-block; margin-top: 4px; }
  `,
})
export class RunInspectorPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly runId = input.required<string>();
  readonly run = signal<AdminRunInspection | null>(null);
  readonly loading = signal(false);
  readonly error = signal('');
  private generation = 0;

  private loadedScope = '';

  // Both route and authenticated tenant define the inspection scope. Keeping the
  // tenant in this key prevents a trace loaded for one tenant from surviving a
  // tenant switch merely because the opaque run id did not change.
  private readonly scopeReload = effect(() => {
    const runId = this.runId();
    const tenantId = this.session.tenantId();
    const configured = this.session.configured();
    const scope = `${tenantId}\u001f${runId}\u001f${configured}`;
    if (scope === this.loadedScope) {
      return;
    }
    this.loadedScope = scope;
    this.generation += 1;
    this.run.set(null);
    this.loading.set(false);
    this.error.set('');
    if (runId) {
      this.fetch(runId);
    }
  });

  reload(): void {
    this.fetch(this.runId());
  }

  private fetch(runId: string): void {
    // A route/reload failure must never leave the previous trace displayed as
    // though it belonged to the new request.
    this.run.set(null);
    if (!this.session.configured()) {
      this.loading.set(false);
      this.error.set('Configure the tenant and bearer token first.');
      return;
    }
    this.error.set('');
    this.loading.set(true);
    const expectedTenant = this.session.tenantId();
    const generation = ++this.generation;
    this.api.getRun(runId).subscribe({
      next: (inspection) => {
        if (generation !== this.generation) {
          return;
        }
        this.loading.set(false);
        if (
          this.session.tenantId() !== expectedTenant ||
          inspection.tenant_id !== expectedTenant
        ) {
          this.error.set('The API returned a run for another tenant.');
          return;
        }
        this.run.set(inspection);
      },
      error: (error: unknown) => {
        if (generation !== this.generation) {
          return;
        }
        this.loading.set(false);
        this.error.set(apiErrorMessage(error, 'Unable to load the run'));
      },
    });
  }
}
