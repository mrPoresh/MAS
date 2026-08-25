import { DatePipe, DecimalPipe } from '@angular/common';
import {
  Component,
  ElementRef,
  ViewChild,
  computed,
  effect,
  inject,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { Subject, debounceTime, distinctUntilChanged, finalize, interval, map } from 'rxjs';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import {
  AdminConversationDetail,
  AdminReplyDeliverySummary,
  AdminRunInspection,
  AdminRunSummary,
  AdminTurnSummary,
  AdminUser,
  AdminUserMutationResponse,
  ReplaceAdminUserProfileRequest,
} from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';
import { conversationTraceTruncationNotice } from '../core/conversation-truncation';
import { messageIsDisplayable } from '../core/delivery-proof';

const POLL_INTERVAL_MS = 1_500;
const DECIMAL_AMOUNT = /^(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,8})?$/;
const ROLE = /^[a-z][a-z0-9_.-]{1,63}$/;
const EMAIL_PREFIX = /^[a-z0-9!#$%&'*+/=?^_`{|}~.@-]{1,128}$/;

interface CapabilityPrompt {
  readonly label: string;
  readonly text: string;
  readonly kind: 'read' | 'action' | 'handoff';
}

interface ProfileForm {
  country: string;
  roles: string;
  turnover: string;
  totalDeposit: string;
}

interface ExpectedUserMutation {
  readonly tenantId: string;
  readonly userId: string;
  readonly email: string;
  readonly country: string;
  readonly roles: readonly string[];
  readonly turnover: string;
  readonly totalDeposit: string;
  readonly isActive: boolean;
  readonly createdAt: string;
}

interface UserMutationAttempt {
  readonly semantic: string;
  readonly key: string;
  readonly expectedRevision: number;
  readonly expected: ExpectedUserMutation;
}

interface TranscriptRow {
  readonly messageId: string;
  readonly sequence: number;
  readonly direction: 'inbound' | 'outbound' | 'system';
  readonly text: string;
  readonly createdAt: string;
  readonly turnNumber: number | null;
  readonly foldedWith: number;
  readonly delivery: TurnDelivery | null;
}

interface TurnDelivery {
  readonly runId: string;
  readonly outcome: AdminReplyDeliverySummary;
  readonly showStoredText: boolean;
}

interface TurnRow {
  readonly turn: AdminTurnSummary;
  readonly number: number;
  readonly run: AdminRunSummary | null;
}

interface IngressTraceRow {
  readonly sourceEventId: string;
  readonly disposition: 'accepted' | 'deduplicated';
  readonly receiptId: string;
  readonly messageId: string;
  readonly conversationId: string;
}

const CAPABILITIES: readonly CapabilityPrompt[] = [
  { label: 'Greeting', text: 'Cześć', kind: 'read' },
  { label: 'Payout status', text: 'Jaki jest status mojej wypłaty?', kind: 'read' },
  { label: 'Documents', text: 'Jaki jest status moich dokumentów?', kind: 'read' },
  { label: 'Promotions', text: 'Jakie promocje są teraz dostępne?', kind: 'read' },
  { label: 'Bonus eligibility', text: 'Czy kwalifikuję się do bonusu lojalnościowego?', kind: 'read' },
  { label: 'Request bonus', text: 'Chcę otrzymać bonus lojalnościowy.', kind: 'action' },
  { label: 'Operator', text: 'Chcę porozmawiać z operatorem.', kind: 'handoff' },
  { label: 'Technical issue', text: 'Mam problem techniczny i potrzebuję pomocy.', kind: 'handoff' },
];

@Component({
  selector: 'mas-chat-page',
  standalone: true,
  imports: [DatePipe, DecimalPipe, FormsModule, RouterLink],
  template: `
    <header class="page-header chat-header">
      <div>
        <p class="eyebrow">Production-like acceptance path</p>
        <h1>Live chat</h1>
        <p class="subtitle">
          Select a real tenant user, send through ingress, and follow every durable stage
          until a StoreReply receipt proves delivery or the flow reaches an honest terminal state.
        </p>
      </div>
      <div class="run-chips">
        @if (conversationId(); as id) { <span class="run-chip mono">{{ id }}</span> }
        <span class="run-chip mono" [class.warn]="flowPending()">
          {{ flowPending() ? 'awaiting terminal outcome' : terminalLabel() }}
        </span>
        <span class="run-chip mono">{{ live() ? 'polling 1.5s' : 'polling paused' }}</span>
      </div>
    </header>

    @if (!session.liveChatConfigured()) {
      <p class="notice" role="status">
        Configure a tenant plus separate Admin and ingress bearer tokens before using the live path.
      </p>
    }

    <div class="chat-shell">
      <aside class="left-rail">
        <section class="card user-picker" aria-labelledby="chat-user-heading">
          <div class="card-header">
            <div><h2 id="chat-user-heading">User</h2><small class="muted">Trusted tenant identity</small></div>
            <button class="btn ghost compact-btn" type="button" (click)="reloadUsers()" [disabled]="usersLoading()">Reload</button>
          </div>
          <label for="chat-user-search">Search user email prefix
            <input id="chat-user-search" name="userSearch" type="search" autocomplete="off"
              [ngModel]="userSearch()" (ngModelChange)="userSearchChanged($event)"
              placeholder="customer@…" />
          </label>
          <div class="user-list" role="listbox" aria-label="Tenant users">
            @for (user of visibleUsers(); track user.user_id) {
              <button type="button" role="option" class="user-option"
                [attr.aria-selected]="selectedUser()?.user_id === user.user_id"
                [class.active]="selectedUser()?.user_id === user.user_id"
                [disabled]="!!conversationId() && selectedUser()?.user_id !== user.user_id"
                (click)="selectUser(user)">
                <span><strong>{{ user.email }}</strong><small class="mono">{{ user.user_id }}</small></span>
                <span class="pill" [class.bad]="!user.is_active">{{ user.is_active ? user.country : 'inactive' }}</span>
              </button>
            } @empty {
              <div class="empty compact">{{ usersLoading() ? 'Loading users…' : 'No loaded users match.' }}</div>
            }
          </div>
          @if (!searchActive() && nextAfterUserId()) {
            <button class="btn ghost load-users" type="button" (click)="loadUsers(false)" [disabled]="usersLoading()">Load more users</button>
          }
          @if (userError()) { <p class="error" role="alert">{{ userError() }}</p> }
          @if (conversationId()) {
            <p class="hint">Identity is locked for this conversation. Start a new conversation before selecting another user.</p>
          }
        </section>

        @if (selectedUser(); as user) {
          <section class="card profile" aria-labelledby="chat-profile-heading">
            <div class="card-header">
              <div><h2 id="chat-profile-heading">Profile</h2><small class="muted">revision {{ user.revision }}</small></div>
              <span class="pill" [class.good]="canEditProfile()">{{ canEditProfile() ? 'owner edit' : 'read only' }}</span>
            </div>
            <dl class="identity-facts">
              <div><dt>Email</dt><dd>{{ user.email }}</dd></div>
              <div><dt>User ID</dt><dd class="mono">{{ user.user_id }}</dd></div>
            </dl>
            <form class="profile-form" (ngSubmit)="saveProfile()">
              <label for="profile-country">Country
                <input id="profile-country" name="country" maxlength="2" [(ngModel)]="profileForm.country" [disabled]="!canEditProfile()" />
              </label>
              <label for="profile-roles">Roles
                <input id="profile-roles" name="roles" [(ngModel)]="profileForm.roles" [disabled]="!canEditProfile()" placeholder="vip, bonus_req" />
              </label>
              <label for="profile-turnover">Turnover
                <input id="profile-turnover" name="turnover" inputmode="decimal" [(ngModel)]="profileForm.turnover" [disabled]="!canEditProfile()" />
              </label>
              <label for="profile-deposit">Total deposit
                <input id="profile-deposit" name="deposit" inputmode="decimal" [(ngModel)]="profileForm.totalDeposit" [disabled]="!canEditProfile()" />
              </label>
              <div class="profile-actions">
                <button class="btn primary" type="submit" [disabled]="profileSaving() || !canEditProfile()">{{ profileSaving() ? 'Saving…' : 'Save profile' }}</button>
                <button class="btn ghost" type="button" (click)="toggleUserActive()" [disabled]="profileSaving() || !canEditProfile()">
                  {{ user.is_active ? 'Deactivate' : 'Activate' }}
                </button>
              </div>
            </form>
            @if (profileError()) { <p class="error" role="alert">{{ profileError() }}</p> }
            @if (profileMessage()) { <p class="success" role="status">{{ profileMessage() }}</p> }
          </section>
        }
      </aside>

      <main class="card chat-card" aria-labelledby="chat-transcript-heading">
        <div class="chat-toolbar">
          <div>
            <h2 id="chat-transcript-heading">{{ selectedUser()?.email || 'Select a user' }}</h2>
            <small class="muted mono">
              @if (detail(); as loaded) { revision {{ loaded.conversation.revision }} · {{ loaded.conversation.preferred_language }} }
              @else { ingress-backed conversation }
            </small>
          </div>
          <div class="chat-actions">
            <button class="btn ghost compact-btn" type="button" (click)="refresh()" [disabled]="!conversationId()">Refresh</button>
            <button class="btn ghost compact-btn" type="button" (click)="toggleLive()" [disabled]="!conversationId()">{{ live() ? 'Pause' : 'Resume' }}</button>
            <button class="btn ghost compact-btn" type="button" (click)="startNew()">New chat</button>
          </div>
        </div>

        <div #messageViewport class="message-viewport" aria-live="polite">
          @if (traceTruncationNotice()) {
            <p class="trace-truncation" role="status">{{ traceTruncationNotice() }}</p>
          }
          @if (!selectedUser()) {
            <div class="chat-empty"><strong>Choose a user to begin.</strong><span>The ingress identity will come from the selected server record.</span></div>
          } @else if (!conversationId()) {
            <div class="chat-empty"><strong>Ready for a new conversation.</strong><span>Pick a capability below or write a message.</span></div>
          } @else if (!transcript().length) {
            <div class="chat-empty"><strong>Message accepted.</strong><span>Waiting for the durable transcript and turn assembler.</span></div>
          } @else {
            <ol class="messages">
              @for (row of transcript(); track row.messageId) {
                <li [class]="'message ' + row.direction">
                  <div class="message-bubble">
                    <p>{{ row.text }}</p>
                    <div class="message-meta">
                      <span>{{ row.createdAt | date: 'shortTime' }} · #{{ row.sequence }}</span>
                      @if (row.turnNumber !== null) { <span>turn {{ row.turnNumber }}@if (row.foldedWith > 1) { · {{ row.foldedWith }} fragments }</span> }
                      @else if (row.direction === 'inbound') { <span>assembling…</span> }
                    </div>
                  </div>
                  @if (row.delivery; as delivery) {
                    <button class="delivery-proof" type="button" [class]="'delivery-proof ' + delivery.outcome.status" (click)="inspectRun(delivery.runId)">
                      <strong>{{ delivery.outcome.status }}</strong>
                      <span>{{ delivery.outcome.reason_code }}</span>
                      @if (delivery.outcome.receipt_id) { <span class="mono">receipt {{ delivery.outcome.receipt_id }}</span> }
                    </button>
                    @if (delivery.showStoredText && delivery.outcome.text; as text) {
                      <div class="message outbound synthetic"><div class="message-bubble"><p>{{ text }}</p></div></div>
                    }
                  }
                </li>
              }
            </ol>
          }
        </div>

        <div class="capability-strip" aria-label="Supported capability examples">
          @for (capability of capabilities; track capability.label) {
            <button type="button" [class]="'capability ' + capability.kind" (click)="usePrompt(capability.text)" [disabled]="!selectedUser()">
              {{ capability.label }}
            </button>
          }
        </div>

        <div class="composer">
          <textarea id="chat-message" name="draft" [(ngModel)]="draft"
            aria-label="Message from the selected user"
            placeholder="Write as the selected user…" (keydown.enter)="composerEnter($event)"
            [disabled]="!selectedUser() || sending()"></textarea>
          <button class="send-button" type="button" (click)="send()" [disabled]="!selectedUser() || sending() || !draft.trim()">
            {{ sending() ? 'Sending…' : 'Send' }}
          </button>
        </div>
        <div class="composer-footer">
          <span>Enter to send · Shift+Enter for a new line</span>
          <details>
            <summary>Ingress settings</summary>
            <div class="advanced-grid">
              <label for="chat-conversation-key">Conversation key
                <input id="chat-conversation-key" name="conversationKey" [(ngModel)]="conversationKey" [disabled]="!!conversationId()" />
              </label>
              <label for="chat-language">Source language
                <input id="chat-language" name="sourceLanguage" [(ngModel)]="sourceLanguage" [disabled]="!!conversationId()" />
              </label>
            </div>
          </details>
        </div>
        @if (error()) { <p class="error" role="alert">{{ error() }}</p> }
        @if (loadError()) { <p class="error" role="alert">{{ loadError() }}</p> }
      </main>

      <aside class="right-rail">
        <section class="card trace" aria-labelledby="chat-trace-heading">
          <div class="card-header">
            <div><h2 id="chat-trace-heading">Flow trace</h2><small class="muted">Bounded durable projection</small></div>
            <span class="pill">{{ turns().length }} turns</span>
          </div>
          @if (ingressTrace().length) {
            <div class="inspection ingress-trace">
              <div class="stage"><span>Ingress</span><strong>{{ ingressTrace().length }} accepted in this tab</strong>
                @for (ingress of ingressTrace(); track ingress.sourceEventId) {
                  <small class="mono">{{ ingress.disposition }} · {{ ingress.messageId }} · receipt {{ ingress.receiptId }}</small>
                }
              </div>
            </div>
          }
          @if (!turns().length) {
            <div class="empty compact">The trace begins after the assembler seals a turn.</div>
          } @else {
            <ol class="timeline">
              @for (row of turns(); track row.turn.turn_id) {
                <li [class.active]="row.run?.run_id === selectedRunId()">
                  <button type="button" (click)="row.run && inspectRun(row.run.run_id)" [disabled]="!row.run">
                    <span class="timeline-index">{{ row.number }}</span>
                    <span>
                      <strong>{{ row.turn.close_reason }}</strong>
                      <small>{{ row.turn.message_ids.length }} message(s) · {{ row.turn.closed_at | date: 'mediumTime' }}</small>
                      @if (row.run; as run) { <small class="mono">{{ run.reason_code }} · {{ run.delivery.status }}</small> }
                      @else if (row.turn.dead_lettered) { <small class="bad-text">dead-lettered before launch</small> }
                      @else { <small>waiting for launch</small> }
                    </span>
                  </button>
                </li>
              }
            </ol>
          }

          @if (traceLoading()) { <div class="empty compact">Loading selected run…</div> }
          @if (traceError()) { <p class="error" role="alert">{{ traceError() }}</p> }
          @if (inspection(); as run) {
            <div class="inspection">
              <div class="inspection-heading">
                <div><strong>{{ run.status }}</strong><small class="mono">{{ run.run_id }}</small></div>
                <a class="btn ghost compact-btn" [routerLink]="['/runs', run.run_id]">Full inspector</a>
              </div>
              <div class="stage"><span>Run</span><strong>{{ run.reason_code }}</strong></div>
              @if (run.audit; as audit) {
                <div class="stage"><span>Understanding</span><strong>{{ audit.understanding.outcome }}</strong>
                  <small>{{ audit.understanding.model_calls_used }} model call(s) · {{ audit.understanding.usage.total_tokens | number }} tokens · {{ audit.understanding.usage.latency_ms | number }} ms</small></div>
                @for (intent of audit.understanding.intents; track intent.intent_id) {
                  <div class="stage nested"><span>Intent</span><strong>{{ intent.intent_id }}</strong><small>confidence {{ intent.confidence | number: '1.2-2' }} · action {{ intent.explicit_action_requested ? 'requested' : 'no' }}</small></div>
                }
                <div class="stage"><span>Reads</span><strong>{{ audit.reads.length }} / 4</strong><small>{{ audit.evidence.length }} evidence projection(s)</small></div>
                <div class="stage"><span>Verification</span><strong>{{ audit.verification?.aggregate_decision || 'not reached' }}</strong></div>
                <div class="stage"><span>Authorization</span><strong>{{ audit.authorization?.decision || audit.disposition || 'no business action' }}</strong>
                  @if (audit.authorization) { <small>{{ audit.authorization.action }} · {{ audit.authorization.reason_codes.join(', ') }}</small> }
                </div>
              }
              <div class="stage"><span>Commands</span><strong>{{ run.commands.length }}</strong>
                @for (command of run.commands; track command.command_id) { <small class="mono">{{ command.action }} · {{ command.status }} · attempt {{ command.attempt_count }}</small> }
              </div>
              <div class="stage"><span>Receipts</span><strong>{{ run.receipts.length }}</strong>
                @for (receipt of run.receipts; track receipt.receipt_id) { <small class="mono">{{ receipt.status }} · {{ receipt.result_code }}@if (receipt.reconciliation_required) { · reconcile }</small> }
              </div>
            </div>
          }
        </section>
      </aside>
    </div>
  `,
  styles: `
    .chat-header { margin-bottom: 18px; }
    .chat-shell { display: grid; grid-template-columns: minmax(270px, .72fr) minmax(520px, 1.55fr) minmax(300px, .83fr); gap: 16px; align-items: start; }
    .left-rail, .right-rail { display: grid; gap: 16px; }
    .run-chips { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 7px; }
    .run-chip { max-width: 330px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; border: 1px solid var(--line); border-radius: 999px; padding: 8px 11px; background: white; color: var(--muted); font-size: 9px; }
    .run-chip.warn { border-color: #d1a444; color: #7b5918; }
    .compact-btn { padding: 7px 9px; font-size: 10px; }
    .user-picker { display: grid; gap: 12px; }
    .user-list { display: grid; gap: 6px; max-height: 260px; overflow: auto; }
    .user-option { width: 100%; display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 10px; text-align: left; border: 1px solid var(--line); border-radius: 9px; background: white; cursor: pointer; }
    .user-option:hover:not(:disabled), .user-option.active { border-color: var(--amber-400); background: #fffaf0; }
    .user-option:disabled { cursor: not-allowed; opacity: .55; }
    .user-option span:first-child { min-width: 0; }
    .user-option strong, .user-option small { display: block; overflow: hidden; text-overflow: ellipsis; }
    .user-option small { margin-top: 3px; color: var(--muted); font-size: 8px; }
    .load-users { width: 100%; }
    .identity-facts { display: grid; gap: 8px; margin: 0 0 14px; }
    .identity-facts div { min-width: 0; }
    .identity-facts dd { margin: 4px 0 0; overflow-wrap: anywhere; font-size: 11px; }
    .profile-form { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .profile-form label:nth-child(2), .profile-actions { grid-column: 1 / -1; }
    .profile-actions { display: flex; flex-wrap: wrap; gap: 7px; }
    .chat-card { padding: 0; overflow: hidden; min-height: 720px; display: grid; grid-template-rows: auto minmax(400px, 1fr) auto auto auto; }
    .chat-toolbar { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 16px 18px; border-bottom: 1px solid var(--line); }
    .chat-toolbar h2 { margin: 0; }
    .chat-actions { display: flex; flex-wrap: wrap; gap: 6px; }
    .message-viewport { min-height: 420px; max-height: 58vh; overflow-y: auto; padding: 20px; background: linear-gradient(180deg, #f7f8f5, #fbfcfa); }
    .trace-truncation { margin: 0 0 16px; padding: 11px 12px; border: 1px solid #d1a444; border-radius: 9px; background: #fff6dc; color: #714f12; font-weight: 700; }
    .chat-empty { min-height: 340px; display: grid; place-content: center; gap: 7px; text-align: center; color: var(--muted); }
    .chat-empty strong { color: var(--ink); }
    .messages { list-style: none; display: grid; gap: 13px; margin: 0; padding: 0; }
    .message { display: grid; justify-items: start; gap: 5px; }
    .message.inbound { justify-items: end; }
    .message-bubble { max-width: min(78%, 620px); padding: 11px 13px; border: 1px solid var(--line); border-radius: 15px 15px 15px 4px; background: white; box-shadow: 0 4px 14px #11202a0a; }
    .message.inbound > .message-bubble { border-radius: 15px 15px 4px 15px; background: #fff3cf; border-color: #e7c76d; }
    .message.system .message-bubble { background: #f0f2ef; font-style: italic; }
    .message-bubble p { margin: 0; white-space: pre-wrap; line-height: 1.55; }
    .message-meta { display: flex; justify-content: space-between; gap: 10px; margin-top: 7px; color: var(--muted); font-size: 8px; }
    .delivery-proof { max-width: 78%; display: grid; gap: 3px; padding: 7px 9px; border: 1px solid var(--line); border-radius: 8px; text-align: left; background: #f7f7f4; color: var(--muted); font-size: 8px; cursor: pointer; }
    .delivery-proof.delivered { border-color: #92b798; background: #f1f7f2; }
    .delivery-proof.pending { border-color: #d0ad58; background: #fff9e9; }
    .delivery-proof.failed, .delivery-proof.missing { border-color: #d7a2a2; background: #fff3f3; }
    .delivery-proof span { overflow-wrap: anywhere; }
    .synthetic { margin-top: 5px; }
    .capability-strip { display: flex; gap: 6px; overflow-x: auto; padding: 10px 14px; border-top: 1px solid var(--line); background: white; }
    .capability { flex: 0 0 auto; border: 1px solid var(--line); border-radius: 999px; padding: 7px 10px; background: white; color: var(--muted); font-size: 9px; cursor: pointer; }
    .capability.action { border-color: #d4ad4d; color: #7a5918; }
    .capability.handoff { border-color: #c99797; color: #824848; }
    .composer { display: grid; grid-template-columns: 1fr auto; gap: 9px; padding: 12px 14px; border-top: 1px solid var(--line); background: white; }
    .composer textarea { min-height: 54px; max-height: 160px; resize: vertical; }
    .send-button { align-self: stretch; min-width: 86px; border: 1px solid #cc921e; border-radius: 9px; background: var(--amber-400); color: var(--navy-950); font-weight: 800; cursor: pointer; }
    .send-button:disabled { opacity: .5; cursor: not-allowed; }
    .composer-footer { display: flex; align-items: start; justify-content: space-between; gap: 15px; padding: 0 14px 13px; color: var(--muted); font-size: 9px; }
    .composer-footer details { text-align: right; }
    .composer-footer summary { cursor: pointer; }
    .advanced-grid { min-width: 360px; display: grid; grid-template-columns: 1fr 100px; gap: 8px; margin-top: 8px; text-align: left; }
    .trace { padding-bottom: 12px; }
    .timeline { list-style: none; display: grid; gap: 6px; margin: 0; padding: 0 0 14px; }
    .timeline li button { width: 100%; display: grid; grid-template-columns: 28px 1fr; gap: 8px; padding: 9px; border: 1px solid var(--line); border-radius: 9px; background: white; text-align: left; cursor: pointer; }
    .timeline li.active button { border-color: var(--amber-400); background: #fffaf0; }
    .timeline li button:disabled { cursor: default; }
    .timeline-index { display: grid; place-items: center; width: 25px; height: 25px; border-radius: 50%; background: var(--navy-950); color: white; font: 700 9px/1 var(--font-mono); }
    .timeline strong, .timeline small { display: block; }
    .timeline small { margin-top: 3px; color: var(--muted); font-size: 8px; overflow-wrap: anywhere; }
    .inspection { display: grid; gap: 7px; padding-top: 12px; border-top: 1px solid var(--line); }
    .inspection-heading { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
    .inspection-heading strong, .inspection-heading small { display: block; }
    .inspection-heading small { margin-top: 3px; color: var(--muted); font-size: 8px; overflow-wrap: anywhere; }
    .stage { display: grid; gap: 3px; padding: 8px 9px; border: 1px solid var(--line); border-radius: 8px; }
    .stage.nested { margin-left: 12px; }
    .stage span { color: var(--muted); font-size: 8px; text-transform: uppercase; letter-spacing: .06em; }
    .stage strong { font-size: 10px; overflow-wrap: anywhere; }
    .stage small { display: block; color: var(--muted); font-size: 8px; overflow-wrap: anywhere; }
    .hint { margin: 0; padding: 10px; border: 1px dashed var(--line); border-radius: 8px; color: var(--muted); font-size: 9px; line-height: 1.55; }
    .compact { padding: 14px; }
    .bad-text { color: #9b4848 !important; }
    @media (max-width: 1350px) { .chat-shell { grid-template-columns: 300px minmax(520px, 1fr); } .right-rail { grid-column: 1 / -1; } }
    @media (max-width: 900px) { .chat-shell { grid-template-columns: 1fr; } .right-rail { grid-column: auto; } .chat-card { min-height: 650px; } }
  `,
})
export class ChatPage {
  private readonly api = inject(AdminApiService);
  private readonly route = inject(ActivatedRoute);
  readonly session = inject(AdminSessionService);
  @ViewChild('messageViewport') private messageViewport?: ElementRef<HTMLElement>;

  readonly capabilities = CAPABILITIES;
  readonly users = signal<readonly AdminUser[]>([]);
  readonly nextAfterUserId = signal<string | null>(null);
  readonly usersLoading = signal(false);
  readonly userError = signal('');
  readonly userSearch = signal('');
  readonly userSearchMatches = signal<readonly AdminUser[]>([]);
  readonly selectedUser = signal<AdminUser | null>(null);
  readonly conversationId = signal<string | null>(null);
  readonly detail = signal<AdminConversationDetail | null>(null);
  readonly traceTruncationNotice = computed(() =>
    conversationTraceTruncationNotice(this.detail())
  );
  readonly sending = signal(false);
  readonly live = signal(true);
  readonly error = signal('');
  readonly loadError = signal('');
  readonly profileSaving = signal(false);
  readonly profileError = signal('');
  readonly profileMessage = signal('');
  readonly selectedRunId = signal<string | null>(null);
  readonly ingressTrace = signal<readonly IngressTraceRow[]>([]);
  readonly inspection = signal<AdminRunInspection | null>(null);
  readonly traceLoading = signal(false);
  readonly traceError = signal('');
  readonly canEditProfile = computed(() => this.session.configured() && this.session.adminRole() === 'owner');
  readonly searchActive = computed(() => this.userSearch().trim().length > 0);
  readonly visibleUsers = computed(() => this.searchActive()
    ? this.userSearchMatches()
    : this.users());
  profileForm: ProfileForm = emptyProfileForm();
  conversationKey = newOpaqueId('chat');
  sourceLanguage = 'pl';
  draft = '';
  private loadedTenant = '';
  private userGeneration = 0;
  private loadGeneration = 0;
  private traceGeneration = 0;
  private inspectedSummarySignature: string | null = null;
  private refreshInFlight = false;
  private refreshQueued = false;
  private readonly userSearchTerms = new Subject<string>();
  private profileAttempt: UserMutationAttempt | null = null;
  private activeAttempt: UserMutationAttempt | null = null;
  private readonly requestedUserId = this.route.snapshot.queryParamMap.get('userId');
  private readonly requestedConversationId = this.route.snapshot.queryParamMap.get('conversationId');

  readonly transcript = computed<readonly TranscriptRow[]>(() => {
    const loaded = this.detail();
    if (!loaded) return [];
    const visibleMessages = loaded.messages.filter((message) => messageIsDisplayable(message, loaded.runs));
    const visibleIds = new Set(visibleMessages.map((message) => message.message_id));
    const runsById = new Map(loaded.runs.map((run) => [run.run_id, run]));
    const folded = new Map<string, { number: number; size: number; last: boolean; turnId: string }>();
    loaded.turns.forEach((turn, index) => turn.message_ids.forEach((messageId, position) => folded.set(messageId, {
      number: index + 1, size: turn.message_ids.length, last: position === turn.message_ids.length - 1, turnId: turn.turn_id,
    })));
    const deliveryByTurn = new Map<string, TurnDelivery>();
    for (const turn of loaded.turns) {
      const run = turn.run_id ? runsById.get(turn.run_id) : undefined;
      if (run?.turn_id === turn.turn_id) deliveryByTurn.set(turn.turn_id, {
        runId: run.run_id,
        outcome: run.delivery,
        showStoredText: run.delivery.status === 'delivered' && run.delivery.message_id !== null && !visibleIds.has(run.delivery.message_id),
      });
    }
    return visibleMessages.map((message) => {
      const fold = folded.get(message.message_id);
      return {
        messageId: message.message_id, sequence: message.sequence, direction: message.direction,
        text: message.text, createdAt: message.created_at, turnNumber: fold?.number ?? null,
        foldedWith: fold?.size ?? 0,
        delivery: fold?.last ? (deliveryByTurn.get(fold.turnId) ?? null) : null,
      };
    });
  });

  readonly turns = computed<readonly TurnRow[]>(() => {
    const loaded = this.detail();
    if (!loaded) return [];
    const runsById = new Map(loaded.runs.map((run) => [run.run_id, run]));
    return loaded.turns.map((turn, index) => ({ turn, number: index + 1,
      run: turn.run_id !== null && runsById.get(turn.run_id)?.turn_id === turn.turn_id ? (runsById.get(turn.run_id) ?? null) : null }));
  });

  readonly flowPending = computed(() => {
    if (!this.conversationId()) return false;
    const loaded = this.detail();
    if (!loaded || !loaded.turns.length) return true;
    const sealedMessageIds = new Set(
      loaded.turns.flatMap((turn) => turn.message_ids),
    );
    if (loaded.messages.some(
      (message) => message.direction === 'inbound' && !sealedMessageIds.has(message.message_id),
    )) return true;
    const latest = this.turns()[this.turns().length - 1];
    if (!latest) return true;
    if (latest.turn.dead_lettered) return false;
    if (!latest.run) return true;
    return latest.run.delivery.status === 'pending';
  });
  readonly terminalLabel = computed(() => {
    if (!this.conversationId()) return 'no active conversation';
    const latest = this.turns()[this.turns().length - 1];
    if (latest?.turn.dead_lettered) return 'terminal · dead-lettered';
    if (latest?.run) return `terminal · ${latest.run.delivery.status}`;
    return 'terminal state unavailable';
  });

  private readonly tenantReset = effect(() => {
    const tenantId = this.session.tenantId();
    if (tenantId !== this.loadedTenant) {
      this.loadedTenant = tenantId;
      this.resetTenantState();
      if (tenantId) {
        this.loadUsers(true);
        if (this.requestedUserId) this.loadRequestedUser(this.requestedUserId);
        if (this.requestedConversationId) {
          this.conversationId.set(this.requestedConversationId);
          this.refresh();
        }
      }
    }
  });

  constructor() {
    interval(POLL_INTERVAL_MS).pipe(takeUntilDestroyed()).subscribe(() => {
      if (this.live() && this.conversationId()) this.refresh();
    });
    this.userSearchTerms.pipe(
      map((value) => normalizedEmailPrefix(value)),
      debounceTime(250),
      distinctUntilChanged(),
      takeUntilDestroyed(),
    ).subscribe((prefix) => this.executeUserSearch(prefix));
  }

  loadUsers(reset: boolean): void {
    if (!this.session.configured() || this.usersLoading() || this.searchActive()) return;
    const cursor = reset ? null : this.nextAfterUserId();
    if (!reset && !cursor) return;
    const expectedTenant = this.session.tenantId();
    const generation = ++this.userGeneration;
    this.usersLoading.set(true);
    this.api.listUsers(cursor, 25).subscribe({
      next: (page) => {
        if (generation !== this.userGeneration) return;
        this.usersLoading.set(false);
        if (this.session.tenantId() !== expectedTenant || page.tenant_id !== expectedTenant || page.items.some((user) => user.tenant_id !== expectedTenant)) {
          this.userError.set('The API returned users for another tenant.');
          return;
        }
        this.users.set(reset ? page.items : mergeUsers(this.users(), page.items));
        this.nextAfterUserId.set(page.next_after_user_id);
        this.userError.set('');
      },
      error: (error: unknown) => {
        if (generation !== this.userGeneration) return;
        this.usersLoading.set(false);
        this.userError.set(apiErrorMessage(error, 'Unable to load users'));
      },
    });
  }

  reloadUsers(): void {
    const prefix = normalizedEmailPrefix(this.userSearch());
    if (!prefix) {
      this.loadUsers(true);
    } else if (EMAIL_PREFIX.test(prefix)) {
      this.executeUserSearch(prefix);
    } else {
      this.userError.set('Email prefix contains unsupported characters or exceeds 128 characters.');
    }
  }

  userSearchChanged(value: string): void {
    this.userSearch.set(value);
    this.userError.set('');
    this.userGeneration += 1;
    this.usersLoading.set(false);
    this.userSearchMatches.set([]);
    const prefix = normalizedEmailPrefix(value);
    if (prefix && !EMAIL_PREFIX.test(prefix)) {
      this.userError.set('Email prefix contains unsupported characters or exceeds 128 characters.');
    } else if (prefix) this.userSearchTerms.next(prefix);
    else if (!this.users().length) this.loadUsers(true);
  }

  private executeUserSearch(prefix: string): void {
    if (!prefix || !EMAIL_PREFIX.test(prefix) ||
      normalizedEmailPrefix(this.userSearch()) !== prefix || !this.session.configured()) return;
    const expectedTenant = this.session.tenantId();
    const generation = ++this.userGeneration;
    this.usersLoading.set(true);
    this.api.searchUsers(prefix, 25).subscribe({
      next: (page) => {
        if (generation !== this.userGeneration) return;
        this.usersLoading.set(false);
        if (this.session.tenantId() !== expectedTenant || page.tenant_id !== expectedTenant ||
          page.next_after_user_id !== null || page.items.some((user) =>
            user.tenant_id !== expectedTenant || !normalizedEmailPrefix(user.email).startsWith(prefix))) {
          this.userSearchMatches.set([]);
          this.userError.set('The API returned users outside this tenant or email prefix.');
          return;
        }
        this.userSearchMatches.set(page.items);
        this.userError.set('');
      },
      error: (error: unknown) => {
        if (generation !== this.userGeneration) return;
        this.usersLoading.set(false);
        this.userSearchMatches.set([]);
        this.userError.set(apiErrorMessage(error, 'Unable to search users'));
      },
    });
  }

  selectUser(user: AdminUser): void {
    if (this.conversationId() && this.selectedUser()?.user_id !== user.user_id) {
      this.userError.set('Start a new conversation before changing the trusted user.');
      return;
    }
    this.selectedUser.set(user);
    this.profileForm = profileFromUser(user);
    this.profileError.set('');
    this.profileMessage.set('');
    this.userError.set('');
  }

  saveProfile(): void {
    const user = this.selectedUser();
    if (!user || !this.canEditProfile()) {
      this.profileError.set('Owner authority is required to edit this profile.');
      return;
    }
    const payload = this.validatedProfile(user.revision);
    if (!payload) return;
    const semantic = JSON.stringify([user.user_id, payload]);
    if (this.profileAttempt?.semantic !== semantic) this.profileAttempt = {
      semantic,
      key: mutationKey('user-profile'),
      expectedRevision: user.revision,
      expected: expectedUserMutation(user, {
        country: payload.country,
        roles: payload.roles,
        turnover: payload.turnover,
        totalDeposit: payload.total_deposit,
      }),
    };
    const attempt = this.profileAttempt;
    this.profileSaving.set(true);
    this.profileError.set('');
    this.profileMessage.set('');
    this.api.replaceUserProfile(user.user_id, payload, attempt.key).subscribe({
      next: (response) => this.acceptUserMutation(response, attempt, 'replace_profile'),
      error: (error: unknown) => {
        this.profileSaving.set(false);
        this.profileError.set(apiErrorMessage(error, 'Unable to update the user profile'));
      },
    });
  }

  toggleUserActive(): void {
    const user = this.selectedUser();
    if (!user || !this.canEditProfile()) {
      this.profileError.set('Owner authority is required to change account state.');
      return;
    }
    const desired = !user.is_active;
    const semantic = JSON.stringify([user.user_id, desired, user.revision]);
    if (this.activeAttempt?.semantic !== semantic) this.activeAttempt = {
      semantic,
      key: mutationKey('user-active'),
      expectedRevision: user.revision,
      expected: expectedUserMutation(user, { isActive: desired }),
    };
    const attempt = this.activeAttempt;
    this.profileSaving.set(true);
    this.profileError.set('');
    this.profileMessage.set('');
    this.api.setUserActive(user.user_id, desired, user.revision, attempt.key).subscribe({
      next: (response) => this.acceptUserMutation(response, attempt, 'set_active'),
      error: (error: unknown) => {
        this.profileSaving.set(false);
        this.profileError.set(apiErrorMessage(error, 'Unable to change the user state'));
      },
    });
  }

  usePrompt(text: string): void {
    this.draft = text;
  }

  composerEnter(event: Event): void {
    if (!(event instanceof KeyboardEvent) || event.shiftKey) return;
    event.preventDefault();
    this.send();
  }

  send(): void {
    this.error.set('');
    const payload = this.validatedMessage();
    const user = this.selectedUser();
    if (!payload || !user) return;
    const expectedTenant = this.session.tenantId();
    const expectedUserId = user.user_id;
    const expectedConversationId = this.conversationId();
    this.sending.set(true);
    this.live.set(true);
    this.api.sendIngressMessage(payload, user.email, this.sourceLanguage.trim()).subscribe({
      next: (accepted) => {
        this.sending.set(false);
        if (this.session.tenantId() !== expectedTenant || this.selectedUser()?.user_id !== expectedUserId) {
          this.error.set('The tenant or selected user changed while the message was in flight.');
          return;
        }
        if (expectedConversationId && accepted.conversation_id !== expectedConversationId) {
          this.error.set('Ingress returned another conversation for the active chat key.');
          return;
        }
        const ingress: IngressTraceRow = {
          sourceEventId: payload.source_event_id,
          disposition: accepted.disposition,
          receiptId: accepted.receipt_id,
          messageId: accepted.message_id,
          conversationId: accepted.conversation_id,
        };
        this.ingressTrace.update((rows) => [
          ...rows.filter((row) => row.sourceEventId !== ingress.sourceEventId),
          ingress,
        ].slice(-25));
        this.draft = '';
        this.conversationId.set(accepted.conversation_id);
        this.refresh();
      },
      error: (error: unknown) => {
        this.sending.set(false);
        this.error.set(apiErrorMessage(error, 'The message was not accepted'));
      },
    });
  }

  refresh(): void {
    const conversationId = this.conversationId();
    if (!conversationId || !this.session.configured()) return;
    if (this.refreshInFlight) {
      this.refreshQueued = true;
      return;
    }
    this.refreshInFlight = true;
    const expectedTenant = this.session.tenantId();
    const generation = ++this.loadGeneration;
    this.api.getConversation(conversationId).pipe(finalize(() => {
      this.refreshInFlight = false;
      if (this.refreshQueued) {
        this.refreshQueued = false;
        queueMicrotask(() => this.refresh());
      }
    })).subscribe({
      next: (detail) => {
        if (generation !== this.loadGeneration) return;
        if (this.session.tenantId() !== expectedTenant || detail.conversation.tenant_id !== expectedTenant ||
          detail.conversation.conversation_id !== conversationId) {
          this.loadError.set('The API returned a conversation outside the requested tenant or ID.');
          return;
        }
        if (this.selectedUser() && detail.conversation.user_id !== this.selectedUser()!.user_id) {
          this.loadError.set('The conversation belongs to another selected user.');
          return;
        }
        this.loadError.set('');
        this.detail.set(detail);
        this.sourceLanguage = detail.conversation.preferred_language;
        this.selectLatestRun(detail);
        queueMicrotask(() => this.scrollToLatest());
        if (!this.flowPending() && detail.turns.length) this.live.set(false);
      },
      error: (error: unknown) => {
        if (generation === this.loadGeneration) this.loadError.set(apiErrorMessage(error, 'Unable to load the conversation'));
      },
    });
  }

  inspectRun(runId: string, summarySignature = this.summarySignature(runId)): void {
    this.selectedRunId.set(runId);
    this.inspectedSummarySignature = summarySignature;
    this.inspection.set(null);
    this.traceError.set('');
    this.traceLoading.set(true);
    const expectedTenant = this.session.tenantId();
    const generation = ++this.traceGeneration;
    this.api.getRun(runId).subscribe({
      next: (inspection) => {
        if (generation !== this.traceGeneration) return;
        this.traceLoading.set(false);
        if (this.session.tenantId() !== expectedTenant || inspection.tenant_id !== expectedTenant || inspection.run_id !== runId) {
          this.inspectedSummarySignature = null;
          this.traceError.set('The API returned a run outside this trace scope.');
          return;
        }
        this.inspection.set(inspection);
      },
      error: (error: unknown) => {
        if (generation !== this.traceGeneration) return;
        this.traceLoading.set(false);
        this.inspectedSummarySignature = null;
        this.traceError.set(apiErrorMessage(error, 'Unable to load the run trace'));
      },
    });
  }

  toggleLive(): void { this.live.update((value) => !value); }

  startNew(): void {
    this.loadGeneration += 1;
    this.traceGeneration += 1;
    this.conversationId.set(null);
    this.detail.set(null);
    this.selectedRunId.set(null);
    this.inspectedSummarySignature = null;
    this.inspection.set(null);
    this.ingressTrace.set([]);
    this.conversationKey = newOpaqueId('chat');
    this.draft = '';
    this.error.set('');
    this.loadError.set('');
    this.traceError.set('');
    this.live.set(true);
  }

  private loadRequestedUser(userId: string): void {
    const expectedTenant = this.session.tenantId();
    this.api.getUser(userId).subscribe({
      next: (user) => {
        if (this.session.tenantId() !== expectedTenant || user.tenant_id !== expectedTenant || user.user_id !== userId) {
          this.userError.set('The requested user is outside this tenant.');
          return;
        }
        this.users.set(mergeUsers(this.users(), [user]));
        this.selectUser(user);
      },
      error: (error: unknown) => this.userError.set(apiErrorMessage(error, 'Unable to load the requested user')),
    });
  }

  private acceptUserMutation(
    response: AdminUserMutationResponse,
    attempt: UserMutationAttempt,
    operation: 'replace_profile' | 'set_active',
  ): void {
    this.profileSaving.set(false);
    const user = response.user;
    const selected = this.selectedUser();
    if (!selected || response.receipt.tenant_id !== this.session.tenantId() ||
      response.receipt.target.tenant_id !== this.session.tenantId() || response.receipt.target.resource_kind !== 'user' ||
      response.receipt.target.resource_id !== selected.user_id || response.receipt.operation !== operation ||
      response.receipt.idempotency_key !== attempt.key || response.receipt.status !== 'completed' ||
      response.receipt.before_revision !== attempt.expectedRevision ||
      response.receipt.after_revision !== attempt.expectedRevision + 1 ||
      response.receipt.result_code !== (operation === 'replace_profile'
        ? 'admin_user_replace_profile_completed'
        : 'admin_user_set_active_completed') ||
      !response.receipt.result_fingerprint || !/^[0-9a-f]{64}$/.test(response.receipt.result_fingerprint) ||
      !user || user.revision !== attempt.expectedRevision + 1 ||
      !matchesExpectedUser(user, attempt.expected)) {
      this.profileAttempt = null;
      this.activeAttempt = null;
      this.profileError.set('The API did not return an exact completed user mutation receipt.');
      return;
    }
    this.profileAttempt = null;
    this.activeAttempt = null;
    this.selectedUser.set(user);
    this.profileForm = profileFromUser(user);
    this.users.set(mergeUsers(this.users().filter((item) => item.user_id !== user.user_id), [user]));
    this.profileMessage.set(`Profile updated to revision ${user.revision}.`);
  }

  private validatedProfile(expectedRevision: number): ReplaceAdminUserProfileRequest | null {
    const country = this.profileForm.country.trim().toUpperCase();
    const roles = this.profileForm.roles.split(',').map((role) => role.trim()).filter(Boolean);
    const turnover = this.profileForm.turnover.trim();
    const totalDeposit = this.profileForm.totalDeposit.trim();
    if (!/^[A-Z]{2}$/.test(country)) {
      this.profileError.set('Country must be a two-letter code.'); return null;
    }
    if (roles.length !== new Set(roles).size || roles.some((role) => !ROLE.test(role))) {
      this.profileError.set('Roles must be unique lower-case identifiers.'); return null;
    }
    if (!DECIMAL_AMOUNT.test(turnover) || !DECIMAL_AMOUNT.test(totalDeposit)) {
      this.profileError.set('Turnover and deposit must be non-negative decimal amounts.'); return null;
    }
    return { country, roles, turnover, total_deposit: totalDeposit, expected_revision: expectedRevision };
  }

  private validatedMessage(): { source_event_id: string; conversation_key: string; message_text: string; idempotency_key: string } | null {
    const user = this.selectedUser();
    const language = this.sourceLanguage.trim();
    const key = this.conversationKey.trim();
    const text = this.draft.trim();
    if (!this.session.configured()) { this.error.set('Configure the tenant and Admin bearer token first.'); return null; }
    if (!this.session.ingressConfigured()) { this.error.set('Configure MAS_LOCAL_INGRESS_TOKEN for Live Chat first.'); return null; }
    if (!user) { this.error.set('Select a tenant user before sending.'); return null; }
    if (!user.is_active) { this.error.set('Activate the selected user before sending.'); return null; }
    if (!/^[a-z]{2,3}(?:-[A-Z]{2})?$/.test(language)) { this.error.set('Source language must be a code such as pl, en, ru, or de-DE.'); return null; }
    if (!/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$/.test(key)) { this.error.set('The conversation key contains unsupported characters.'); return null; }
    if (!text) { this.error.set('Write a message before sending it.'); return null; }
    if (Array.from(text).length > 12_000) { this.error.set('A message cannot exceed 12,000 characters.'); return null; }
    const eventId = newOpaqueId('event');
    return { source_event_id: eventId, conversation_key: key, message_text: text, idempotency_key: eventId };
  }

  private selectLatestRun(detail: AdminConversationDetail): void {
    const selected = detail.runs.find((run) => run.run_id === this.selectedRunId());
    const target = selected ?? detail.runs[0];
    if (!target) return;
    const signature = runSummarySignature(target);
    const pendingRefresh = target.delivery.status === 'pending' && !this.traceLoading();
    if (this.selectedRunId() !== target.run_id ||
      this.inspectedSummarySignature !== signature || pendingRefresh) {
      this.inspectRun(target.run_id, signature);
    }
  }

  private summarySignature(runId: string): string {
    const summary = this.detail()?.runs.find((run) => run.run_id === runId);
    return summary ? runSummarySignature(summary) : runId;
  }

  private scrollToLatest(): void {
    const element = this.messageViewport?.nativeElement;
    if (element) element.scrollTop = element.scrollHeight;
  }

  private resetTenantState(): void {
    this.userGeneration += 1;
    this.loadGeneration += 1;
    this.traceGeneration += 1;
    this.users.set([]);
    this.userSearch.set('');
    this.userSearchMatches.set([]);
    this.nextAfterUserId.set(null);
    this.selectedUser.set(null);
    this.conversationId.set(null);
    this.detail.set(null);
    this.inspection.set(null);
    this.ingressTrace.set([]);
    this.selectedRunId.set(null);
    this.inspectedSummarySignature = null;
    this.usersLoading.set(false);
    this.sending.set(false);
    this.profileSaving.set(false);
    this.refreshQueued = false;
    this.profileForm = emptyProfileForm();
    this.error.set(''); this.loadError.set(''); this.userError.set(''); this.profileError.set(''); this.traceError.set('');
  }
}

function emptyProfileForm(): ProfileForm { return { country: 'PL', roles: '', turnover: '0', totalDeposit: '0' }; }
function profileFromUser(user: AdminUser): ProfileForm {
  return { country: user.country, roles: user.roles.join(', '), turnover: user.turnover, totalDeposit: user.total_deposit };
}
function expectedUserMutation(
  user: AdminUser,
  overrides: Partial<ExpectedUserMutation>,
): ExpectedUserMutation {
  return {
    tenantId: user.tenant_id,
    userId: user.user_id,
    email: user.email,
    country: user.country,
    roles: user.roles,
    turnover: user.turnover,
    totalDeposit: user.total_deposit,
    isActive: user.is_active,
    createdAt: user.created_at,
    ...overrides,
  };
}
function matchesExpectedUser(user: AdminUser, expected: ExpectedUserMutation): boolean {
  return user.tenant_id === expected.tenantId && user.user_id === expected.userId &&
    user.email === expected.email && user.country === expected.country &&
    user.turnover === expected.turnover && user.total_deposit === expected.totalDeposit &&
    user.is_active === expected.isActive && user.created_at === expected.createdAt &&
    user.roles.length === expected.roles.length &&
    user.roles.every((role, index) => role === expected.roles[index]);
}
function runSummarySignature(run: AdminRunSummary): string {
  return JSON.stringify([
    run.run_id,
    run.status,
    run.reason_code,
    run.action,
    run.delivery.status,
    run.delivery.reason_code,
    run.delivery.child_run_id,
    run.delivery.receipt_id,
    run.delivery.message_id,
    run.delivery.message_sequence,
    run.delivery.delivered_at,
  ]);
}
function normalizedEmailPrefix(value: string): string {
  return value.normalize('NFKC').trim().toLowerCase();
}
function mergeUsers(existing: readonly AdminUser[], incoming: readonly AdminUser[]): readonly AdminUser[] {
  const byId = new Map(existing.map((user) => [user.user_id, user]));
  incoming.forEach((user) => byId.set(user.user_id, user));
  return [...byId.values()].sort((left, right) => left.email.localeCompare(right.email) || left.user_id.localeCompare(right.user_id));
}
function mutationKey(prefix: string): string { return `${prefix}-${globalThis.crypto.randomUUID()}`; }
function newOpaqueId(prefix: string): string { return `${prefix}-${globalThis.crypto.randomUUID()}`; }
