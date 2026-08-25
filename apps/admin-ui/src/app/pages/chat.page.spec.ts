import { provideRouter } from '@angular/router';
import { TestBed } from '@angular/core/testing';
import { Subject, of, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminConversationDetail,
  AdminRunInspection,
  AdminUser,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { ChatPage } from './chat.page';

const USER: AdminUser = {
  tenant_id: 'tenant-a', user_id: 'user-1', email: 'customer@example.test',
  country: 'PL', roles: ['vip'], turnover: '100', total_deposit: '20',
  is_active: true, revision: 1, created_at: '2026-08-17T12:00:00Z',
  updated_at: '2026-08-17T12:00:00Z',
};
const SEARCHED_USER: AdminUser = {
  ...USER,
  user_id: 'user-99',
  email: 'later.customer@example.test',
};

const DETAIL: AdminConversationDetail = {
  conversation: { tenant_id: 'tenant-a', conversation_id: 'conversation-1',
    user_id: 'user-1', user_email: 'customer@example.test', preferred_language: 'pl',
    revision: 2, last_message_sequence: 2, requires_operator: false,
    created_at: '2026-08-17T12:00:00Z', updated_at: '2026-08-17T12:00:04Z' },
  messages: [
    { message_id: 'message-1', sequence: 1, direction: 'inbound', text: 'Cześć',
      language: 'pl', created_at: '2026-08-17T12:00:00Z' },
    { message_id: 'message-2', sequence: 2, direction: 'outbound', text: 'Witaj!',
      language: 'pl', created_at: '2026-08-17T12:00:04Z' },
  ],
  turns: [{ turn_id: 'turn-1', message_ids: ['message-1'], close_reason: 'quiet_window',
    closed_at: '2026-08-17T12:00:02Z', run_id: 'run-1', dead_lettered: false }],
  runs: [{ run_id: 'run-1', turn_id: 'turn-1', status: 'executing',
    reason_code: 'verified_reply_enqueued', action: 'enqueued', response_text: 'Witaj!',
    delivery: { status: 'delivered', reason_code: 'store_reply_completed',
      child_run_id: 'run-1', receipt_id: 'receipt-1', message_id: 'message-2',
      message_sequence: 2, text: 'Witaj!', language: 'pl',
      delivered_at: '2026-08-17T12:00:04Z' },
    created_at: '2026-08-17T12:00:03Z' }],
  messages_has_more: false,
  turns_has_more: false,
  runs_has_more: false,
};

const INSPECTION: AdminRunInspection = {
  tenant_id: 'tenant-a', run_id: 'run-1', conversation_id: 'conversation-1',
  turn_id: 'turn-1', status: 'executing', reason_code: 'verified_reply_enqueued',
  created_at: '2026-08-17T12:00:03Z',
  audit: { disposition: 'enqueued', reason_code: 'verified_reply_enqueued', raw_input: 'Cześć',
    understanding: { outcome: 'succeeded', language: 'pl', semantic_status: 'complete',
      intents: [{ intent_id: 'greeting', confidence: 1, explicit_action_requested: false, missing_fields: [] }],
      model_calls_used: 1, usage: { input_tokens: 10, output_tokens: 3, total_tokens: 13,
        latency_ms: 20, cost_microunits: 1 }, failure_reason: null },
    reads: [], evidence: [], verification: { verifier_ref: { kind: 'verifier', definition_id: 'v', version: '1', fingerprint: 'a'.repeat(64) },
      aggregate_decision: 'approved', intent_results: [] }, authorization: null,
    response_text: 'Witaj!' },
  commands: [{ command_id: 'command-1', action: 'store_reply', status: 'completed',
    attempt_count: 1, idempotency_key: 'key-1', last_reason_code: null }],
  receipts: [{ receipt_id: 'receipt-1', command_id: 'command-1', status: 'completed',
    result_code: 'store_reply_completed', reconciliation_required: false,
    before_subject_revision: 1, after_subject_revision: 1,
    before_conversation_revision: 1, after_conversation_revision: 2 }],
};

describe('ChatPage', () => {
  const listUsers = vi.fn(() => of({ tenant_id: 'tenant-a', items: [USER], next_after_user_id: null }));
  const searchUsers = vi.fn(() => of({ tenant_id: 'tenant-a', items: [SEARCHED_USER], next_after_user_id: null }));
  const getUser = vi.fn(() => of(USER));
  const sendIngressMessage = vi.fn(() => of({ disposition: 'accepted' as const,
    receipt_id: 'ingress-receipt', message_id: 'message-1', conversation_id: 'conversation-1' }));
  const getConversation = vi.fn(() => of(DETAIL));
  const getRun = vi.fn(() => of(INSPECTION));
  const replaceUserProfile = vi.fn();
  const setUserActive = vi.fn();

  function ready(owner = false): ChatPage {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    session.setIngressBearerToken('ingress-token-value');
    if (owner) session.setAdminRole('owner');
    const fixture = TestBed.createComponent(ChatPage);
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.selectUser(USER);
    return page;
  }

  beforeEach(() => {
    listUsers.mockClear(); searchUsers.mockReset();
    searchUsers.mockImplementation(() => of({ tenant_id: 'tenant-a', items: [SEARCHED_USER], next_after_user_id: null }));
    getUser.mockClear(); sendIngressMessage.mockClear();
    getConversation.mockReset(); getConversation.mockImplementation(() => of(DETAIL));
    getRun.mockReset(); getRun.mockImplementation(() => of(INSPECTION));
    replaceUserProfile.mockReset(); setUserActive.mockReset();
    TestBed.configureTestingModule({
      imports: [ChatPage],
      providers: [provideRouter([]), { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
        { provide: AdminApiService, useValue: { listUsers, searchUsers, getUser, sendIngressMessage,
          getConversation, getRun, replaceUserProfile, setUserActive } }],
    });
  });

  it('loads tenant users and sends ingress identity only from the selected record', () => {
    const page = ready();
    page.draft = 'Cześć';
    page.send();
    expect(listUsers).toHaveBeenCalledWith(null, 25);
    expect(sendIngressMessage).toHaveBeenCalledWith(expect.objectContaining({ message_text: 'Cześć' }),
      'customer@example.test', 'pl');
    expect(page.conversationId()).toBe('conversation-1');
    expect(page.ingressTrace()[0]).toEqual(expect.objectContaining({
      disposition: 'accepted', receiptId: 'ingress-receipt', messageId: 'message-1',
    }));
  });

  it('searches the whole tenant by indexed email prefix without replacing selection', () => {
    const page = ready();

    page.userSearchChanged('LATER.CUSTOMER@');
    page.reloadUsers();

    expect(searchUsers).toHaveBeenCalledWith('later.customer@', 25);
    expect(page.visibleUsers()).toEqual([SEARCHED_USER]);
    expect(page.selectedUser()).toEqual(USER);

    page.userSearchChanged('');
    expect(page.visibleUsers()).toEqual([USER]);
  });

  it('rejects user search results outside the tenant or prefix', () => {
    searchUsers.mockReturnValueOnce(of({ tenant_id: 'tenant-a',
      items: [{ ...SEARCHED_USER, tenant_id: 'tenant-b' }], next_after_user_id: null }));
    const page = ready();

    page.userSearchChanged('later');
    page.reloadUsers();

    expect(page.visibleUsers()).toEqual([]);
    expect(page.userError()).toContain('outside this tenant or email prefix');
  });

  it('renders only exact receipt-backed outbound messages and stops terminal polling', () => {
    const page = ready();
    page.conversationId.set('conversation-1');
    page.refresh();
    expect(page.transcript().map((row) => row.messageId)).toEqual(['message-1', 'message-2']);
    expect(page.flowPending()).toBe(false);
    expect(page.live()).toBe(false);
    expect(page.inspection()?.run_id).toBe('run-1');
  });

  it('visibly warns when the live trace is a bounded partial view', () => {
    getConversation.mockReturnValueOnce(of({
      ...DETAIL,
      turns_has_more: true,
      runs_has_more: true,
    }));
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    session.setIngressBearerToken('ingress-token-value');
    const fixture = TestBed.createComponent(ChatPage);
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.selectUser(USER);
    page.conversationId.set('conversation-1');

    page.refresh();
    fixture.detectChanges();

    const warning = fixture.nativeElement.querySelector('.trace-truncation');
    expect(warning?.textContent).toContain('Trace truncated');
    expect(warning?.textContent).toContain('turns, runs');
    expect(warning?.getAttribute('role')).toBe('status');
  });

  it('keeps polling when a new inbound message has not been sealed into a turn', () => {
    const pending: AdminConversationDetail = {
      ...DETAIL,
      conversation: {
        ...DETAIL.conversation,
        revision: 3,
        last_message_sequence: 3,
        updated_at: '2026-08-17T12:00:06Z',
      },
      messages: [...DETAIL.messages, {
        message_id: 'message-3', sequence: 3, direction: 'inbound',
        text: 'Druga wiadomość', language: 'pl', created_at: '2026-08-17T12:00:06Z',
      }],
    };
    getConversation.mockReturnValueOnce(of(pending));
    const page = ready();
    page.conversationId.set('conversation-1');

    page.refresh();

    expect(page.flowPending()).toBe(true);
    expect(page.live()).toBe(true);
    expect(page.transcript().map((row) => row.messageId)).toContain('message-3');
  });

  it('coalesces overlapping refreshes and runs one queued refresh afterwards', async () => {
    const slow = new Subject<AdminConversationDetail>();
    getConversation.mockReturnValueOnce(slow).mockReturnValueOnce(of(DETAIL));
    const page = ready();
    page.conversationId.set('conversation-1');

    page.refresh();
    page.refresh();
    expect(getConversation).toHaveBeenCalledTimes(1);

    slow.next(DETAIL);
    slow.complete();
    await Promise.resolve();

    expect(getConversation).toHaveBeenCalledTimes(2);
  });

  it('refreshes the selected run inspection when delivery changes state', () => {
    const pending: AdminConversationDetail = {
      ...DETAIL,
      runs: [{ ...DETAIL.runs[0], delivery: {
        status: 'pending', reason_code: 'commit_fence_intact', child_run_id: null,
        receipt_id: null, message_id: null, message_sequence: null, text: null,
        language: null, delivered_at: null,
      } }],
    };
    getConversation.mockReturnValueOnce(of(pending)).mockReturnValueOnce(of(DETAIL));
    const page = ready();
    page.conversationId.set('conversation-1');

    page.refresh();
    page.refresh();

    expect(getRun).toHaveBeenCalledTimes(2);
    expect(page.flowPending()).toBe(false);
  });

  it('keeps an unproven outbound row hidden', () => {
    getConversation.mockReturnValueOnce(of({ ...DETAIL,
      messages: [...DETAIL.messages, { message_id: 'message-3', sequence: 3,
        direction: 'outbound' as const, text: 'unproven', language: 'pl',
        created_at: '2026-08-17T12:00:05Z' }] }));
    const page = ready();
    page.conversationId.set('conversation-1');
    page.refresh();
    expect(page.transcript().map((row) => row.messageId)).not.toContain('message-3');
  });

  it('locks another user while a conversation is active', () => {
    const page = ready();
    page.conversationId.set('conversation-1');
    page.selectUser({ ...USER, user_id: 'user-2', email: 'other@example.test' });
    expect(page.selectedUser()?.user_id).toBe('user-1');
    expect(page.userError()).toContain('new conversation');
  });

  it('updates an owner profile only with exact completed CAS receipt', () => {
    const updated = { ...USER, country: 'DE', turnover: '150', revision: 2,
      updated_at: '2026-08-17T12:05:00Z' };
    const page = ready(true);
    page.profileForm.country = 'DE';
    page.profileForm.turnover = '150';
    // Echo the generated key into the fake receipt.
    replaceUserProfile.mockImplementationOnce((_id, _payload, key) => of({
      receipt: { schema_version: '1.0', receipt_id: 'receipt-user-1', tenant_id: 'tenant-a',
        command_ref: { schema_version: '1.0', artifact_id: 'command-user-1',
          artifact_kind: 'admin_config_command', tenant_id: 'tenant-a', fingerprint: 'a'.repeat(64) },
        target: { schema_version: '1.0', tenant_id: 'tenant-a', resource_kind: 'user', resource_id: 'user-1' },
        operation: 'replace_profile', idempotency_key: key, status: 'completed',
        before_revision: 1, after_revision: 2, result_fingerprint: 'b'.repeat(64),
        result_code: 'admin_user_replace_profile_completed', completed_at: '2026-08-17T12:05:00Z' },
      user: updated,
    }));
    page.saveProfile();
    expect(replaceUserProfile).toHaveBeenCalledWith('user-1', expect.objectContaining({
      country: 'DE', turnover: '150', expected_revision: 1,
    }), expect.stringMatching(/^user-profile-/));
    expect(page.selectedUser()?.revision).toBe(2);
    expect(page.profileMessage()).toContain('revision 2');
  });

  it('rejects a completed profile receipt whose returned state differs from the request', () => {
    const page = ready(true);
    page.profileForm.country = 'DE';
    replaceUserProfile.mockImplementationOnce((_id, _payload, key) => of({
      receipt: { schema_version: '1.0', receipt_id: 'receipt-user-2', tenant_id: 'tenant-a',
        command_ref: { schema_version: '1.0', artifact_id: 'command-user-2',
          artifact_kind: 'admin_config_command', tenant_id: 'tenant-a', fingerprint: 'a'.repeat(64) },
        target: { schema_version: '1.0', tenant_id: 'tenant-a', resource_kind: 'user', resource_id: 'user-1' },
        operation: 'replace_profile', idempotency_key: key, status: 'completed',
        before_revision: 1, after_revision: 2, result_fingerprint: 'b'.repeat(64),
        result_code: 'admin_user_replace_profile_completed', completed_at: '2026-08-17T12:05:00Z' },
      user: { ...USER, country: 'FR', revision: 2 },
    }));

    page.saveProfile();

    expect(page.selectedUser()).toEqual(USER);
    expect(page.profileError()).toContain('exact completed');
  });

  it('refuses inactive users and cross-tenant conversation responses', () => {
    const page = ready();
    page.selectUser({ ...USER, is_active: false });
    page.draft = 'Cześć';
    page.send();
    expect(sendIngressMessage).not.toHaveBeenCalled();
    expect(page.error()).toContain('Activate');

    page.selectUser(USER);
    page.conversationId.set('conversation-1');
    getConversation.mockReturnValueOnce(of({ ...DETAIL,
      conversation: { ...DETAIL.conversation, tenant_id: 'tenant-b' } }));
    page.refresh();
    expect(page.detail()).toBeNull();
    expect(page.loadError()).toContain('outside the requested tenant or ID');
  });

  it('rejects a same-tenant conversation returned for a different ID', () => {
    const page = ready();
    page.conversationId.set('conversation-1');
    getConversation.mockReturnValueOnce(of({ ...DETAIL,
      conversation: { ...DETAIL.conversation, conversation_id: 'conversation-other' } }));

    page.refresh();

    expect(page.detail()).toBeNull();
    expect(page.loadError()).toContain('outside the requested tenant or ID');
  });

  it('surfaces ingress and trace failures without optimistic delivery', () => {
    sendIngressMessage.mockReturnValueOnce(throwError(() => new Error('boom')));
    const page = ready();
    page.draft = 'Cześć';
    page.send();
    expect(page.conversationId()).toBeNull();
    expect(page.error()).not.toBe('');

    getRun.mockReturnValueOnce(throwError(() => new Error('trace unavailable')));
    page.inspectRun('run-1');
    expect(page.inspection()).toBeNull();
    expect(page.traceError()).not.toBe('');
  });
});
