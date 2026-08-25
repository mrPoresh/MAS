import { DatePipe } from '@angular/common';
import { Component, computed, effect, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { RouterLink } from '@angular/router';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import {
  AdminConversationDetail,
  AdminConversationListQuery,
  AdminConversationSortField,
  AdminConversationSummary,
  AdminSortDirection,
} from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';
import { conversationTraceTruncationNotice } from '../core/conversation-truncation';
import { messageIsDisplayable } from '../core/delivery-proof';

type OperatorFilter = 'any' | 'required' | 'not-required';
type ConversationOrder = 'latest' | 'oldest' | 'id-asc' | 'id-desc';

interface ConversationFilters {
  email: string;
  userId: string;
  conversationId: string;
  language: string;
  operator: OperatorFilter;
  order: ConversationOrder;
}

const EMPTY_FILTERS = (): ConversationFilters => ({
  email: '', userId: '', conversationId: '', language: '', operator: 'any', order: 'latest',
});

@Component({
  selector: 'mas-conversations-page',
  standalone: true,
  imports: [DatePipe, FormsModule, RouterLink],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Durable history</p>
        <h1>Conversations</h1>
        <p class="subtitle">
          Find a tenant conversation by its trusted identity and inspect the exact
          messages, turns and receipt-backed outcomes stored by the platform.
        </p>
      </div>
      <button class="btn" type="button" (click)="loadFirstPage()" [disabled]="loading()">
        Reload results
      </button>
    </header>

    @if (!session.configured()) {
      <p class="notice" role="status">
        Configure a tenant and bearer token on the Environment page before using admin routes.
      </p>
    }

    <section class="card filters" aria-labelledby="conversation-filters-heading">
      <div class="card-header">
        <div>
          <h2 id="conversation-filters-heading">Search and order</h2>
          <small class="muted">Email matching is exact and normalized; sorting is server-side.</small>
        </div>
        @if (filtersApplied()) { <span class="pill good">filtered</span> }
      </div>
      <form class="filter-grid" (ngSubmit)="applyFilters()">
        <label for="conversation-email">User email
          <input id="conversation-email" name="email" type="email" autocomplete="off"
            [(ngModel)]="filters.email" placeholder="customer@example.com" />
        </label>
        <label for="conversation-user-id">User ID
          <input id="conversation-user-id" name="userId" autocomplete="off"
            [(ngModel)]="filters.userId" placeholder="user-…" />
        </label>
        <label for="conversation-id">Conversation ID
          <input id="conversation-id" name="conversationId" autocomplete="off"
            [(ngModel)]="filters.conversationId" placeholder="conversation-…" />
        </label>
        <label for="conversation-language">Language
          <input id="conversation-language" name="language" [(ngModel)]="filters.language" placeholder="pl" />
        </label>
        <label for="conversation-operator">Operator state
          <select id="conversation-operator" name="operator" [(ngModel)]="filters.operator">
            <option value="any">Any</option>
            <option value="required">Operator required</option>
            <option value="not-required">No operator required</option>
          </select>
        </label>
        <label for="conversation-order">Order
          <select id="conversation-order" name="order" [(ngModel)]="filters.order">
            <option value="latest">Recently updated</option>
            <option value="oldest">Oldest updated</option>
            <option value="id-asc">Conversation ID A–Z</option>
            <option value="id-desc">Conversation ID Z–A</option>
          </select>
        </label>
        <div class="filter-actions">
          <button class="btn primary" type="submit" [disabled]="loading()">Apply</button>
          <button class="btn ghost" type="button" (click)="clearFilters()" [disabled]="loading()">Clear</button>
        </div>
      </form>
      @if (filterError()) { <p class="error" role="alert">{{ filterError() }}</p> }
    </section>

    <div class="grid conversations-layout">
      <section class="card" aria-labelledby="conversation-list-heading" aria-live="polite">
        <div class="card-header">
          <div>
            <h2 id="conversation-list-heading">Results</h2>
            <small class="muted mono">{{ session.tenantId() || 'no tenant' }}</small>
          </div>
          <span class="pill">{{ conversations().length }} loaded</span>
        </div>
        @if (loading() && !conversations().length) {
          <div class="empty">Loading conversations…</div>
        } @else if (!conversations().length) {
          <div class="empty">No conversations match this tenant-scoped query.</div>
        } @else {
          <ul class="conversation-list">
            @for (item of conversations(); track item.conversation_id) {
              <li>
                <button class="conversation" type="button"
                  [class.active]="item.conversation_id === selectedId()" (click)="select(item)">
                  <span class="identity">
                    <strong>{{ item.user_email }}</strong>
                    @if (item.requires_operator) { <span class="pill bad">operator</span> }
                  </span>
                  <span class="mono id">{{ item.conversation_id }}</span>
                  <span class="meta">
                    {{ item.preferred_language }} · {{ item.last_message_sequence }} messages ·
                    updated {{ item.updated_at | date: 'short' }}
                  </span>
                </button>
              </li>
            }
          </ul>
          @if (nextCursor()) {
            <button class="btn load-more" type="button" (click)="loadNextPage()" [disabled]="loading()">
              {{ loading() ? 'Loading…' : 'Load next page' }}
            </button>
          }
        }
        @if (listError()) { <p class="error" role="alert">{{ listError() }}</p> }
      </section>

      <section class="card" aria-labelledby="conversation-detail-heading" aria-live="polite">
        <div class="card-header">
          <div>
            <h2 id="conversation-detail-heading">Transcript and runs</h2>
            @if (detail(); as loaded) { <small class="muted">{{ loaded.conversation.user_email }}</small> }
          </div>
          @if (detail(); as loaded) {
            <div class="detail-actions">
              <span class="pill">{{ loaded.runs.length }} runs</span>
              <a class="btn ghost" [routerLink]="['/chat']"
                [queryParams]="{ userId: loaded.conversation.user_id, conversationId: loaded.conversation.conversation_id }">
                Open in chat
              </a>
            </div>
          }
        </div>
        @if (!detail()) {
          <div class="empty">Select a conversation to see its durable trace.</div>
        } @else {
          @if (traceTruncationNotice()) {
            <p class="trace-truncation" role="status">{{ traceTruncationNotice() }}</p>
          }
          <h3>Messages</h3>
          @if (!visibleMessages().length) {
            <div class="empty">No receipt-backed messages to display.</div>
          } @else {
            <ol class="transcript">
              @for (message of visibleMessages(); track message.message_id) {
                <li [class]="'direction-' + message.direction">
                  <div class="bubble">
                    <span class="pill">{{ message.direction }}</span>
                    <p>{{ message.text }}</p>
                    <small class="muted mono">#{{ message.sequence }} · {{ message.language }} · {{ message.created_at | date: 'mediumTime' }}</small>
                  </div>
                </li>
              }
            </ol>
          }
          <h3>Runs</h3>
          @if (!detail()!.runs.length) {
            <div class="empty">No run has been launched for this conversation.</div>
          } @else {
            <div class="table-wrap"><table>
              <thead><tr><th>Run</th><th>Outcome</th><th>Delivery</th><th></th></tr></thead>
              <tbody>
                @for (run of detail()!.runs; track run.run_id) {
                  <tr>
                    <td><span class="mono">{{ run.run_id }}</span><br /><small class="muted mono">{{ run.turn_id }}</small></td>
                    <td><span class="pill">{{ run.status }}</span>
                      @if (run.action) { <span class="pill">{{ run.action }}</span> }
                      <br /><small class="muted">{{ run.reason_code }}</small></td>
                    <td><span [class]="'pill delivery-' + run.delivery.status">{{ run.delivery.status }}</span>
                      <br /><small class="muted">{{ run.delivery.reason_code }}</small></td>
                    <td><a class="btn ghost" [routerLink]="['/runs', run.run_id]">Inspect</a></td>
                  </tr>
                }
              </tbody>
            </table></div>
          }
        }
        @if (detailError()) { <p class="error" role="alert">{{ detailError() }}</p> }
      </section>
    </div>
  `,
  styles: `
    .filters { margin-bottom: 18px; }
    .filter-grid { display: grid; grid-template-columns: repeat(6, minmax(130px, 1fr)); gap: 12px; align-items: end; }
    .filter-actions { display: flex; gap: 8px; grid-column: 1 / -1; }
    .conversations-layout { grid-template-columns: minmax(340px, .78fr) minmax(560px, 1.22fr); }
    .conversation-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 7px; }
    .conversation { display: grid; gap: 5px; width: 100%; text-align: left; cursor: pointer; padding: 12px 13px; border: 1px solid var(--line); border-radius: 10px; background: white; }
    .conversation:hover { border-color: #a9b7bf; }
    .conversation.active { border-color: var(--amber-400); background: #fffaf0; box-shadow: 0 0 0 1px #efb83533; }
    .identity { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .conversation .id { overflow: hidden; text-overflow: ellipsis; color: var(--muted); font-size: 10px; }
    .conversation .meta { font-size: 10px; color: var(--muted); }
    .detail-actions { display: flex; align-items: center; gap: 8px; }
    .trace-truncation { margin: 4px 0 14px; padding: 11px 12px; border: 1px solid #d1a444; border-radius: 9px; background: #fff6dc; color: #714f12; font-weight: 700; }
    .transcript { list-style: none; margin: 0 0 18px; padding: 0; display: grid; gap: 8px; }
    .transcript .bubble { padding: 11px 12px; border-radius: 10px; background: #f4f6f8; border: 1px solid #e3e8eb; }
    .transcript .bubble p { margin: 6px 0 4px; white-space: pre-wrap; }
    .direction-outbound .bubble { background: #f0f7ff; border-color: #d6e6f7; margin-left: 28px; }
    h3 { margin: 18px 0 8px; font-size: 13px; text-transform: uppercase; color: var(--muted); }
    .load-more { width: 100%; margin-top: 14px; }
    .delivery-delivered { color: #386c42; border-color: #8ab593; }
    .delivery-pending { color: #806021; border-color: #cfb36d; }
    .delivery-failed, .delivery-missing { color: #8b4444; border-color: #d8a0a0; }
    @media (max-width: 1320px) { .filter-grid { grid-template-columns: repeat(3, 1fr); } }
    @media (max-width: 1180px) { .conversations-layout { grid-template-columns: 1fr; } }
    @media (max-width: 760px) { .filter-grid { grid-template-columns: 1fr; } }
  `,
})
export class ConversationsPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly conversations = signal<readonly AdminConversationSummary[]>([]);
  readonly nextCursor = signal<string | null>(null);
  readonly detail = signal<AdminConversationDetail | null>(null);
  readonly traceTruncationNotice = computed(() =>
    conversationTraceTruncationNotice(this.detail())
  );
  readonly visibleMessages = computed(() => {
    const detail = this.detail();
    return detail === null ? [] : detail.messages.filter((message) => messageIsDisplayable(message, detail.runs));
  });
  readonly selectedId = signal<string | null>(null);
  readonly loading = signal(false);
  readonly listError = signal('');
  readonly detailError = signal('');
  readonly filterError = signal('');
  readonly filtersApplied = signal(false);
  filters = EMPTY_FILTERS();
  private appliedQuery: Omit<AdminConversationListQuery, 'cursor'> = this.queryFromFilters();
  private loadedTenant = '';
  private listGeneration = 0;
  private detailGeneration = 0;

  private readonly tenantReload = effect(() => {
    const tenantId = this.session.tenantId();
    if (!tenantId) {
      this.listGeneration += 1;
      this.detailGeneration += 1;
      this.loadedTenant = '';
      this.conversations.set([]);
      this.nextCursor.set(null);
      this.detail.set(null);
      this.selectedId.set(null);
      this.loading.set(false);
    } else if (tenantId !== this.loadedTenant) {
      this.loadFirstPage();
    }
  });

  applyFilters(): void {
    this.filterError.set('');
    if (!this.validateFilters()) return;
    this.appliedQuery = this.queryFromFilters();
    this.filtersApplied.set(this.hasFilters());
    this.loadFirstPage();
  }

  clearFilters(): void {
    this.filters = EMPTY_FILTERS();
    this.appliedQuery = this.queryFromFilters();
    this.filtersApplied.set(false);
    this.filterError.set('');
    this.loadFirstPage();
  }

  loadFirstPage(): void {
    if (!this.requireSession()) return;
    this.loadedTenant = this.session.tenantId();
    this.conversations.set([]);
    this.nextCursor.set(null);
    this.detail.set(null);
    this.selectedId.set(null);
    this.detailGeneration += 1;
    this.loadPage(null, false);
  }

  loadNextPage(): void {
    const cursor = this.nextCursor();
    if (cursor && !this.loading()) this.loadPage(cursor, true);
  }

  select(conversation: AdminConversationSummary): void {
    this.selectedId.set(conversation.conversation_id);
    this.detail.set(null);
    this.detailError.set('');
    const expectedTenant = this.session.tenantId();
    const generation = ++this.detailGeneration;
    this.api.getConversation(conversation.conversation_id).subscribe({
      next: (detail) => {
        if (generation !== this.detailGeneration) return;
        if (this.session.tenantId() !== expectedTenant || detail.conversation.tenant_id !== expectedTenant ||
          detail.conversation.conversation_id !== conversation.conversation_id) {
          this.detailError.set('The API returned a conversation outside the requested tenant or ID.');
          return;
        }
        this.detail.set(detail);
      },
      error: (error: unknown) => {
        if (generation === this.detailGeneration) this.detailError.set(apiErrorMessage(error, 'Unable to load the conversation'));
      },
    });
  }

  private loadPage(cursor: string | null, append: boolean): void {
    this.loading.set(true);
    this.listError.set('');
    const expectedTenant = this.session.tenantId();
    const query: AdminConversationListQuery = { ...this.appliedQuery, cursor };
    const generation = ++this.listGeneration;
    this.api.listConversations(query).subscribe({
      next: (page) => {
        if (generation !== this.listGeneration) return;
        this.loading.set(false);
        if (this.session.tenantId() !== expectedTenant || page.tenant_id !== expectedTenant ||
          page.sort_by !== query.sortBy || page.sort_direction !== query.sortDirection ||
          page.items.some((item) => item.tenant_id !== expectedTenant)) {
          this.listError.set('The API returned a page outside this tenant or query order.');
          return;
        }
        this.conversations.set(append ? [...this.conversations(), ...page.items] : page.items);
        this.nextCursor.set(page.next_cursor);
      },
      error: (error: unknown) => {
        if (generation !== this.listGeneration) return;
        this.loading.set(false);
        this.listError.set(this.session.tenantId() === expectedTenant
          ? apiErrorMessage(error, 'Unable to list conversations')
          : 'The tenant changed while conversations were loading.');
      },
    });
  }

  private queryFromFilters(): Omit<AdminConversationListQuery, 'cursor'> {
    const { sortBy, sortDirection } = orderSpec(this.filters.order);
    return {
      limit: 25,
      email: optional(this.filters.email),
      userId: optional(this.filters.userId),
      conversationId: optional(this.filters.conversationId),
      preferredLanguage: optional(this.filters.language),
      requiresOperator: this.filters.operator === 'any' ? undefined : this.filters.operator === 'required',
      sortBy,
      sortDirection,
    };
  }

  private validateFilters(): boolean {
    const email = this.filters.email.trim();
    const language = this.filters.language.trim();
    if (email && (!email.includes('@') || email.startsWith('@') || email.endsWith('@'))) {
      this.filterError.set('Enter a complete email address for exact matching.');
      return false;
    }
    if (language && !/^[a-z]{2,3}(?:-[A-Z]{2})?$/.test(language)) {
      this.filterError.set('Language must be a code such as pl, en, ru, or de-DE.');
      return false;
    }
    return true;
  }

  private hasFilters(): boolean {
    return Boolean(this.filters.email.trim() || this.filters.userId.trim() ||
      this.filters.conversationId.trim() || this.filters.language.trim() ||
      this.filters.operator !== 'any' || this.filters.order !== 'latest');
  }

  private requireSession(): boolean {
    if (this.session.configured()) return true;
    this.listError.set('Configure the tenant and bearer token first.');
    return false;
  }
}

function optional(value: string): string | undefined {
  const normalized = value.trim();
  return normalized || undefined;
}

function orderSpec(order: ConversationOrder): { sortBy: AdminConversationSortField; sortDirection: AdminSortDirection } {
  switch (order) {
    case 'oldest': return { sortBy: 'updated_at', sortDirection: 'asc' };
    case 'id-asc': return { sortBy: 'conversation_id', sortDirection: 'asc' };
    case 'id-desc': return { sortBy: 'conversation_id', sortDirection: 'desc' };
    default: return { sortBy: 'updated_at', sortDirection: 'desc' };
  }
}
