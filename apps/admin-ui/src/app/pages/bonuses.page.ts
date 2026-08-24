import { Component, computed, effect, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import { AdminBonus, CreateAdminBonusRequest } from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';

interface BonusForm {
  bonusId: string;
  country: string;
  requiredRoles: string;
  active: boolean;
}

interface CreateAttempt {
  readonly semantic: string;
  readonly idempotencyKey: string;
}

interface ToggleAttempt {
  readonly bonusId: string;
  readonly active: boolean;
  readonly expectedRevision: number;
  readonly idempotencyKey: string;
}

const EMPTY_FORM = (): BonusForm => ({
  bonusId: '',
  country: 'PL',
  requiredRoles: '',
  active: true,
});

const COUNTRY = /^[A-Z]{2}$/;
const ROLE = /^[a-z][a-z0-9_.-]{1,63}$/;

@Component({
  selector: 'mas-bonuses-page',
  standalone: true,
  imports: [FormsModule],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Tenant-scoped catalog</p>
        <h1>Bonus catalog</h1>
        <p class="subtitle">
          Maintain authoritative bonus metadata. Required roles are policy inputs,
          not proof of eligibility: only the deterministic verifier and policy can
          approve a user's bonus eligibility.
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
        Bonus mutations require the server-authenticated Owner credential. Tester access is read-only.
      </p>
    }

    <div class="grid bonuses-layout">
      <section class="card" aria-labelledby="create-bonus-heading">
        <div class="card-header">
          <h2 id="create-bonus-heading">Create bonus</h2>
          <span class="pill">revision 1</span>
        </div>
        <form class="form-grid" (ngSubmit)="createBonus()">
          <label class="wide" for="bonus-id">
            Bonus ID
            <input
              id="bonus-id"
              name="bonusId"
              maxlength="160"
              autocomplete="off"
              [(ngModel)]="form.bonusId"
              placeholder="welcome-bonus"
              required
            />
          </label>
          <label for="bonus-country">
            Country
            <input
              id="bonus-country"
              name="country"
              maxlength="2"
              [(ngModel)]="form.country"
              (ngModelChange)="normalizeCountry()"
              required
            />
          </label>
          <label for="bonus-roles">
            Required roles (comma separated)
            <input
              id="bonus-roles"
              name="requiredRoles"
              autocomplete="off"
              [(ngModel)]="form.requiredRoles"
              placeholder="vip, verified"
            />
          </label>
          <label class="check wide" for="bonus-active">
            <input
              id="bonus-active"
              name="active"
              type="checkbox"
              [(ngModel)]="form.active"
            />
            Active in the catalog
          </label>
          <div class="wide actions">
            <button
              class="btn primary"
              type="submit"
              [disabled]="saving() || !canMutate()"
            >
              {{ saving() ? 'Creating…' : 'Create bonus' }}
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

      <section class="card" aria-labelledby="saved-bonuses-heading" aria-live="polite">
        <div class="card-header">
          <div>
            <h2 id="saved-bonuses-heading">Catalog</h2>
            <small class="muted mono">{{ session.tenantId() || 'no tenant' }}</small>
          </div>
          <span class="pill">{{ bonuses().length }} loaded</span>
        </div>

        @if (loading() && !bonuses().length) {
          <div class="empty">Loading tenant bonuses…</div>
        } @else if (!bonuses().length) {
          <div class="empty">No bonuses loaded for this tenant.</div>
        } @else {
          <div class="table-wrap">
            <table>
              <thead>
                <tr><th>Bonus</th><th>Policy metadata</th><th>State</th></tr>
              </thead>
              <tbody>
                @for (bonus of bonuses(); track bonus.bonus_id) {
                  <tr>
                    <td>
                      <strong>{{ bonus.bonus_id }}</strong><br />
                      <small class="muted mono">tenant {{ bonus.tenant_id }}</small>
                    </td>
                    <td>
                      <span class="pill">{{ bonus.country }}</span>
                      <div class="roles">
                        @for (role of bonus.required_roles; track role) {
                          <span class="pill">{{ role }}</span>
                        } @empty {
                          <span class="muted">no required roles</span>
                        }
                      </div>
                      <small class="muted">Metadata only — not an eligibility decision.</small>
                    </td>
                    <td>
                      <span
                        class="pill"
                        [class.good]="bonus.active"
                        [class.bad]="!bonus.active"
                      >
                        {{ bonus.active ? 'active' : 'inactive' }}
                      </span><br />
                      <small class="muted">revision {{ bonus.revision }}</small>
                      <button
                        class="btn ghost toggle"
                        type="button"
                        (click)="toggleActive(bonus)"
                        [disabled]="togglingId() === bonus.bonus_id || !canMutate()"
                      >
                        {{ bonus.active ? 'Disable' : 'Enable' }}
                      </button>
                    </td>
                  </tr>
                }
              </tbody>
            </table>
          </div>
          @if (nextAfterBonusId()) {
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
    .bonuses-layout { grid-template-columns: minmax(310px, .72fr) minmax(520px, 1.28fr); }
    .roles { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
    .load-more { width: 100%; margin-top: 14px; }
    .toggle { display: block; margin-top: 8px; }
    small { display: inline-block; margin-top: 5px; }
    @media (max-width: 1180px) { .bonuses-layout { grid-template-columns: 1fr; } }
  `,
})
export class BonusesPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly canMutate = computed(
    () => this.session.configured() && this.session.adminRole() === 'owner',
  );
  readonly bonuses = signal<readonly AdminBonus[]>([]);
  readonly nextAfterBonusId = signal<string | null>(null);
  readonly loading = signal(false);
  readonly saving = signal(false);
  readonly togglingId = signal<string | null>(null);
  readonly listError = signal('');
  readonly formError = signal('');
  readonly createdMessage = signal('');
  form = EMPTY_FORM();
  private loadedTenant = '';
  private loadedRole = '';
  private listGeneration = 0;
  private saveGeneration = 0;
  private toggleGeneration = 0;
  private createAttempt: CreateAttempt | null = null;
  private toggleAttempt: ToggleAttempt | null = null;

  private readonly tenantReload = effect(() => {
    const tenantId = this.session.tenantId();
    const role = this.session.adminRole();
    if (!tenantId) {
      this.listGeneration += 1;
      this.saveGeneration += 1;
      this.toggleGeneration += 1;
      this.loadedTenant = '';
      this.loadedRole = role;
      this.createAttempt = null;
      this.toggleAttempt = null;
      this.bonuses.set([]);
      this.nextAfterBonusId.set(null);
      this.loading.set(false);
      this.saving.set(false);
      this.togglingId.set(null);
    } else if (tenantId !== this.loadedTenant) {
      this.saveGeneration += 1;
      this.toggleGeneration += 1;
      this.saving.set(false);
      this.togglingId.set(null);
      this.loadedRole = role;
      this.createAttempt = null;
      this.toggleAttempt = null;
      this.loadFirstPage();
    } else if (role !== this.loadedRole) {
      this.loadedRole = role;
      this.saveGeneration += 1;
      this.toggleGeneration += 1;
      this.saving.set(false);
      this.togglingId.set(null);
      this.createAttempt = null;
      this.toggleAttempt = null;
    }
  });

  loadFirstPage(): void {
    if (!this.requireSession()) {
      return;
    }
    this.loadedTenant = this.session.tenantId();
    this.bonuses.set([]);
    this.nextAfterBonusId.set(null);
    this.loadPage(null, false);
  }

  loadNextPage(): void {
    const cursor = this.nextAfterBonusId();
    if (cursor && !this.loading()) {
      this.loadPage(cursor, true);
    }
  }

  createBonus(): void {
    this.formError.set('');
    this.createdMessage.set('');
    if (!this.requireMutationAuthority('form')) {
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
        idempotencyKey: mutationKey('bonus-create'),
      };
    }
    const attempt = this.createAttempt;
    const generation = ++this.saveGeneration;
    this.saving.set(true);
    this.api.createBonus(payload, attempt.idempotencyKey).subscribe({
      next: (response) => {
        if (generation !== this.saveGeneration) {
          return;
        }
        this.saving.set(false);
        const bonus = response.bonus;
        if (
          this.session.tenantId() !== expectedTenant ||
          this.session.adminRole() !== 'owner' ||
          response.receipt.tenant_id !== expectedTenant ||
          response.receipt.target.tenant_id !== expectedTenant ||
          response.receipt.target.resource_kind !== 'bonus' ||
          response.receipt.target.resource_id !== payload.bonus_id ||
          response.receipt.operation !== 'create' ||
          response.receipt.idempotency_key !== attempt.idempotencyKey
        ) {
          this.createAttempt = null;
          this.formError.set('The API returned a receipt outside this authenticated mutation.');
          return;
        }
        if (response.receipt.status !== 'completed') {
          this.createAttempt = null;
          this.formError.set(
            `Bonus was not created: ${response.receipt.result_code}.`,
          );
          this.loadFirstPage();
          return;
        }
        if (
          !bonus ||
          bonus.tenant_id !== expectedTenant ||
          bonus.bonus_id !== payload.bonus_id ||
          bonus.country !== payload.country ||
          bonus.active !== payload.active ||
          bonus.revision !== 1 ||
          response.receipt.before_revision !== 0 ||
          response.receipt.after_revision !== 1 ||
          !response.receipt.result_fingerprint ||
          !sameValues(bonus.required_roles, payload.required_roles)
        ) {
          this.createAttempt = null;
          this.formError.set('The API returned a bonus that contradicts the create request.');
          return;
        }
        this.createAttempt = null;
        this.createdMessage.set(`Created ${bonus.bonus_id}.`);
        this.form = EMPTY_FORM();
        this.loadFirstPage();
      },
      error: (error: unknown) => {
        if (generation !== this.saveGeneration) {
          return;
        }
        this.saving.set(false);
        if (this.session.tenantId() !== expectedTenant) {
          this.formError.set('The tenant changed while the bonus was being created.');
          return;
        }
        this.formError.set(apiErrorMessage(error, 'Unable to create bonus'));
      },
    });
  }

  toggleActive(bonus: AdminBonus): void {
    if (!this.requireMutationAuthority('list') || this.togglingId()) {
      return;
    }
    this.listError.set('');
    const expectedTenant = this.session.tenantId();
    const desiredState = !bonus.active;
    if (
      !this.toggleAttempt ||
      this.toggleAttempt.bonusId !== bonus.bonus_id ||
      this.toggleAttempt.active !== desiredState ||
      this.toggleAttempt.expectedRevision !== bonus.revision
    ) {
      this.toggleAttempt = {
        bonusId: bonus.bonus_id,
        active: desiredState,
        expectedRevision: bonus.revision,
        idempotencyKey: mutationKey('bonus-active'),
      };
    }
    const attempt = this.toggleAttempt;
    const generation = ++this.toggleGeneration;
    this.togglingId.set(bonus.bonus_id);
    this.api
      .setBonusActive(
        bonus.bonus_id,
        attempt.active,
        attempt.expectedRevision,
        attempt.idempotencyKey,
      )
      .subscribe({
      next: (response) => {
        if (generation !== this.toggleGeneration) {
          return;
        }
        this.togglingId.set(null);
        const updated = response.bonus;
        if (
          this.session.tenantId() !== expectedTenant ||
          this.session.adminRole() !== 'owner' ||
          response.receipt.tenant_id !== expectedTenant ||
          response.receipt.target.tenant_id !== expectedTenant ||
          response.receipt.target.resource_kind !== 'bonus' ||
          response.receipt.target.resource_id !== bonus.bonus_id ||
          response.receipt.operation !== 'set_active' ||
          response.receipt.idempotency_key !== attempt.idempotencyKey
        ) {
          this.toggleAttempt = null;
          this.listError.set('The API returned a receipt outside this authenticated mutation.');
          return;
        }
        if (response.receipt.status !== 'completed') {
          this.toggleAttempt = null;
          const message = `Bonus state was not changed: ${response.receipt.result_code}.`;
          this.loadFirstPage();
          this.listError.set(message);
          return;
        }
        if (
          !updated ||
          updated.tenant_id !== expectedTenant ||
          updated.bonus_id !== bonus.bonus_id ||
          updated.country !== bonus.country ||
          !sameValues(updated.required_roles, bonus.required_roles) ||
          updated.active !== attempt.active ||
          updated.revision !== attempt.expectedRevision + 1 ||
          response.receipt.before_revision !== attempt.expectedRevision ||
          response.receipt.after_revision !== attempt.expectedRevision + 1 ||
          !response.receipt.result_fingerprint
        ) {
          this.toggleAttempt = null;
          this.listError.set('The API returned a bonus outside this tenant request.');
          return;
        }
        this.toggleAttempt = null;
        this.bonuses.set(
          this.bonuses().map((item) =>
            item.bonus_id === updated.bonus_id ? updated : item,
          ),
        );
      },
      error: (error: unknown) => {
        if (generation !== this.toggleGeneration) {
          return;
        }
        this.togglingId.set(null);
        if (this.session.tenantId() !== expectedTenant) {
          this.listError.set('The tenant changed while the bonus was being updated.');
          return;
        }
        this.listError.set(apiErrorMessage(error, 'Unable to update bonus'));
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

  private loadPage(afterBonusId: string | null, append: boolean): void {
    this.loading.set(true);
    this.listError.set('');
    const expectedTenant = this.session.tenantId();
    const generation = ++this.listGeneration;
    this.api.listBonuses(afterBonusId).subscribe({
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
        this.bonuses.set(append ? [...this.bonuses(), ...page.items] : page.items);
        this.nextAfterBonusId.set(page.next_after_bonus_id);
      },
      error: (error: unknown) => {
        if (generation !== this.listGeneration) {
          return;
        }
        this.loading.set(false);
        if (this.session.tenantId() !== expectedTenant) {
          this.listError.set('The tenant changed while bonuses were loading.');
          return;
        }
        this.listError.set(apiErrorMessage(error, 'Unable to list bonuses'));
      },
    });
  }

  private validatedPayload(): CreateAdminBonusRequest | null {
    const bonusId = this.form.bonusId.trim();
    const country = this.form.country.trim().toUpperCase();
    const requiredRoles = this.form.requiredRoles
      .split(',')
      .map((role) => role.trim())
      .filter(Boolean);
    if (!bonusId || bonusId.length > 160) {
      this.formError.set('Bonus ID must contain between 1 and 160 characters.');
      return null;
    }
    if (!COUNTRY.test(country)) {
      this.formError.set('Country must contain exactly two uppercase letters.');
      return null;
    }
    if (requiredRoles.length > 32 || requiredRoles.some((role) => !ROLE.test(role))) {
      this.formError.set('Roles must use lowercase role codes; at most 32 are allowed.');
      return null;
    }
    if (new Set(requiredRoles).size !== requiredRoles.length) {
      this.formError.set('Required roles cannot be repeated.');
      return null;
    }
    return {
      bonus_id: bonusId,
      country,
      required_roles: requiredRoles,
      active: this.form.active,
    };
  }

  private requireSession(): boolean {
    if (this.session.configured()) {
      return true;
    }
    this.listError.set('Configure the tenant and bearer token first.');
    return false;
  }

  private requireMutationAuthority(target: 'form' | 'list'): boolean {
    if (!this.requireSession()) {
      return false;
    }
    if (this.session.adminRole() === 'owner') {
      return true;
    }
    const message = 'Owner authority is required for bonus catalog mutations.';
    if (target === 'form') {
      this.formError.set(message);
    } else {
      this.listError.set(message);
    }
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
