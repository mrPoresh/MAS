import { provideRouter } from '@angular/router';
import { TestBed } from '@angular/core/testing';
import { of, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminConversationDetail,
  AdminConversationPage,
  AdminConversationSummary,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { ConversationsPage } from './conversations.page';

const SUMMARY: AdminConversationSummary = {
  tenant_id: 'tenant-a',
  conversation_id: 'conversation-1',
  user_id: 'user-1',
  preferred_language: 'ru',
  revision: 4,
  last_message_sequence: 2,
  requires_operator: true,
  created_at: '2026-08-17T12:00:00Z',
  updated_at: '2026-08-17T12:05:00Z',
};

const PAGE: AdminConversationPage = {
  tenant_id: 'tenant-a',
  items: [SUMMARY],
  next_after_conversation_id: null,
};

const DETAIL: AdminConversationDetail = {
  conversation: SUMMARY,
  messages: [
    {
      message_id: 'message-1',
      sequence: 1,
      direction: 'inbound',
      text: 'нужен оператор',
      language: 'ru',
      created_at: '2026-08-17T12:00:00Z',
    },
  ],
  turns: [
    {
      turn_id: 'turn-1',
      message_ids: ['message-1'],
      close_reason: 'quiet_window',
      closed_at: '2026-08-17T12:00:03Z',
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
      delivery: {
        status: 'missing',
        reason_code: 'receipt_backed_delivery_not_requested',
        child_run_id: null,
        receipt_id: null,
        message_id: null,
        message_sequence: null,
        text: null,
        language: null,
        delivered_at: null,
      },
      created_at: '2026-08-17T12:01:00Z',
    },
  ],
};

describe('ConversationsPage', () => {
  const listConversations = vi.fn((_cursor: string | null) => of(PAGE));
  const getConversation = vi.fn((_id: string) => of(DETAIL));

  function configured(): ConversationsPage {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(ConversationsPage);
    fixture.detectChanges();
    return fixture.componentInstance;
  }

  beforeEach(() => {
    listConversations.mockClear();
    getConversation.mockClear();
    TestBed.configureTestingModule({
      imports: [ConversationsPage],
      providers: [
        provideRouter([]),
        { provide: AdminApiService, useValue: { listConversations, getConversation } },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('loads the exact tenant page on first render', () => {
    const page = configured();

    expect(listConversations).toHaveBeenCalledWith(null);
    expect(page.conversations()).toEqual([SUMMARY]);
  });

  it('loads a transcript and its runs when a conversation is selected', () => {
    const page = configured();

    page.select(SUMMARY);

    expect(getConversation).toHaveBeenCalledWith('conversation-1');
    expect(page.detail()?.messages.length).toBe(1);
    expect(page.detail()?.runs[0].run_id).toBe('run-1');
    expect(page.selectedId()).toBe('conversation-1');
  });

  it('does not expose an outbound row without exact delivered proof', () => {
    const unprovenOutbound = {
      message_id: 'message-unproven',
      sequence: 2,
      direction: 'outbound' as const,
      text: 'Receipt не завершён.',
      language: 'ru',
      created_at: '2026-08-17T12:00:05Z',
    };
    getConversation.mockReturnValueOnce(
      of({
        ...DETAIL,
        messages: [...DETAIL.messages, unprovenOutbound],
      } satisfies AdminConversationDetail),
    );
    const page = configured();

    page.select(SUMMARY);

    expect(page.visibleMessages().map((message) => message.message_id)).not.toContain(
      unprovenOutbound.message_id,
    );
    expect(page.visibleMessages().map((message) => message.text)).not.toContain(
      unprovenOutbound.text,
    );
  });

  it('refuses a detail that belongs to another tenant', () => {
    getConversation.mockReturnValueOnce(
      of({
        ...DETAIL,
        conversation: { ...SUMMARY, tenant_id: 'tenant-b' },
      }),
    );
    const page = configured();

    page.select(SUMMARY);

    expect(page.detail()).toBeNull();
    expect(page.detailError()).toContain('another tenant');
  });

  it('surfaces a failed detail load without clearing the list', () => {
    getConversation.mockReturnValueOnce(throwError(() => new Error('boom')));
    const page = configured();

    page.select(SUMMARY);

    expect(page.detail()).toBeNull();
    expect(page.detailError()).not.toBe('');
    expect(page.conversations()).toEqual([SUMMARY]);
  });

  it('does not call the API without a configured session', () => {
    const fixture = TestBed.createComponent(ConversationsPage);
    fixture.detectChanges();

    expect(listConversations).not.toHaveBeenCalled();
  });
});
