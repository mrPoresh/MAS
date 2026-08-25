import { provideRouter } from '@angular/router';
import { TestBed } from '@angular/core/testing';
import { of, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminConversationDetail,
  AdminConversationListQuery,
  AdminConversationPage,
  AdminConversationSummary,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { ConversationsPage } from './conversations.page';

const SUMMARY: AdminConversationSummary = {
  tenant_id: 'tenant-a', conversation_id: 'conversation-1', user_id: 'user-1',
  user_email: 'customer@example.test', preferred_language: 'pl', revision: 4,
  last_message_sequence: 2, requires_operator: true,
  created_at: '2026-08-17T12:00:00Z', updated_at: '2026-08-17T12:05:00Z',
};

const PAGE: AdminConversationPage = {
  tenant_id: 'tenant-a', items: [SUMMARY], sort_by: 'updated_at',
  sort_direction: 'desc', next_cursor: null,
};

const DETAIL: AdminConversationDetail = {
  conversation: SUMMARY,
  messages: [{ message_id: 'message-1', sequence: 1, direction: 'inbound',
    text: 'potrzebuję operatora', language: 'pl', created_at: '2026-08-17T12:00:00Z' }],
  turns: [{ turn_id: 'turn-1', message_ids: ['message-1'], close_reason: 'quiet_window',
    closed_at: '2026-08-17T12:00:03Z', run_id: 'run-1', dead_lettered: false }],
  runs: [{ run_id: 'run-1', turn_id: 'turn-1', status: 'verified',
    reason_code: 'read_only_run_completed', action: null, response_text: 'Odpowiedź.',
    delivery: { status: 'missing', reason_code: 'receipt_backed_delivery_not_requested',
      child_run_id: null, receipt_id: null, message_id: null, message_sequence: null,
      text: null, language: null, delivered_at: null },
    created_at: '2026-08-17T12:01:00Z' }],
  messages_has_more: false,
  turns_has_more: false,
  runs_has_more: false,
};

describe('ConversationsPage', () => {
  const listConversations = vi.fn((_query: AdminConversationListQuery) => of(PAGE));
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
    listConversations.mockReset();
    listConversations.mockImplementation((_query: AdminConversationListQuery) => of(PAGE));
    getConversation.mockReset();
    getConversation.mockImplementation((_id: string) => of(DETAIL));
    TestBed.configureTestingModule({
      imports: [ConversationsPage],
      providers: [provideRouter([]), { provide: AdminApiService, useValue: { listConversations, getConversation } },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() }],
    });
  });

  it('loads the default latest-first tenant query', () => {
    const page = configured();
    expect(listConversations).toHaveBeenCalledWith({ cursor: null, limit: 25,
      email: undefined, userId: undefined, conversationId: undefined,
      preferredLanguage: undefined, requiresOperator: undefined,
      sortBy: 'updated_at', sortDirection: 'desc' });
    expect(page.conversations()).toEqual([SUMMARY]);
  });

  it('applies exact identity filters and resets the cursor/selection', () => {
    const page = configured();
    page.select(SUMMARY);
    page.filters.email = 'customer@example.test';
    page.filters.language = 'pl';
    page.filters.operator = 'required';
    page.filters.order = 'oldest';
    page.applyFilters();

    expect(listConversations).toHaveBeenLastCalledWith(expect.objectContaining({
      cursor: null, email: 'customer@example.test', preferredLanguage: 'pl',
      requiresOperator: true, sortBy: 'updated_at', sortDirection: 'asc',
    }));
    expect(page.selectedId()).toBeNull();
    expect(page.filtersApplied()).toBe(true);
  });

  it('preserves the applied query when loading a server cursor', () => {
    listConversations
      .mockReturnValueOnce(of({ ...PAGE, next_cursor: 'opaque-cursor' }))
      .mockReturnValueOnce(of({ ...PAGE, items: [], next_cursor: null }));
    const page = configured();
    page.loadNextPage();
    expect(listConversations).toHaveBeenLastCalledWith(expect.objectContaining({
      cursor: 'opaque-cursor', sortBy: 'updated_at', sortDirection: 'desc',
    }));
  });

  it('loads a selected transcript and hides unproven outbound rows', () => {
    getConversation.mockReturnValueOnce(of({ ...DETAIL, messages: [...DETAIL.messages, {
      message_id: 'unproven', sequence: 2, direction: 'outbound' as const,
      text: 'not delivered', language: 'pl', created_at: '2026-08-17T12:00:05Z',
    }] }));
    const page = configured();
    page.select(SUMMARY);
    expect(page.detail()?.runs[0].run_id).toBe('run-1');
    expect(page.visibleMessages().map((message) => message.message_id)).not.toContain('unproven');
  });

  it('visibly warns when any bounded trace section is truncated', () => {
    getConversation.mockReturnValueOnce(of({
      ...DETAIL,
      messages_has_more: true,
      runs_has_more: true,
    }));
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(ConversationsPage);
    fixture.detectChanges();

    fixture.componentInstance.select(SUMMARY);
    fixture.detectChanges();

    const warning = fixture.nativeElement.querySelector('.trace-truncation');
    expect(warning?.textContent).toContain('Trace truncated');
    expect(warning?.textContent).toContain('messages, runs');
    expect(warning?.textContent).toContain('50-item');
  });

  it('rejects invalid filters before issuing a request', () => {
    const page = configured();
    listConversations.mockClear();
    page.filters.email = 'not-an-email';
    page.applyFilters();
    expect(listConversations).not.toHaveBeenCalled();
    expect(page.filterError()).toContain('complete email');
  });

  it('refuses cross-tenant detail and surfaces storage failures', () => {
    getConversation.mockReturnValueOnce(of({ ...DETAIL,
      conversation: { ...SUMMARY, tenant_id: 'tenant-b' } }));
    const page = configured();
    page.select(SUMMARY);
    expect(page.detail()).toBeNull();
    expect(page.detailError()).toContain('outside the requested tenant or ID');

    getConversation.mockReturnValueOnce(throwError(() => new Error('boom')));
    page.select(SUMMARY);
    expect(page.detailError()).not.toBe('');
  });

  it('refuses a same-tenant detail returned for another conversation ID', () => {
    getConversation.mockReturnValueOnce(of({ ...DETAIL,
      conversation: { ...SUMMARY, conversation_id: 'conversation-other' } }));
    const page = configured();

    page.select(SUMMARY);

    expect(page.detail()).toBeNull();
    expect(page.detailError()).toContain('outside the requested tenant or ID');
  });
});
