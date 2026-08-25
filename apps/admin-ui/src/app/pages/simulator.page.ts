import { Component, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import {
  CreateSimulatorRunRequest,
  SimulatorMessageRole,
  SimulatorRunResponse,
} from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';

interface EditableHistoryMessage {
  role: SimulatorMessageRole;
  text: string;
}

interface EditableTurnMessage {
  messageId: string;
  text: string;
}

@Component({
  selector: 'mas-simulator-page',
  standalone: true,
  imports: [FormsModule],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Read-only pipeline laboratory</p>
        <h1>Message simulator</h1>
        <p class="subtitle">
          Submit an optional conversation history and one bounded turn. Inspect only the safe,
          deterministic trace returned by the backend; this screen performs no business mutation.
        </p>
      </div>
      <div class="run-chips">
        @if (result(); as run) {
          <span class="run-chip mono">run {{ run.run_id }}</span>
        }
        @if (submittedSimulationId(); as sentId) {
          <span class="run-chip mono">sim {{ sentId }}</span>
        }
      </div>
    </header>

    @if (!session.configured()) {
      <p class="notice" role="status">
        Configure a tenant and bearer token on the Environment page before running simulations.
      </p>
    }

    <div class="simulator-layout">
      <section class="card builder" aria-labelledby="simulator-input-heading">
        <div class="card-header">
          <h2 id="simulator-input-heading">Input envelope</h2>
          <span class="pill">max 10 messages</span>
        </div>
        <div class="form-grid">
          <label for="simulation-id">
            Simulation ID
            <input
              id="simulation-id"
              name="simulationId"
              autocomplete="off"
              [(ngModel)]="simulationId"
              required
            />
            <small class="field-hint">
              A simulation id can be claimed once. A fresh one appears here the moment a run is
              sent, so the next run is a new run rather than a refused replay.
            </small>
          </label>
          <label for="conversation-key">
            Conversation key
            <input
              id="conversation-key"
              name="conversationKey"
              autocomplete="off"
              [(ngModel)]="conversationKey"
              required
            />
          </label>
          <label for="simulator-email">
            Trusted user email
            <input
              id="simulator-email"
              name="trustedEmail"
              type="email"
              autocomplete="off"
              [(ngModel)]="trustedEmail"
              required
            />
          </label>
          <label for="simulator-language">
            Source language
            <input
              id="simulator-language"
              name="sourceLanguage"
              [(ngModel)]="sourceLanguage"
              placeholder="pl"
              required
            />
          </label>
        </div>

        <fieldset>
          <div class="fieldset-heading">
            <div>
              <legend>Prior history</legend>
              <small>Optional context, never authoritative current-state Evidence.</small>
            </div>
            <button class="btn" type="button" (click)="addHistory()" [disabled]="history.length >= 10">
              Add history row
            </button>
          </div>
          @for (message of history; track $index; let index = $index) {
            <div class="message-editor history-row">
              <label>
                Role
                <select [name]="'historyRole' + index" [(ngModel)]="message.role">
                  <option value="user">user</option>
                  <option value="assistant">assistant</option>
                </select>
              </label>
              <label class="message-text">
                Text
                <textarea [name]="'historyText' + index" [(ngModel)]="message.text"></textarea>
              </label>
              <button
                class="btn ghost remove"
                type="button"
                (click)="removeHistory(index)"
                [attr.aria-label]="'Remove history row ' + (index + 1)"
              >
                Remove
              </button>
            </div>
          } @empty {
            <div class="empty compact">No prior history supplied.</div>
          }
        </fieldset>

        <fieldset>
          <div class="fieldset-heading">
            <div>
              <legend>Current turn</legend>
              <small>1–10 fragments, assembled as one immutable turn.</small>
            </div>
            <button
              class="btn"
              type="button"
              (click)="addTurnMessage()"
              [disabled]="turnMessages.length >= 10"
            >
              Add fragment
            </button>
          </div>
          @for (message of turnMessages; track $index; let index = $index) {
            <div class="turn-row">
              <label>
                Message {{ index + 1 }}
                <textarea
                  [name]="'turnText' + index"
                  [(ngModel)]="message.text"
                  placeholder="Write a user message…"
                  required
                ></textarea>
              </label>
              <button
                class="btn ghost"
                type="button"
                (click)="removeTurnMessage(index)"
                [disabled]="turnMessages.length === 1"
                [attr.aria-label]="'Remove turn message ' + (index + 1)"
              >
                Remove
              </button>
            </div>
          }
          <div class="turn-meter mono">
            {{ turnMessages.length }}/10 messages · {{ turnCharacterCount() }}/12000 characters
          </div>
        </fieldset>

        <div class="actions">
          <button
            class="btn accent"
            type="button"
            (click)="run()"
            [disabled]="running() || !session.configured()"
          >
            {{ running() ? 'Running pipeline…' : 'Run read-only simulation' }}
          </button>
          <button class="btn ghost" type="button" (click)="reset()">Reset input</button>
        </div>
        @if (error()) {
          <p class="error" role="alert">{{ error() }}</p>
        }
      </section>

      <aside class="trace" aria-live="polite">
        @if (result(); as run) {
          <section class="card response-card" aria-labelledby="response-heading">
            <div class="card-header">
              <h2 id="response-heading">Combined response</h2>
            <span [class]="decisionClass(run.aggregate_decision)">
                {{ run.aggregate_decision ?? run.status }}
              </span>
            </div>
            <p class="response-text">{{ run.response_text ?? 'No response was produced.' }}</p>
            <div class="flags" aria-label="Response flags">
              <span class="pill" [class.warn]="run.partial">partial {{ yesNo(run.partial) }}</span>
              <span class="pill" [class.warn]="run.clarification_required">
                clarify {{ yesNo(run.clarification_required) }}
              </span>
              <span class="pill" [class.bad]="run.handoff_required">
                handoff {{ yesNo(run.handoff_required) }}
              </span>
            </div>
          </section>

          @if (run.action_preview; as preview) {
            <section class="card action-preview" aria-labelledby="action-preview-heading">
              <div class="card-header">
                <h2 id="action-preview-heading">Business action preview</h2>
                <span [class]="actionPreviewClass(preview.disposition)">
                  {{ preview.disposition }}
                </span>
              </div>
              <p class="preview-summary">
                Dry-run proposal and policy decision for the pinned ACTION lane.
              </p>
              <dl class="preview-grid">
                <dt>Action</dt>
                <dd>{{ preview.action ?? 'none' }}</dd>
                <dt>Authorization</dt>
                <dd>{{ preview.authorization_decision ?? 'not requested' }}</dd>
                <dt>Reason</dt>
                <dd class="mono">{{ preview.reason_code }}</dd>
                <dt>Proposal preview</dt>
                <dd class="mono">{{ preview.proposal_id ?? 'none' }}</dd>
                <dt>Authorization preview</dt>
                <dd class="mono">{{ preview.authorization_id ?? 'none' }}</dd>
              </dl>
              <p class="dry-run-fence">
                No commit, command, receipt, or business mutation occurred. This preview does not
                indicate whether the Live Chat contextual-action rollout gate is enabled.
              </p>
            </section>
          }

          <section class="card">
            <div class="card-header">
              <h2>Safe decision trace</h2>
              <span class="pill">{{ run.understanding.language ?? 'unknown language' }}</span>
            </div>
            <div class="scenario-ref" aria-label="Pinned action scenario">
              <strong>ACTION scenario</strong>
              <span class="mono">
                {{ run.scenario_ref.definition_id }}&#64;{{ run.scenario_ref.version }}
              </span>
              <small class="mono">{{ run.scenario_ref.fingerprint }}</small>
            </div>
            <div class="usage" aria-label="Run usage">
              <div><strong>{{ run.understanding.usage.total_tokens }}</strong><small>tokens</small></div>
              <div><strong>{{ run.reads.length }}</strong><small>read calls</small></div>
              <div><strong>{{ run.understanding.usage.latency_ms }}</strong><small>model ms</small></div>
            </div>
            <div class="understanding-summary">
              <span class="pill" [class.bad]="run.understanding.outcome === 'failed_closed'">
                understanding {{ run.understanding.outcome }}
              </span>
              <span class="mono">
                {{ run.understanding.semantic_status ?? run.understanding.failure_reason ?? 'no semantic result' }}
              </span>
              <small>
                attempts: {{ run.understanding.attempt_statuses.join(', ') || 'none' }}
              </small>
            </div>
            <ol class="intent-list">
              @for (intent of run.intent_results; track intent.intent_id) {
                <li>
                  <div class="intent-heading">
                    <strong>{{ intent.intent_id }}</strong>
                    <span [class]="decisionClass(intent.decision)">{{ intent.decision }}</span>
                  </div>
                  <dl>
                    <dt>Reasons</dt>
                    <dd>{{ intent.reason_codes.join(', ') || 'none' }}</dd>
                    <dt>Evidence refs</dt>
                    <dd class="mono">{{ intent.evidence_ids.join(', ') || 'none' }}</dd>
                    <dt>Execution</dt>
                    <dd>{{ intent.action_executed ? 'executed' : 'not executed' }}</dd>
                  </dl>
                </li>
              }
            </ol>
            @if (run.reads.length) {
              <h3 class="reads-heading">Read calls</h3>
              <ul class="read-list">
                @for (read of run.reads; track read.call_id) {
                  <li>
                    <strong>{{ read.intent_id }}</strong>
                    <span class="pill">{{ read.status }}</span>
                    <small class="mono">{{ read.tool_ref.definition_id }} · {{ read.call_id }}</small>
                    @if (read.error_code) { <small>{{ read.error_code }}</small> }
                  </li>
                }
              </ul>
            }
          </section>
        } @else {
          <section class="card empty-trace">
            <span aria-hidden="true">→</span>
            <h2>Trace appears here</h2>
            <p>Only allowlisted intent, decision, reason, Evidence reference, and usage fields are rendered.</p>
          </section>
        }
      </aside>
    </div>
  `,
  styles: `
    .simulator-layout { display: grid; grid-template-columns: minmax(500px, 1.12fr) minmax(390px, .88fr); gap: 18px; align-items: start; }
    .builder { display: grid; gap: 20px; }
    fieldset { min-width: 0; margin: 0; padding: 18px; border: 1px solid var(--line); border-radius: 11px; }
    legend { padding: 0; font-size: 14px; font-weight: 800; }
    .fieldset-heading { display: flex; align-items: center; justify-content: space-between; gap: 14px; margin-bottom: 14px; }
    .fieldset-heading small { display: block; margin-top: 5px; color: var(--muted); font-size: 10px; }
    .message-editor { display: grid; grid-template-columns: 150px minmax(180px, 1fr) auto; gap: 9px; align-items: end; margin-top: 10px; }
    .message-text textarea, .turn-row textarea { min-height: 72px; }
    .remove { margin-bottom: 2px; }
    .turn-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: end; gap: 9px; margin-top: 10px; }
    .turn-meter { margin-top: 12px; color: var(--muted); font-size: 10px; text-align: right; }
    .compact { padding: 18px; }
    .trace { display: grid; gap: 18px; position: sticky; top: 24px; }
    .run-chips { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 7px; }
    .field-hint { display: block; margin-top: 6px; color: var(--muted); font-size: 10px; line-height: 1.55; }
    .run-chip { max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; border: 1px solid var(--line); border-radius: 999px; padding: 8px 11px; background: white; color: var(--muted); font-size: 10px; }
    .response-text { margin: 0; padding: 17px; border-radius: 10px; background: #f5f8f5; white-space: pre-wrap; line-height: 1.65; font-size: 14px; }
    .flags { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 13px; }
    .preview-summary { margin: 0 0 13px; color: var(--muted); font-size: 11px; line-height: 1.55; }
    .preview-grid { display: grid; grid-template-columns: 130px minmax(0, 1fr); gap: 8px 12px; margin: 0; font-size: 10px; }
    .preview-grid dt { color: var(--muted); }
    .preview-grid dd { margin: 0; overflow-wrap: anywhere; }
    .dry-run-fence { margin: 15px 0 0; padding: 12px; border: 1px solid #c9ded2; border-radius: 9px; background: #eff8f2; color: #24573b; font-size: 10px; line-height: 1.6; }
    .scenario-ref { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 5px 10px; margin-bottom: 14px; padding: 11px; border: 1px solid var(--line); border-radius: 9px; background: #fafbf9; font-size: 10px; }
    .scenario-ref small { grid-column: 1 / -1; color: var(--muted); overflow-wrap: anywhere; }
    .usage { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 16px; }
    .usage div { padding: 12px; border: 1px solid var(--line); border-radius: 9px; background: #fafbf9; text-align: center; }
    .usage strong, .usage small { display: block; }
    .usage strong { font: 700 19px/1 var(--font-mono); }
    .usage small { margin-top: 7px; color: var(--muted); font-size: 9px; }
    .understanding-summary { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 16px; color: var(--muted); font-size: 10px; }
    .intent-list { display: grid; gap: 10px; margin: 0; padding: 0; list-style: none; }
    .intent-list li { padding: 13px; border: 1px solid var(--line); border-radius: 9px; }
    .intent-heading { display: flex; justify-content: space-between; gap: 10px; align-items: center; }
    .intent-list dl { display: grid; grid-template-columns: 90px minmax(0, 1fr); gap: 7px 10px; margin: 13px 0 0; font-size: 10px; }
    .intent-list dt { color: var(--muted); }
    .intent-list dd { margin: 0; overflow-wrap: anywhere; }
    .reads-heading { margin-top: 18px; }
    .read-list { display: grid; gap: 7px; padding: 0; list-style: none; }
    .read-list li { display: grid; grid-template-columns: 1fr auto; gap: 5px 10px; padding: 10px; border-radius: 8px; background: #f6f8f6; font-size: 10px; }
    .read-list small { grid-column: 1 / -1; color: var(--muted); overflow-wrap: anywhere; }
    .empty-trace { min-height: 280px; display: grid; place-content: center; justify-items: center; text-align: center; color: var(--muted); }
    .empty-trace > span { font: 500 38px/1 var(--font-mono); color: #a9b8b0; }
    .empty-trace p { max-width: 300px; line-height: 1.6; font-size: 12px; }
    @media (max-width: 1180px) { .simulator-layout { grid-template-columns: 1fr; } .trace { position: static; } }
    @media (max-width: 720px) { .message-editor { grid-template-columns: 1fr 1fr; } .message-text { grid-column: 1 / -1; } }
    @media (max-width: 520px) { .message-editor, .turn-row { grid-template-columns: 1fr; } .message-text { grid-column: auto; } .usage { grid-template-columns: 1fr; } }
  `,
})
export class SimulatorPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly running = signal(false);
  readonly error = signal('');
  readonly result = signal<SimulatorRunResponse | null>(null);
  readonly submittedSimulationId = signal('');
  simulationId = newOpaqueId('simulation');
  conversationKey = newOpaqueId('conversation');
  trustedEmail = '';
  sourceLanguage = 'en';
  history: EditableHistoryMessage[] = [];
  turnMessages: EditableTurnMessage[] = [{ messageId: newOpaqueId('message'), text: '' }];
  private runGeneration = 0;

  addHistory(): void {
    if (this.history.length < 10) {
      this.history.push({
        role: 'user',
        text: '',
      });
    }
  }

  removeHistory(index: number): void {
    this.history.splice(index, 1);
  }

  addTurnMessage(): void {
    if (this.turnMessages.length < 10) {
      this.turnMessages.push({ messageId: newOpaqueId('message'), text: '' });
    }
  }

  removeTurnMessage(index: number): void {
    if (this.turnMessages.length > 1) {
      this.turnMessages.splice(index, 1);
    }
  }

  turnCharacterCount(): number {
    return this.turnMessages.reduce(
      (total, message) => total + codePointLength(message.text),
      0,
    );
  }

  run(): void {
    this.error.set('');
    this.result.set(null);
    const payload = this.validatedPayload();
    if (!payload) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    const generation = ++this.runGeneration;
    this.running.set(true);
    // The backend claims a simulation id exactly once, so the id is spent the moment the
    // request leaves the browser - whether the run then completes, fails, or is superseded.
    // Rotating here rather than on success keeps this field holding an id that can still be
    // claimed, so the next run is a new run instead of a refused replay.
    this.submittedSimulationId.set(payload.simulation_id);
    this.simulationId = newOpaqueId('simulation');
    this.api
      .createSimulatorRun(payload, this.trustedEmail.trim(), this.sourceLanguage.trim())
      .subscribe({
        next: (result) => {
          if (generation !== this.runGeneration) {
            return;
          }
          this.running.set(false);
          if (
            this.session.tenantId() !== expectedTenant ||
            result.tenant_id !== expectedTenant
          ) {
            this.error.set('The tenant changed while the simulation was running.');
            return;
          }
          this.result.set(result);
        },
        error: (error: unknown) => {
          if (generation !== this.runGeneration) {
            return;
          }
          this.running.set(false);
          if (this.session.tenantId() !== expectedTenant) {
            this.error.set('The tenant changed while the simulation was running.');
            return;
          }
          this.error.set(apiErrorMessage(error, 'Simulation failed safely'));
        },
      });
  }

  reset(): void {
    this.runGeneration += 1;
    this.running.set(false);
    this.history = [];
    this.simulationId = newOpaqueId('simulation');
    this.conversationKey = newOpaqueId('conversation');
    this.turnMessages = [{ messageId: newOpaqueId('message'), text: '' }];
    this.result.set(null);
    this.submittedSimulationId.set('');
    this.error.set('');
  }

  yesNo(value: boolean): string {
    return value ? 'yes' : 'no';
  }

  decisionClass(decision: string | null): string {
    const positive = decision === 'approved';
    const warning = decision === 'needs_context' || decision === 'needs_clarification';
    return `pill ${positive ? 'good' : warning ? 'warn' : 'bad'}`;
  }

  actionPreviewClass(disposition: string): string {
    const positive = disposition === 'authorized';
    const warning = disposition === 'approval_required' || disposition === 'no_action';
    return `pill ${positive ? 'good' : warning ? 'warn' : 'bad'}`;
  }

  private validatedPayload(): CreateSimulatorRunRequest | null {
    const email = this.trustedEmail.trim();
    const language = this.sourceLanguage.trim();
    const simulationId = this.simulationId.trim();
    const conversationKey = this.conversationKey.trim();
    if (!this.session.configured()) {
      this.error.set('Configure the tenant and bearer token first.');
      return null;
    }
    if (!email.includes('@') || email.startsWith('@') || email.endsWith('@')) {
      this.error.set('Enter the trusted user email used by identity lookup.');
      return null;
    }
    if (!/^[a-z]{2}(?:-[A-Z]{2})?$/.test(language)) {
      this.error.set('Source language must use a code such as en, pl, de-DE, or ru.');
      return null;
    }
    if (!isIngressKey(simulationId) || !isIngressKey(conversationKey)) {
      this.error.set('Simulation ID and conversation key contain unsupported characters.');
      return null;
    }
    if (this.turnMessages.length < 1 || this.turnMessages.length > 10) {
      this.error.set('The current turn must contain between 1 and 10 messages.');
      return null;
    }
    if (this.history.length > 10) {
      this.error.set('The supplied history exceeds the ten-message ceiling.');
      return null;
    }
    const turnMessages = this.turnMessages.map((message) => ({
      message_id: message.messageId,
      text: message.text.trim(),
    }));
    if (turnMessages.some((message) => !message.text)) {
      this.error.set('Every current-turn message must contain text.');
      return null;
    }
    if (this.turnCharacterCount() > 12_000) {
      this.error.set('The current turn exceeds the 12,000-character ceiling.');
      return null;
    }
    const history = this.history.map((message) => ({
      role: message.role,
      text: message.text.trim(),
    }));
    if (history.some((message) => !message.text)) {
      this.error.set('Every history row needs text.');
      return null;
    }
    if (
      history.reduce(
        (total, message) => total + codePointLength(message.text),
        0,
      ) > 12_000
    ) {
      this.error.set('The supplied history exceeds the 12,000-character ceiling.');
      return null;
    }
    if (new Set(turnMessages.map((message) => message.message_id)).size !== turnMessages.length) {
      this.error.set('Current-turn message IDs must be unique.');
      return null;
    }
    return {
      simulation_id: simulationId,
      conversation_key: conversationKey,
      history,
      turn_messages: turnMessages,
    };
  }
}

function newOpaqueId(prefix: string): string {
  const value = globalThis.crypto.randomUUID();
  return `${prefix}-${value}`;
}

function isIngressKey(value: string): boolean {
  return /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$/.test(value);
}

function codePointLength(value: string): number {
  return Array.from(value).length;
}
