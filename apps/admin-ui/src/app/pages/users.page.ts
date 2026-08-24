import { Component, computed, effect, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import { AdminUser, CreateAdminUserRequest } from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';

interface UserForm {
  email: string;
  country: string;
  roles: string;
  turnover: string;
  totalDeposit: string;
  isActive: boolean;
}

interface CreateAttempt {
  readonly semantic: string;
  readonly idempotencyKey: string;
}

const EMPTY_FORM = (): UserForm => ({
  email: '',
  country: 'PL',
  roles: '',
  turnover: '0',
  totalDeposit: '0',
  isActive: true,
});

const DECIMAL_AMOUNT = /^(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,8})?$/;
const ROLE = /^[a-z][a-z0-9_.-]{1,63}$/;

@Component({
  selector: 'mas-users-page',
  standalone: true,
  imports: [FormsModule],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Tenant-scoped fixtures</p>
        <h1>Test users</h1>
        <p class="subtitle">
          Create production-shaped identities for eligibility and status experiments. The
          server owns immutable IDs, timestamps, revision, and tenant scope.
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
    } @else if (!canMutate()) {
      <p class="notice" role="status">
        User mutations require the server-authenticated Owner credential. Tester access is read-only.
      </p>
    }

    <div class="grid users-layout">
      <section class="card" aria-labelledby="create-user-heading">
        <div class="card-header">
          <h2 id="create-user-heading">Create profile</h2>
          <span class="pill">server ID</span>
        </div>
        <form class="form-grid" (ngSubmit)="createUser()">
          <label class="wide" for="user-email">
            Email
            <input
              id="user-email"
              name="email"
              type="email"
              autocomplete="off"
              [(ngModel)]="form.email"
              required
            />
          </label>
          <label for="user-country">
            Country
            <input
              id="user-country"
              name="country"
              maxlength="2"
              [(ngModel)]="form.country"
              (ngModelChange)="normalizeCountry()"
              required
            />
          </label>
          <label for="user-roles">
            Roles (comma separated)
            <input
              id="user-roles"
              name="roles"
              autocomplete="off"
              [(ngModel)]="form.roles"
              placeholder="vip, bonus_req"
            />
          </label>
          <label for="user-turnover">
            Turnover
            <input
              id="user-turnover"
              name="turnover"
              inputmode="decimal"
              [(ngModel)]="form.turnover"
              required
            />
          </label>
          <label for="user-deposit">
            Total deposit
            <input
              id="user-deposit"
              name="totalDeposit"
              inputmode="decimal"
              [(ngModel)]="form.totalDeposit"
              required
            />
          </label>
          <label class="check wide" for="user-active">
            <input
              id="user-active"
              name="active"
              type="checkbox"
              [(ngModel)]="form.isActive"
            />
            Active account
          </label>
          <div class="wide actions">
            <button
              class="btn primary"
              type="submit"
              [disabled]="saving() || !canMutate()"
            >
              {{ saving() ? 'Creating…' : 'Create test user' }}
            </button>
            <button class="btn ghost" type="button" (click)="resetForm()">Reset</button>
          </div>
        </form>
        @if (formError()) {
          <p class="error" role="alert">{{ formError() }}</p>
        }
        @if (createdMessage()) {
          <p class="success" role="status">{{ createdMessage() }}</p>
        }
      </section>

      <section class="card" aria-labelledby="saved-users-heading" aria-live="polite">
        <div class="card-header">
          <div>
            <h2 id="saved-users-heading">Saved profiles</h2>
            <small class="muted mono">{{ session.tenantId() || 'no tenant' }}</small>
          </div>
          <span class="pill">{{ users().length }} loaded</span>
        </div>

        @if (loading() && !users().length) {
          <div class="empty">Loading tenant users…</div>
        } @else if (!users().length) {
          <div class="empty">No users loaded for this tenant.</div>
        } @else {
          <div class="table-wrap">
            <table>
              <thead>
                <tr><th>Identity</th><th>Scenario data</th><th>State</th></tr>
              </thead>
              <tbody>
                @for (user of users(); track user.user_id) {
                  <tr>
                    <td>
                      <strong>{{ user.email }}</strong><br />
                      <span class="mono muted">{{ user.user_id }}</span>
                    </td>
                    <td>
                      {{ user.country }} · turnover {{ user.turnover }} · deposit
                      {{ user.total_deposit }}
                      <div class="roles">
                        @for (role of user.roles; track role) {
                          <span class="pill">{{ role }}</span>
                        } @empty {
                          <span class="muted">no roles</span>
                        }
                      </div>
                    </td>
                    <td>
                      <span class="pill" [class.good]="user.is_active" [class.bad]="!user.is_active">
                        {{ user.is_active ? 'active' : 'inactive' }}
                      </span><br />
                      <small class="muted">revision {{ user.revision }}</small>
                    </td>
                  </tr>
                }
              </tbody>
            </table>
          </div>
          @if (nextAfterUserId()) {
            <button class="btn load-more" type="button" (click)="loadNextPage()" [disabled]="loading()">
              {{ loading() ? 'Loading…' : 'Load next page' }}
            </button>
          }
        }
        @if (listError()) {
          <p class="error" role="alert">{{ listError() }}</p>
        }
      </section>
    </div>
  `,
  styles: `
    .users-layout { grid-template-columns: minmax(310px, .72fr) minmax(520px, 1.28fr); }
    .roles { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
    .load-more { width: 100%; margin-top: 14px; }
    small { display: inline-block; margin-top: 5px; }
    @media (max-width: 1180px) { .users-layout { grid-template-columns: 1fr; } }
  `,
})
export class UsersPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly canMutate = computed(
    () => this.session.configured() && this.session.adminRole() === 'owner',
  );
  readonly users = signal<readonly AdminUser[]>([]);
  readonly nextAfterUserId = signal<string | null>(null);
  readonly loading = signal(false);
  readonly saving = signal(false);
  readonly listError = signal('');
  readonly formError = signal('');
  readonly createdMessage = signal('');
  form = EMPTY_FORM();
  private loadedTenant = '';
  private loadedRole = '';
  private listGeneration = 0;
  private saveGeneration = 0;
  private createAttempt: CreateAttempt | null = null;

  private readonly tenantReload = effect(() => {
    const tenantId = this.session.tenantId();
    const role = this.session.adminRole();
    if (!tenantId) {
      this.listGeneration += 1;
      this.saveGeneration += 1;
      this.loadedTenant = '';
      this.loadedRole = role;
      this.createAttempt = null;
      this.users.set([]);
      this.nextAfterUserId.set(null);
      this.loading.set(false);
      this.saving.set(false);
    } else if (tenantId !== this.loadedTenant) {
      this.saveGeneration += 1;
      this.saving.set(false);
      this.loadedRole = role;
      this.createAttempt = null;
      this.loadFirstPage();
    } else if (role !== this.loadedRole) {
      this.loadedRole = role;
      this.saveGeneration += 1;
      this.saving.set(false);
      this.createAttempt = null;
    }
  });

  loadFirstPage(): void {
    if (!this.requireSession()) {
      return;
    }
    this.loadedTenant = this.session.tenantId();
    this.users.set([]);
    this.nextAfterUserId.set(null);
    this.loadPage(null, false);
  }

  loadNextPage(): void {
    const cursor = this.nextAfterUserId();
    if (cursor && !this.loading()) {
      this.loadPage(cursor, true);
    }
  }

  createUser(): void {
    this.formError.set('');
    this.createdMessage.set('');
    if (!this.requireMutationAuthority()) {
      return;
    }
    const payload = this.validatedPayload();
    if (!payload) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    const semantic = JSON.stringify(payload);
    if (this.createAttempt?.semantic !== semantic) {
      this.createAttempt = {
        semantic,
        idempotencyKey: mutationKey('user-create'),
      };
    }
    const attempt = this.createAttempt;
    const generation = ++this.saveGeneration;
    this.saving.set(true);
    this.api.createUser(payload, attempt.idempotencyKey).subscribe({
      next: (response) => {
        if (generation !== this.saveGeneration) {
          return;
        }
        this.saving.set(false);
        const user = response.user;
        if (
          this.session.tenantId() !== expectedTenant ||
          this.session.adminRole() !== 'owner' ||
          response.receipt.tenant_id !== expectedTenant ||
          response.receipt.target.tenant_id !== expectedTenant ||
          response.receipt.target.resource_kind !== 'user' ||
          response.receipt.operation !== 'create' ||
          response.receipt.idempotency_key !== attempt.idempotencyKey
        ) {
          this.createAttempt = null;
          this.formError.set('The API returned a receipt outside this authenticated mutation.');
          return;
        }
        if (response.receipt.status !== 'completed') {
          this.createAttempt = null;
          this.formError.set(`User was not created: ${response.receipt.result_code}.`);
          this.loadFirstPage();
          return;
        }
        if (
          !user ||
          user.tenant_id !== expectedTenant ||
          !user.user_id ||
          response.receipt.target.resource_id !== user.user_id ||
          user.email !== payload.email ||
          user.country !== payload.country ||
          !sameValues(user.roles, payload.roles) ||
          user.turnover !== payload.turnover ||
          user.total_deposit !== payload.total_deposit ||
          user.is_active !== payload.is_active ||
          user.revision !== 1 ||
          response.receipt.before_revision !== 0 ||
          response.receipt.after_revision !== 1 ||
          !response.receipt.result_fingerprint
        ) {
          this.createAttempt = null;
          this.formError.set('The API returned a user that contradicts the create request.');
          return;
        }
        this.createAttempt = null;
        this.createdMessage.set(`Created ${user.email} as ${user.user_id}.`);
        this.form = EMPTY_FORM();
        this.loadFirstPage();
      },
      error: (error: unknown) => {
        if (generation !== this.saveGeneration) {
          return;
        }
        this.saving.set(false);
        if (this.session.tenantId() !== expectedTenant) {
          this.formError.set('The tenant changed while the user was being created.');
          return;
        }
        this.formError.set(apiErrorMessage(error, 'Unable to create user'));
      },
    });
  }

  normalizeCountry(): void {
    this.form.country = this.form.country.toUpperCase();
  }

  resetForm(): void {
    this.form = EMPTY_FORM();
    this.formError.set('');
    this.createdMessage.set('');
    this.createAttempt = null;
  }

  private loadPage(afterUserId: string | null, append: boolean): void {
    this.loading.set(true);
    this.listError.set('');
    const expectedTenant = this.session.tenantId();
    const generation = ++this.listGeneration;
    this.api.listUsers(afterUserId).subscribe({
      next: (page) => {
        if (generation !== this.listGeneration) {
          return;
        }
        this.loading.set(false);
        if (
          this.session.tenantId() !== expectedTenant ||
          page.tenant_id !== expectedTenant ||
          page.items.some((item) => item.tenant_id !== expectedTenant)
        ) {
          this.listError.set('The API returned a page for another tenant.');
          return;
        }
        this.users.set(append ? [...this.users(), ...page.items] : page.items);
        this.nextAfterUserId.set(page.next_after_user_id);
      },
      error: (error: unknown) => {
        if (generation !== this.listGeneration) {
          return;
        }
        this.loading.set(false);
        if (this.session.tenantId() !== expectedTenant) {
          this.listError.set('The tenant changed while users were loading.');
          return;
        }
        this.listError.set(apiErrorMessage(error, 'Unable to list users'));
      },
    });
  }

  private validatedPayload(): CreateAdminUserRequest | null {
    const email = this.form.email.trim();
    const country = this.form.country.trim().toUpperCase();
    const roles = this.form.roles
      .split(',')
      .map((role) => role.trim())
      .filter(Boolean);
    if (!email.includes('@') || email.startsWith('@') || email.endsWith('@')) {
      this.formError.set('Enter a valid email address.');
      return null;
    }
    if (!/^[A-Z]{2}$/.test(country)) {
      this.formError.set('Country must contain exactly two uppercase letters.');
      return null;
    }
    if (roles.length > 32 || roles.some((role) => !ROLE.test(role))) {
      this.formError.set('Roles must use lowercase role codes; at most 32 are allowed.');
      return null;
    }
    if (new Set(roles).size !== roles.length) {
      this.formError.set('Roles cannot be repeated.');
      return null;
    }
    if (!DECIMAL_AMOUNT.test(this.form.turnover)) {
      this.formError.set('Turnover must be a non-negative decimal with up to 8 places.');
      return null;
    }
    if (!DECIMAL_AMOUNT.test(this.form.totalDeposit)) {
      this.formError.set('Total deposit must be a non-negative decimal with up to 8 places.');
      return null;
    }
    return {
      email,
      country,
      roles,
      turnover: this.form.turnover,
      total_deposit: this.form.totalDeposit,
      is_active: this.form.isActive,
    };
  }

  private requireSession(): boolean {
    if (this.session.configured()) {
      return true;
    }
    this.listError.set('Configure the tenant and bearer token first.');
    return false;
  }

  private requireMutationAuthority(): boolean {
    if (!this.requireSession()) {
      return false;
    }
    if (this.session.adminRole() === 'owner') {
      return true;
    }
    this.formError.set('Owner authority is required for user mutations.');
    return false;
  }
}

function sameValues(left: readonly string[], right: readonly string[]): boolean {
  return left.length === right.length && left.every((value, index) => value === right[index]);
}

let mutationSequence = 0;

function mutationKey(prefix: string): string {
  mutationSequence += 1;
  const random = globalThis.crypto?.randomUUID?.();
  return random
    ? `${prefix}-${random}`
    : `${prefix}-${Date.now().toString(36)}-${mutationSequence.toString(36)}`;
}
