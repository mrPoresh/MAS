import { Component, computed, effect, inject, signal } from '@angular/core';
import { RouterLink } from '@angular/router';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import {
  AdminConversationDetail,
  AdminConversationSummary,
} from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';
import { messageIsDisplayable } from '../core/delivery-proof';

@Component({
  selector: 'mas-conversations-page',
  standalone: true,
  imports: [RouterLink],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Durable history</p>
        <h1>Conversations</h1>
        <p class="subtitle">
          What the platform received and what each turn decided. Everything here is
          read from the record written at the time; nothing is recomputed.
        </p>
      </div>
      <button class="btn" type="button" (click)="loadFirstPage()" [disabled]="loading()">
        Reload list
      </button>
    </header>

    @if (!session.configured()) {
      <p class="notice" role="status">
        Configure a tenant and bearer token on the Environment page before using admin routes.
      </p>
    }

    <div class="grid conversations-layout">
      <section class="card" aria-labelledby="conversation-list-heading" aria-live="polite">
        <div class="card-header">
          <div>
            <h2 id="conversation-list-heading">Conversations</h2>
            <small class="muted mono">{{ session.tenantId() || 'no tenant' }}</small>
          </div>
          <span class="pill">{{ conversations().length }} loaded</span>
        </div>

        @if (loading() && !conversations().length) {
          <div class="empty">Loading conversations…</div>
        } @else if (!conversations().length) {
          <div class="empty">No conversations for this tenant yet.</div>
        } @else {
          <ul class="conversation-list">
            @for (item of conversations(); track item.conversation_id) {
              <li>
                <button
                  class="conversation"
                  type="button"
                  [class.active]="item.conversation_id === selectedId()"
                  (click)="select(item)"
                >
                  <span class="mono">{{ item.conversation_id }}</span>
                  <span class="meta">
                    {{ item.preferred_language }} · rev {{ item.revision }} ·
                    {{ item.last_message_sequence }} msg
                  </span>
                  @if (item.requires_operator) {
                    <span class="pill bad">operator</span>
                  }
                </button>
              </li>
            }
          </ul>
          @if (nextAfterConversationId()) {
            <button class="btn load-more" type="button" (click)="loadNextPage()" [disabled]="loading()">
              {{ loading() ? 'Loading…' : 'Load next page' }}
            </button>
          }
        }
        @if (listError()) {
          <p class="error" role="alert">{{ listError() }}</p>
        }
      </section>

      <section class="card" aria-labelledby="conversation-detail-heading" aria-live="polite">
        <div class="card-header">
          <h2 id="conversation-detail-heading">Transcript and runs</h2>
          @if (detail()) {
            <span class="pill">{{ detail()!.runs.length }} runs</span>
          }
        </div>

        @if (!detail()) {
          <div class="empty">Select a conversation to see its transcript.</div>
        } @else {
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
                    <small class="muted mono">
                      #{{ message.sequence }} · {{ message.language }}
                    </small>
                  </div>
                </li>
              }
            </ol>
          }

          <h3>Runs</h3>
          @if (!detail()!.runs.length) {
            <div class="empty">
              No run has been launched for this conversation. Runs appear once the worker
              action path is enabled.
            </div>
          } @else {
            <div class="table-wrap">
              <table>
                <thead>
                  <tr><th>Run</th><th>Outcome</th><th></th></tr>
                </thead>
                <tbody>
                  @for (run of detail()!.runs; track run.run_id) {
                    <tr>
                      <td>
                        <span class="mono">{{ run.run_id }}</span><br />
                        <small class="muted mono">{{ run.turn_id }}</small>
                      </td>
                      <td>
                        <span class="pill">{{ run.status }}</span>
                        @if (run.action) {
                          <span class="pill">{{ run.action }}</span>
                        }
                        <br />
                        <small class="muted">{{ run.reason_code }}</small>
                      </td>
                      <td>
                        <a class="btn ghost" [routerLink]="['/runs', run.run_id]">Inspect</a>
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          }
        }
        @if (detailError()) {
          <p class="error" role="alert">{{ detailError() }}</p>
        }
      </section>
    </div>
  `,
  styles: `
    .conversations-layout { grid-template-columns: minmax(300px, .7fr) minmax(520px, 1.3fr); }
    .conversation-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
    .conversation {
      display: grid; gap: 4px; width: 100%; text-align: left; cursor: pointer;
      padding: 10px 12px; border: 1px solid #dfe4e8; border-radius: 10px; background: white;
    }
    .conversation:hover { border-color: #b9c4cc; }
    .conversation.active { border-color: var(--amber-400); background: #fffaf0; }
    .conversation .meta { font-size: 12px; color: #66757f; }
    .transcript { list-style: none; margin: 0 0 18px; padding: 0; display: grid; gap: 8px; }
    .transcript .bubble {
      padding: 10px 12px; border-radius: 10px; background: #f4f6f8; border: 1px solid #e3e8eb;
    }
    .transcript .bubble p { margin: 6px 0 4px; white-space: pre-wrap; }
    .direction-outbound .bubble { background: #f0f7ff; border-color: #d6e6f7; }
    h3 { margin: 18px 0 8px; font-size: 13px; text-transform: uppercase; color: #66757f; }
    .load-more { width: 100%; margin-top: 14px; }
    @media (max-width: 1180px) { .conversations-layout { grid-template-columns: 1fr; } }
  `,
})
export class ConversationsPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly conversations = signal<readonly AdminConversationSummary[]>([]);
  readonly nextAfterConversationId = signal<string | null>(null);
  readonly detail = signal<AdminConversationDetail | null>(null);
  readonly visibleMessages = computed(() => {
    const detail = this.detail();
    return detail === null
      ? []
      : detail.messages.filter((message) => messageIsDisplayable(message, detail.runs));
  });
  readonly selectedId = signal<string | null>(null);
  readonly loading = signal(false);
  readonly listError = signal('');
  readonly detailError = signal('');
  private loadedTenant = '';
  private listGeneration = 0;
  private detailGeneration = 0;

  private readonly tenantReload = effect(() => {
    const tenantId = this.session.tenantId();
    if (!tenantId) {
      this.listGeneration += 1;
      this.loadedTenant = '';
      this.conversations.set([]);
      this.nextAfterConversationId.set(null);
      this.detail.set(null);
      this.selectedId.set(null);
      this.loading.set(false);
    } else if (tenantId !== this.loadedTenant) {
      this.loadFirstPage();
    }
  });

  loadFirstPage(): void {
    if (!this.requireSession()) {
      return;
    }
    this.loadedTenant = this.session.tenantId();
    this.conversations.set([]);
    this.nextAfterConversationId.set(null);
    this.detail.set(null);
    this.selectedId.set(null);
    this.loadPage(null, false);
  }

  loadNextPage(): void {
    const cursor = this.nextAfterConversationId();
    if (cursor && !this.loading()) {
      this.loadPage(cursor, true);
    }
  }

  select(conversation: AdminConversationSummary): void {
    this.selectedId.set(conversation.conversation_id);
    this.detail.set(null);
    this.detailError.set('');
    const expectedTenant = this.session.tenantId();
    const generation = ++this.detailGeneration;
    this.api.getConversation(conversation.conversation_id).subscribe({
      next: (detail) => {
        if (generation !== this.detailGeneration) {
          return;
        }
        if (
          this.session.tenantId() !== expectedTenant ||
          detail.conversation.tenant_id !== expectedTenant
        ) {
          this.detailError.set('The API returned a conversation for another tenant.');
          return;
        }
        this.detail.set(detail);
      },
      error: (error: unknown) => {
        if (generation !== this.detailGeneration) {
          return;
        }
        this.detailError.set(apiErrorMessage(error, 'Unable to load the conversation'));
      },
    });
  }

  private loadPage(afterConversationId: string | null, append: boolean): void {
    this.loading.set(true);
    this.listError.set('');
    const expectedTenant = this.session.tenantId();
    const generation = ++this.listGeneration;
    this.api.listConversations(afterConversationId).subscribe({
      next: (page) => {
        if (generation !== this.listGeneration) {
          return;
        }
        this.loading.set(false);
        if (
          this.session.tenantId() !== expectedTenant ||
          page.tenant_id !== expectedTenant
        ) {
          this.listError.set('The API returned a page for another tenant.');
          return;
        }
        this.conversations.set(
          append ? [...this.conversations(), ...page.items] : page.items,
        );
        this.nextAfterConversationId.set(page.next_after_conversation_id);
      },
      error: (error: unknown) => {
        if (generation !== this.listGeneration) {
          return;
        }
        this.loading.set(false);
        if (this.session.tenantId() !== expectedTenant) {
          this.listError.set('The tenant changed while conversations were loading.');
          return;
        }
        this.listError.set(apiErrorMessage(error, 'Unable to list conversations'));
      },
    });
  }

  private requireSession(): boolean {
    if (this.session.configured()) {
      return true;
    }
    this.listError.set('Configure the tenant and bearer token first.');
    return false;
  }
}
