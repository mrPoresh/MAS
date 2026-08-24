import { Component, computed, effect, inject, signal } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';
import { interval } from 'rxjs';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import {
  AdminConversationDetail,
  AdminReplyDeliverySummary,
  AdminRunSummary,
  AdminTurnSummary,
} from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';
import { messageIsDisplayable } from '../core/delivery-proof';

const POLL_INTERVAL_MS = 1_500;

interface TranscriptRow {
  readonly messageId: string;
  readonly sequence: number;
  readonly direction: 'inbound' | 'outbound' | 'system';
  readonly text: string;
  readonly createdAt: string;
  readonly turnNumber: number | null;
  readonly foldedWith: number;
  /** Set on the last message of a turn whose run has a durable delivery outcome. */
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

@Component({
  selector: 'mas-chat-page',
  standalone: true,
  imports: [FormsModule, RouterLink],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Live path</p>
        <h1>Live chat</h1>
        <p class="subtitle">
          Send real messages through ingress and watch the assembler decide what counts as
          one turn. Unlike the simulator, this path stores everything and runs the real
          timers, so a pause is a pause.
        </p>
      </div>
      <div class="run-chips">
        @if (conversationId(); as id) {
          <span class="run-chip mono">{{ id }}</span>
        }
        <span class="run-chip mono" [class.warn]="!live()">
          {{ live() ? 'polling every 1.5s' : 'paused' }}
        </span>
      </div>
    </header>

    @if (!session.configured()) {
      <p class="notice" role="status">
        Configure a tenant and bearer token on the Environment page before sending messages.
      </p>
    }

    <div class="chat-layout">
      <section class="card composer" aria-labelledby="composer-heading">
        <div class="card-header">
          <h2 id="composer-heading">Sender</h2>
          <span class="pill">quiet window 2s · hard window 8s</span>
        </div>

        <div class="form-grid">
          <label for="chat-conversation-key">
            Conversation key
            <input
              id="chat-conversation-key"
              name="conversationKey"
              autocomplete="off"
              [(ngModel)]="conversationKey"
              [disabled]="!!conversationId()"
              required
            />
            <small class="field-hint">
              The key the source uses for this thread. It is locked once the conversation
              exists, because changing it would start a different one.
            </small>
          </label>
          <label for="chat-email">
            Trusted user email
            <input
              id="chat-email"
              name="trustedEmail"
              type="email"
              autocomplete="off"
              [(ngModel)]="trustedEmail"
              [disabled]="!!conversationId()"
              required
            />
          </label>
          <label for="chat-language">
            Source language
            <input
              id="chat-language"
              name="sourceLanguage"
              [(ngModel)]="sourceLanguage"
              [disabled]="!!conversationId()"
              placeholder="ru"
              required
            />
            <small class="field-hint">
              Must match the worker's configured response language, or the run fails closed.
            </small>
          </label>
        </div>

        <label class="composer-text" for="chat-message">
          Message
          <textarea
            id="chat-message"
            name="draft"
            [(ngModel)]="draft"
            placeholder="Напиши сообщение…"
            (keydown.control.enter)="send()"
          ></textarea>
        </label>

        <div class="actions">
          <button
            class="btn accent"
            type="button"
            (click)="send()"
            [disabled]="sending() || !session.configured()"
          >
            {{ sending() ? 'Sending…' : 'Send message' }}
          </button>
          <button class="btn ghost" type="button" (click)="refresh()" [disabled]="!conversationId()">
            Refresh now
          </button>
          <button class="btn ghost" type="button" (click)="toggleLive()">
            {{ live() ? 'Pause polling' : 'Resume polling' }}
          </button>
          <button class="btn ghost" type="button" (click)="startNew()">New conversation</button>
        </div>

        <p class="hint">
          Send two messages within two seconds of each other. They arrive as two messages and
          are answered as one turn — that difference is what the transcript below shows.
        </p>

        @if (error()) {
          <p class="error" role="alert">{{ error() }}</p>
        }
      </section>

      <section class="card transcript-card" aria-labelledby="transcript-heading" aria-live="polite">
        <div class="card-header">
          <div>
            <h2 id="transcript-heading">Transcript</h2>
            @if (detail(); as loaded) {
              <small class="muted mono">
                revision {{ loaded.conversation.revision }} ·
                {{ loaded.conversation.preferred_language }}
              </small>
            }
          </div>
          @if (detail()?.conversation?.requires_operator) {
            <span class="pill bad">operator</span>
          }
        </div>

        @if (!conversationId()) {
          <div class="empty">Send the first message to open a conversation.</div>
        } @else if (!transcript().length) {
          <div class="empty">The message was accepted; the transcript appears once it is stored.</div>
        } @else {
          <ol class="transcript">
            @for (row of transcript(); track row.messageId) {
              <li [class]="'bubble ' + row.direction">
                <p class="bubble-text">{{ row.text }}</p>
                <div class="bubble-meta mono">
                  <span>#{{ row.sequence }} · {{ row.direction }}</span>
                  @if (row.turnNumber !== null) {
                    <span class="turn-tag" [class.folded]="row.foldedWith > 1">
                      turn {{ row.turnNumber }}
                      @if (row.foldedWith > 1) {
                        · folded with {{ row.foldedWith - 1 }} more
                      }
                    </span>
                  } @else if (row.direction === 'inbound') {
                    <span class="turn-tag pending">assembling…</span>
                  }
                </div>
                @if (row.delivery; as delivery) {
                  <div [class]="'delivery ' + delivery.outcome.status">
                    <p class="delivery-label mono">
                      <a [routerLink]="['/runs', delivery.runId]">{{ delivery.runId }}</a>
                      @switch (delivery.outcome.status) {
                        @case ('delivered') {
                          — delivered as message #{{ delivery.outcome.message_sequence }}
                          · receipt {{ delivery.outcome.receipt_id }}
                        }
                        @case ('pending') {
                          — delivery pending; no stored reply is claimed yet
                        }
                        @case ('failed') {
                          — delivery failed; no reply was delivered
                        }
                        @default {
                          — receipt-backed delivery proof is missing
                        }
                      }
                    </p>
                    @if (delivery.outcome.child_run_id; as childRunId) {
                      <p class="delivery-detail mono">
                        child <a [routerLink]="['/runs', childRunId]">{{ childRunId }}</a>
                        · {{ delivery.outcome.reason_code }}
                      </p>
                    } @else {
                      <p class="delivery-detail mono">{{ delivery.outcome.reason_code }}</p>
                    }
                    @if (delivery.showStoredText && delivery.outcome.text; as storedText) {
                      <p class="bubble-text">{{ storedText }}</p>
                    }
                  </div>
                }
              </li>
            }
          </ol>
          <p class="hint">
            “Delivered” appears only when a completed StoreReply receipt matches the exact
            stored outbound message. Composed text alone is never treated as delivery proof.
          </p>
        }
        @if (loadError()) {
          <p class="error" role="alert">{{ loadError() }}</p>
        }
      </section>

      <section class="card turns-card" aria-labelledby="turns-heading">
        <div class="card-header">
          <h2 id="turns-heading">Turns</h2>
          <span class="pill">{{ turns().length }} sealed</span>
        </div>
        @if (!turns().length) {
          <div class="empty compact">
            No turn has been sealed yet. A turn appears once the assembler stops waiting.
          </div>
        } @else {
          <ul class="turn-list">
            @for (row of turns(); track row.turn.turn_id) {
              <li>
                <div class="turn-heading">
                  <strong>Turn {{ row.number }}</strong>
                  <span class="pill">{{ row.turn.close_reason }}</span>
                </div>
                <dl>
                  <dt>Messages</dt>
                  <dd>{{ row.turn.message_ids.length }} folded into one answer</dd>
                  <dt>Run</dt>
                  <dd>
                    @if (row.run) {
                      <a [routerLink]="['/runs', row.run.run_id]" class="mono">
                        {{ row.run.reason_code }}
                      </a>
                    } @else if (row.turn.dead_lettered) {
                      Retired after its launch budget ran out; it produced no run and no reply.
                    } @else if (row.turn.run_id; as lostRunId) {
                      Launched, but its run record is missing:
                      <a [routerLink]="['/runs', lostRunId]" class="mono">{{ lostRunId }}</a>.
                    } @else {
                      Waiting for the launch worker.
                    }
                  </dd>
                  @if (row.run; as run) {
                    <dt>Delivery</dt>
                    <dd [class]="'delivery-state ' + run.delivery.status">
                      {{ run.delivery.status }} · {{ run.delivery.reason_code }}
                    </dd>
                  }
                </dl>
              </li>
            }
          </ul>
          @if (waitingForLaunch()) {
            <p class="hint">
              A sealed turn waits here until the launch worker claims it. If it never moves, that
              worker is not running: the action path is off unless
              <code>MAS_WORKER_ACTION_PATH_ENABLED=true</code> is set and the worker was
              restarted. Assembly and launch are separate ticks, so turns keep being sealed
              either way.
            </p>
          }
        }
      </section>
    </div>
  `,
  styles: `
    .chat-layout { display: grid; grid-template-columns: minmax(340px, .95fr) minmax(360px, 1.15fr) minmax(280px, .9fr); gap: 18px; align-items: start; }
    .composer { display: grid; gap: 16px; }
    .composer-text textarea { min-height: 96px; }
    .field-hint { display: block; margin-top: 6px; color: var(--muted); font-size: 10px; line-height: 1.55; }
    .hint { margin: 0; padding: 12px 13px; border: 1px dashed var(--line); border-radius: 9px; color: var(--muted); font-size: 11px; line-height: 1.6; }
    .run-chips { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 7px; }
    .run-chip { max-width: 320px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; border: 1px solid var(--line); border-radius: 999px; padding: 8px 11px; background: white; color: var(--muted); font-size: 10px; }
    .transcript { display: grid; gap: 10px; margin: 0; padding: 0; list-style: none; }
    .bubble { padding: 12px 13px; border: 1px solid var(--line); border-radius: 11px; background: #fafbf9; }
    .bubble.outbound { background: #f2f7f2; margin-left: 24px; }
    .bubble.system { background: #f7f6f2; font-style: italic; }
    .bubble-text { margin: 0; white-space: pre-wrap; line-height: 1.6; font-size: 13px; }
    .bubble-meta { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 6px; margin-top: 9px; color: var(--muted); font-size: 10px; }
    .turn-tag { padding: 2px 8px; border: 1px solid var(--line); border-radius: 999px; background: white; }
    .turn-tag.folded { border-color: #7ba17f; color: #3f6b45; }
    .turn-tag.pending { border-style: dashed; }
    .delivery { margin-top: 11px; padding: 11px 12px; border-left: 3px solid var(--line); border-radius: 0 9px 9px 0; background: #f7f6f2; }
    .delivery.delivered { border-color: #4f8558; background: #f2f7f2; }
    .delivery.pending { border-color: #b28a3d; background: #fbf7ed; }
    .delivery.failed { border-color: #a45252; background: #fbf1f1; }
    .delivery-label { margin: 0; color: var(--muted); font-size: 9px; text-transform: uppercase; letter-spacing: .06em; }
    .delivery-detail { margin: 7px 0 0; color: var(--muted); font-size: 9px; overflow-wrap: anywhere; }
    .delivery .bubble-text { margin-top: 9px; }
    .delivery-state { font-weight: 600; }
    .delivery-state.delivered { color: #3f6b45; }
    .delivery-state.pending { color: #806021; }
    .delivery-state.failed, .delivery-state.missing { color: #8b4444; }
    .turn-list { display: grid; gap: 10px; margin: 0; padding: 0; list-style: none; }
    .turn-list li { padding: 13px; border: 1px solid var(--line); border-radius: 9px; }
    .turn-heading { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
    .turn-list dl { display: grid; grid-template-columns: 74px minmax(0, 1fr); gap: 7px 10px; margin: 12px 0 0; font-size: 10px; }
    .turn-list dt { color: var(--muted); }
    .turn-list dd { margin: 0; overflow-wrap: anywhere; }
    .compact { padding: 18px; }
    @media (max-width: 1280px) { .chat-layout { grid-template-columns: 1fr 1fr; } .turns-card { grid-column: 1 / -1; } }
    @media (max-width: 820px) { .chat-layout { grid-template-columns: 1fr; } }
  `,
})
export class ChatPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly conversationId = signal<string | null>(null);
  readonly detail = signal<AdminConversationDetail | null>(null);
  readonly sending = signal(false);
  readonly live = signal(true);
  readonly error = signal('');
  readonly loadError = signal('');
  conversationKey = newOpaqueId('chat');
  trustedEmail = '';
  sourceLanguage = 'ru';
  draft = '';
  private loadGeneration = 0;

  /** Rows pair each message with the turn that folded it, or with nothing yet. */
  readonly transcript = computed<readonly TranscriptRow[]>(() => {
    const loaded = this.detail();
    if (!loaded) {
      return [];
    }
    const visibleMessages = loaded.messages.filter((message) =>
      messageIsDisplayable(message, loaded.runs),
    );
    const foldedInto = new Map<string, { number: number; size: number; last: boolean }>();
    const deliveryOfTurn = new Map<string, TurnDelivery>();
    const visibleMessageIds = new Set(visibleMessages.map((message) => message.message_id));
    const runsById = new Map(loaded.runs.map((run) => [run.run_id, run]));
    loaded.turns.forEach((turn, index) => {
      const run = turn.run_id === null ? undefined : runsById.get(turn.run_id);
      if (run?.turn_id === turn.turn_id) {
        deliveryOfTurn.set(turn.turn_id, {
          runId: run.run_id,
          outcome: run.delivery,
          showStoredText:
            run.delivery.status === 'delivered' &&
            run.delivery.message_id !== null &&
            !visibleMessageIds.has(run.delivery.message_id),
        });
      }
      turn.message_ids.forEach((messageId, position) => {
        foldedInto.set(messageId, {
          number: index + 1,
          size: turn.message_ids.length,
          // The answer belongs after the fragment that closed the turn, not
          // after each fragment: one turn is answered once.
          last: position === turn.message_ids.length - 1,
        });
      });
    });
    const turnOfMessage = new Map<string, string>();
    for (const turn of loaded.turns) {
      for (const messageId of turn.message_ids) {
        turnOfMessage.set(messageId, turn.turn_id);
      }
    }
    return visibleMessages.map((message) => {
      const fold = foldedInto.get(message.message_id);
      const turnId = turnOfMessage.get(message.message_id);
      return {
        messageId: message.message_id,
        sequence: message.sequence,
        direction: message.direction,
        text: message.text,
        createdAt: message.created_at,
        turnNumber: fold?.number ?? null,
        foldedWith: fold?.size ?? 0,
        delivery:
          fold?.last && turnId ? (deliveryOfTurn.get(turnId) ?? null) : null,
      };
    });
  });

  /** True only before launch; a named run with no record is a lost trace. */
  readonly waitingForLaunch = computed(() =>
    this.turns().some(
      (row) =>
        row.turn.run_id === null && row.run === null && !row.turn.dead_lettered,
    ),
  );

  readonly turns = computed<readonly TurnRow[]>(() => {
    const loaded = this.detail();
    if (!loaded) {
      return [];
    }
    const runsById = new Map(loaded.runs.map((run) => [run.run_id, run]));
    return loaded.turns.map((turn, index) => ({
      turn,
      number: index + 1,
      run:
        turn.run_id !== null && runsById.get(turn.run_id)?.turn_id === turn.turn_id
          ? (runsById.get(turn.run_id) ?? null)
          : null,
    }));
  });

  private readonly tenantReset = effect(() => {
    const tenantId = this.session.tenantId();
    if (tenantId !== this.loadedTenant) {
      // A conversation belongs to one tenant, so it cannot follow a tenant switch.
      this.loadedTenant = tenantId;
      this.loadGeneration += 1;
      this.conversationId.set(null);
      this.detail.set(null);
      this.error.set('');
      this.loadError.set('');
    }
  });

  private loadedTenant = '';

  constructor() {
    interval(POLL_INTERVAL_MS)
      .pipe(takeUntilDestroyed())
      .subscribe(() => {
        if (this.live()) {
          this.refresh();
        }
      });
  }

  send(): void {
    this.error.set('');
    const payload = this.validatedMessage();
    if (!payload) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    this.sending.set(true);
    this.api
      .sendIngressMessage(payload, this.trustedEmail.trim(), this.sourceLanguage.trim())
      .subscribe({
        next: (accepted) => {
          this.sending.set(false);
          if (this.session.tenantId() !== expectedTenant) {
            this.error.set('The tenant changed while the message was in flight.');
            return;
          }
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
    if (!conversationId || !this.session.configured()) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    const generation = ++this.loadGeneration;
    this.api.getConversation(conversationId).subscribe({
      next: (detail) => {
        if (generation !== this.loadGeneration) {
          return;
        }
        if (
          this.session.tenantId() !== expectedTenant ||
          detail.conversation.tenant_id !== expectedTenant
        ) {
          this.loadError.set('The API returned a conversation for another tenant.');
          return;
        }
        this.loadError.set('');
        this.detail.set(detail);
      },
      error: (error: unknown) => {
        if (generation !== this.loadGeneration) {
          return;
        }
        this.loadError.set(apiErrorMessage(error, 'Unable to load the conversation'));
      },
    });
  }

  toggleLive(): void {
    this.live.update((value) => !value);
  }

  startNew(): void {
    this.loadGeneration += 1;
    this.conversationId.set(null);
    this.detail.set(null);
    this.conversationKey = newOpaqueId('chat');
    this.draft = '';
    this.error.set('');
    this.loadError.set('');
  }

  private validatedMessage(): {
    source_event_id: string;
    conversation_key: string;
    message_text: string;
    idempotency_key: string;
  } | null {
    const email = this.trustedEmail.trim();
    const language = this.sourceLanguage.trim();
    const conversationKey = this.conversationKey.trim();
    const text = this.draft.trim();
    if (!this.session.configured()) {
      this.error.set('Configure the tenant and bearer token first.');
      return null;
    }
    if (!email.includes('@') || email.startsWith('@') || email.endsWith('@')) {
      this.error.set('Enter the trusted user email used by identity lookup.');
      return null;
    }
    if (!/^[a-z]{2}(?:-[A-Z]{2})?$/.test(language)) {
      this.error.set('Source language must use a code such as ru, en, pl, or de-DE.');
      return null;
    }
    if (!isIngressKey(conversationKey)) {
      this.error.set('The conversation key contains unsupported characters.');
      return null;
    }
    if (!text) {
      this.error.set('Write a message before sending it.');
      return null;
    }
    if (codePointLength(text) > 12_000) {
      this.error.set('A single message cannot exceed the 12,000-character ceiling.');
      return null;
    }
    // One fresh id serves both keys: this browser is the source, so the event it
    // reports and the request it makes are the same delivery.
    const eventId = newOpaqueId('event');
    return {
      source_event_id: eventId,
      conversation_key: conversationKey,
      message_text: text,
      idempotency_key: eventId,
    };
  }
}

function newOpaqueId(prefix: string): string {
  return `${prefix}-${globalThis.crypto.randomUUID()}`;
}

function isIngressKey(value: string): boolean {
  return /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$/.test(value);
}

function codePointLength(value: string): number {
  return Array.from(value).length;
}
