import { provideRouter } from '@angular/router';
import { TestBed } from '@angular/core/testing';
import { of, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminConversationDetail,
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
      created_at: '2026-08-18T12:00:04Z',
    },
  ],
};

describe('ChatPage', () => {
  const sendIngressMessage = vi.fn(
    (_payload: IngressMessageRequest, _email: string, _language: string) => of(ACCEPTED),
  );
  const getConversation = vi.fn((_id: string) => of(FOLDED));

  function ready(): ChatPage {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(ChatPage);
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.trustedEmail = 'shared@example.test';
    page.sourceLanguage = 'ru';
    return page;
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

  it('attaches the composed answer to the fragment that closed the turn', () => {
    const page = ready();
    page.draft = 'Когда моя выплата';
    page.send();

    const rows = page.transcript();
    // One turn is answered once, after the fragment that closed it.
    expect(rows[0].answer).toBeNull();
    expect(rows[1].answer?.text).toBe('Статус последней выплаты: отменена.');
    expect(rows[1].answer?.runId).toBe('run-1');
  });

  it('shows no answer for a turn whose run composed none', () => {
    getConversation.mockReturnValueOnce(
      of({
        ...FOLDED,
        runs: [{ ...FOLDED.runs[0], response_text: null }],
      } satisfies AdminConversationDetail),
    );
    const page = ready();
    page.draft = 'Привет';
    page.send();

    expect(page.transcript().every((row) => row.answer === null)).toBe(true);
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
