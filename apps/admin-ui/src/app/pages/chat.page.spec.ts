import { provideRouter } from '@angular/router';
import { TestBed } from '@angular/core/testing';
import { of, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminConversationDetail,
  AdminReplyDeliveryStatus,
  AdminReplyDeliverySummary,
  IngressMessageRequest,
  IngressMessageResponse,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { ChatPage } from './chat.page';

const ACCEPTED: IngressMessageResponse = {
  disposition: 'accepted',
  receipt_id: 'receipt-1',
  message_id: 'message-1',
  conversation_id: 'conversation-1',
};

const CONVERSATION = {
  tenant_id: 'tenant-a',
  conversation_id: 'conversation-1',
  user_id: 'user-1',
  preferred_language: 'ru',
  revision: 4,
  last_message_sequence: 2,
  requires_operator: false,
  created_at: '2026-08-18T12:00:00Z',
  updated_at: '2026-08-18T12:00:05Z',
};

function message(sequence: number, text: string) {
  return {
    message_id: `message-${sequence}`,
    sequence,
    direction: 'inbound' as const,
    text,
    language: 'ru',
    created_at: '2026-08-18T12:00:00Z',
  };
}

function delivery(
  status: AdminReplyDeliveryStatus,
  overrides: Partial<AdminReplyDeliverySummary> = {},
): AdminReplyDeliverySummary {
  return {
    status,
    reason_code: `${status}_reason`,
    child_run_id: null,
    receipt_id: null,
    message_id: null,
    message_sequence: null,
    text: null,
    language: null,
    delivered_at: null,
    ...overrides,
  };
}

const FOLDED: AdminConversationDetail = {
  conversation: CONVERSATION,
  messages: [message(1, 'Когда моя выплата'), message(2, 'и могу ли я получить бонус?')],
  turns: [
    {
      turn_id: 'turn-1',
      message_ids: ['message-1', 'message-2'],
      close_reason: 'quiet_window',
      closed_at: '2026-08-18T12:00:03Z',
      run_id: 'run-1',
      dead_lettered: false,
    },
  ],
  runs: [
    {
      run_id: 'run-1',
      turn_id: 'turn-1',
      status: 'verified',
      reason_code: 'read_only_run_completed',
      action: null,
      response_text: 'Статус последней выплаты: отменена.',
      delivery: delivery('missing', {
        reason_code: 'receipt_backed_delivery_not_requested',
      }),
      created_at: '2026-08-18T12:00:04Z',
    },
  ],
};

describe('ChatPage', () => {
  const sendIngressMessage = vi.fn(
    (_payload: IngressMessageRequest, _email: string, _language: string) => of(ACCEPTED),
  );
  const getConversation = vi.fn((_id: string) => of(FOLDED));

  function readyFixture() {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(ChatPage);
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.trustedEmail = 'shared@example.test';
    page.sourceLanguage = 'ru';
    return fixture;
  }

  function ready(): ChatPage {
    return readyFixture().componentInstance;
  }

  beforeEach(() => {
    sendIngressMessage.mockClear();
    getConversation.mockClear();
    TestBed.configureTestingModule({
      imports: [ChatPage],
      providers: [
        provideRouter([]),
        { provide: AdminApiService, useValue: { sendIngressMessage, getConversation } },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('sends the trusted headers apart from the message body', () => {
    const page = ready();
    page.draft = 'Когда моя выплата';

    page.send();

    const [payload, email, language] = sendIngressMessage.mock.calls[0];
    expect(payload.conversation_key).toBe(page.conversationKey);
    expect(payload.message_text).toBe('Когда моя выплата');
    expect(payload.source_event_id).toBe(payload.idempotency_key);
    expect(email).toBe('shared@example.test');
    expect(language).toBe('ru');
  });

  it('opens the conversation the API named and clears the draft', () => {
    const page = ready();
    page.draft = 'Когда моя выплата';

    page.send();

    expect(page.conversationId()).toBe('conversation-1');
    expect(page.draft).toBe('');
    expect(getConversation).toHaveBeenCalledWith('conversation-1');
  });

  it('mints a new event id for every message', () => {
    const page = ready();
    page.draft = 'первое';
    page.send();
    page.draft = 'второе';
    page.send();

    const first = sendIngressMessage.mock.calls[0][0];
    const second = sendIngressMessage.mock.calls[1][0];
    expect(first.source_event_id).not.toBe(second.source_event_id);
    // The thread is the same one, which is what lets the two fold together.
    expect(first.conversation_key).toBe(second.conversation_key);
  });

  it('shows two messages folded into one turn', () => {
    const page = ready();
    page.draft = 'Когда моя выплата';
    page.send();

    const rows = page.transcript();
    expect(rows.map((row) => row.turnNumber)).toEqual([1, 1]);
    expect(rows.map((row) => row.foldedWith)).toEqual([2, 2]);
    expect(page.turns()).toHaveLength(1);
    expect(page.turns()[0].run?.run_id).toBe('run-1');
  });

  it('attaches the durable delivery outcome to the fragment that closed the turn', () => {
    const page = ready();
    page.draft = 'Когда моя выплата';
    page.send();

    const rows = page.transcript();
    // One outcome belongs after the fragment that closed the turn, not after each fragment.
    expect(rows[0].delivery).toBeNull();
    expect(rows[1].delivery?.outcome.status).toBe('missing');
    expect(rows[1].delivery?.runId).toBe('run-1');
  });

  it('never upgrades composed text into a delivered outcome', () => {
    const unprovenOutbound = {
      message_id: 'message-unproven',
      sequence: 3,
      direction: 'outbound' as const,
      text: 'Этот текст уже записан, но receipt ещё не подтверждён.',
      language: 'ru',
      created_at: '2026-08-18T12:00:05Z',
    };
    getConversation.mockReturnValueOnce(
      of({
        ...FOLDED,
        messages: [...FOLDED.messages, unprovenOutbound],
        runs: [
          {
            ...FOLDED.runs[0],
            response_text: 'Этот текст сам по себе ничего не доказывает.',
            delivery: delivery('pending', { child_run_id: 'delivery-run-1' }),
          },
        ],
      } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    expect(page.transcript()[1].delivery?.outcome.status).toBe('pending');
    expect(page.transcript()[1].delivery?.outcome.text).toBeNull();
    expect(page.transcript().map((row) => row.messageId)).not.toContain(
      unprovenOutbound.message_id,
    );
    expect(page.transcript().map((row) => row.text)).not.toContain(unprovenOutbound.text);
  });

  it('rejects raw outbound content that contradicts delivered proof', () => {
    const tamperedReply = {
      message_id: 'message-reply-1',
      sequence: 3,
      direction: 'outbound' as const,
      text: 'Подменённый raw текст.',
      language: 'ru',
      created_at: '2026-08-18T12:00:06Z',
    };
    getConversation.mockReturnValueOnce(
      of({
        ...FOLDED,
        messages: [...FOLDED.messages, tamperedReply],
        runs: [
          {
            ...FOLDED.runs[0],
            delivery: delivery('delivered', {
              reason_code: 'reply_stored',
              child_run_id: 'delivery-run-1',
              receipt_id: 'delivery-receipt-1',
              message_id: tamperedReply.message_id,
              message_sequence: tamperedReply.sequence,
              text: 'Доказанный receipt текст.',
              language: tamperedReply.language,
              delivered_at: tamperedReply.created_at,
            }),
          },
        ],
      } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    const rows = page.transcript();
    expect(rows.map((row) => row.text)).not.toContain(tamperedReply.text);
    expect(rows[1].delivery?.showStoredText).toBe(true);
    expect(rows[1].delivery?.outcome.text).toBe('Доказанный receipt текст.');
  });

  it('shows delivered only from the typed receipt-backed stored message outcome', () => {
    const storedReply = {
      message_id: 'message-reply-1',
      sequence: 3,
      direction: 'outbound' as const,
      text: 'Заявка зарегистрирована.',
      language: 'ru',
      created_at: '2026-08-18T12:00:06Z',
    };
    getConversation.mockReturnValueOnce(
      of({
        ...FOLDED,
        messages: [...FOLDED.messages, storedReply],
        runs: [
          {
            ...FOLDED.runs[0],
            delivery: delivery('delivered', {
              reason_code: 'reply_stored',
              child_run_id: 'delivery-run-1',
              receipt_id: 'delivery-receipt-1',
              message_id: storedReply.message_id,
              message_sequence: storedReply.sequence,
              text: storedReply.text,
              language: storedReply.language,
              delivered_at: storedReply.created_at,
            }),
          },
        ],
      } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    const rows = page.transcript();
    expect(rows[1].delivery?.outcome.status).toBe('delivered');
    expect(rows[1].delivery?.outcome.receipt_id).toBe('delivery-receipt-1');
    expect(rows[1].delivery?.showStoredText).toBe(false);
    expect(rows[2].text).toBe('Заявка зарегистрирована.');
  });

  it('keeps a failed delivery content-free', () => {
    getConversation.mockReturnValueOnce(
      of({
        ...FOLDED,
        runs: [
          {
            ...FOLDED.runs[0],
            delivery: delivery('failed', {
              child_run_id: 'delivery-run-1',
              receipt_id: 'delivery-receipt-1',
            }),
          },
        ],
      } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    const outcome = page.transcript()[1].delivery?.outcome;
    expect(outcome?.status).toBe('failed');
    expect(outcome?.message_id).toBeNull();
    expect(outcome?.text).toBeNull();
  });

  it('marks a message the assembler has not sealed yet', () => {
    getConversation.mockReturnValueOnce(
      of({ ...FOLDED, turns: [], runs: [] } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    expect(page.transcript().every((row) => row.turnNumber === null)).toBe(true);
    expect(page.turns()).toHaveLength(0);
  });

  it('reports a sealed turn that never became a run', () => {
    getConversation.mockReturnValueOnce(
      of({
        ...FOLDED,
        turns: [
          {
            turn_id: 'turn-1',
            message_ids: ['message-1'],
            close_reason: 'quiet_window' as const,
            closed_at: '2026-08-18T12:00:03Z',
            run_id: null,
            dead_lettered: true,
          },
        ],
        runs: [],
      } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    expect(page.turns()[0].run).toBeNull();
    expect(page.turns()[0].turn.dead_lettered).toBe(true);
  });

  it('flags a turn that no launch worker ever claimed', () => {
    getConversation.mockReturnValueOnce(
      of({
        ...FOLDED,
        turns: [{ ...FOLDED.turns[0], run_id: null }],
        runs: [],
      } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    expect(page.waitingForLaunch()).toBe(true);
  });

  it('links a named run whose durable record was lost instead of calling it unlaunched', () => {
    getConversation.mockReturnValueOnce(
      of({ ...FOLDED, runs: [] } satisfies AdminConversationDetail),
    );
    const fixture = readyFixture();
    const page = fixture.componentInstance;
    page.draft = 'Привет';
    page.send();
    fixture.detectChanges();

    expect(page.turns()[0].turn.run_id).toBe('run-1');
    expect(page.turns()[0].run).toBeNull();
    expect(page.waitingForLaunch()).toBe(false);
    expect(fixture.nativeElement.textContent).toContain('run record is missing');
    expect(
      fixture.nativeElement.querySelector('a[href="/runs/run-1"]'),
    ).not.toBeNull();
  });

  it('does not flag a turn that already has its run', () => {
    const page = ready();
    page.draft = 'Привет';
    page.send();

    expect(page.waitingForLaunch()).toBe(false);
  });

  it('refuses a conversation that belongs to another tenant', () => {
    getConversation.mockReturnValueOnce(
      of({
        ...FOLDED,
        conversation: { ...CONVERSATION, tenant_id: 'tenant-b' },
      } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    expect(page.detail()).toBeNull();
    expect(page.loadError()).toContain('another tenant');
  });

  it('refuses a message that never leaves the browser', () => {
    const page = ready();
    page.draft = '   ';

    page.send();

    expect(sendIngressMessage).not.toHaveBeenCalled();
    expect(page.error()).toContain('Write a message');
  });

  it('surfaces a rejected message without opening a conversation', () => {
    sendIngressMessage.mockReturnValueOnce(throwError(() => new Error('boom')));
    const page = ready();
    page.draft = 'Привет';

    page.send();

    expect(page.conversationId()).toBeNull();
    expect(page.error()).not.toBe('');
  });

  it('does not poll before a conversation exists', () => {
    const page = ready();

    page.refresh();

    expect(getConversation).not.toHaveBeenCalled();
  });

  it('drops the conversation when the tenant changes', () => {
    const page = ready();
    page.draft = 'Привет';
    page.send();
    expect(page.conversationId()).toBe('conversation-1');

    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    TestBed.flushEffects();

    expect(page.conversationId()).toBeNull();
    expect(page.detail()).toBeNull();
  });
});
