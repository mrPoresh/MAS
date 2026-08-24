import { Component, computed, effect, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import { AdminPromotion, CreateAdminPromotionRequest } from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';

interface PromotionForm {
  promotionId: string;
  countries: string;
  language: string;
  name: string;
  description: string;
  enabled: boolean;
  activeFrom: string;
  activeUntil: string;
}

interface CreateAttempt {
  readonly semantic: string;
  readonly idempotencyKey: string;
}

interface ToggleAttempt {
  readonly promotionId: string;
  readonly enabled: boolean;
  readonly expectedRevision: number;
  readonly idempotencyKey: string;
}

const EMPTY_FORM = (): PromotionForm => ({
  promotionId: '',
  countries: 'PL',
  language: 'ru',
  name: '',
  description: '',
  enabled: true,
  activeFrom: '',
  activeUntil: '',
});

const COUNTRY = /^[A-Z]{2}$/;
const LANGUAGE = /^[a-z]{2}(?:-[A-Z]{2})?$/;

@Component({
  selector: 'mas-catalogs-page',
  standalone: true,
  imports: [FormsModule],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Tenant-scoped catalog</p>
        <h1>Promotions</h1>
        <p class="subtitle">
          The run path reads this catalog to answer promotion questions. A promotion is
          never rewritten in place; only its enable switch changes, and every change
          advances the revision.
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
        Promotion mutations require the server-authenticated Owner credential. Tester access is read-only.
      </p>
    }

    <div class="grid catalogs-layout">
      <section class="card" aria-labelledby="create-promotion-heading">
        <div class="card-header">
          <h2 id="create-promotion-heading">Create promotion</h2>
          <span class="pill">revision 1</span>
        </div>
        <form class="form-grid" (ngSubmit)="createPromotion()">
          <label class="wide" for="promotion-id">
            Promotion ID
            <input
              id="promotion-id"
              name="promotionId"
              autocomplete="off"
              [(ngModel)]="form.promotionId"
              placeholder="promo-welcome"
              required
            />
          </label>
          <label for="promotion-countries">
            Eligible countries (comma separated)
            <input
              id="promotion-countries"
              name="countries"
              autocomplete="off"
              [(ngModel)]="form.countries"
              (ngModelChange)="normalizeCountries()"
              placeholder="PL, DE"
              required
            />
          </label>
          <label for="promotion-language">
            Presentation language
            <input
              id="promotion-language"
              name="language"
              maxlength="5"
              [(ngModel)]="form.language"
              required
            />
          </label>
          <label class="wide" for="promotion-name">
            Display name
            <input
              id="promotion-name"
              name="name"
              autocomplete="off"
              [(ngModel)]="form.name"
              required
            />
          </label>
          <label class="wide" for="promotion-description">
            Description
            <textarea
              id="promotion-description"
              name="description"
              rows="3"
              [(ngModel)]="form.description"
              required
            ></textarea>
          </label>
          <label for="promotion-from">
            Active from (UTC)
            <input
              id="promotion-from"
              name="activeFrom"
              type="datetime-local"
              [(ngModel)]="form.activeFrom"
              required
            />
          </label>
          <label for="promotion-until">
            Active until (UTC, optional)
            <input
              id="promotion-until"
              name="activeUntil"
              type="datetime-local"
              [(ngModel)]="form.activeUntil"
            />
          </label>
          <label class="check wide" for="promotion-enabled">
            <input
              id="promotion-enabled"
              name="enabled"
              type="checkbox"
              [(ngModel)]="form.enabled"
            />
            Enabled
          </label>
          <div class="wide actions">
            <button
              class="btn primary"
              type="submit"
              [disabled]="saving() || !canMutate()"
            >
              {{ saving() ? 'Creating…' : 'Create promotion' }}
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

      <section class="card" aria-labelledby="saved-promotions-heading" aria-live="polite">
        <div class="card-header">
          <div>
            <h2 id="saved-promotions-heading">Catalog</h2>
            <small class="muted mono">{{ session.tenantId() || 'no tenant' }}</small>
          </div>
          <span class="pill">{{ promotions().length }} loaded</span>
        </div>

        @if (loading() && !promotions().length) {
          <div class="empty">Loading tenant promotions…</div>
        } @else if (!promotions().length) {
          <div class="empty">No promotions loaded for this tenant.</div>
        } @else {
          <div class="table-wrap">
            <table>
              <thead>
                <tr><th>Promotion</th><th>Eligibility</th><th>State</th></tr>
              </thead>
              <tbody>
                @for (promotion of promotions(); track promotion.promotion_id) {
                  <tr>
                    <td>
                      <strong>{{ promotion.presentations[0].name }}</strong><br />
                      <span class="mono muted">{{ promotion.promotion_id }}</span>
                      <div class="roles">
                        @for (item of promotion.presentations; track item.language) {
                          <span class="pill">{{ item.language }}</span>
                        }
                      </div>
                    </td>
                    <td>
                      <div class="roles">
                        @for (country of promotion.eligible_countries; track country) {
                          <span class="pill">{{ country }}</span>
                        }
                      </div>
                      <small class="muted">
                        from {{ promotion.active_from }}
                        @if (promotion.active_until) {
                          · until {{ promotion.active_until }}
                        }
                      </small>
                    </td>
                    <td>
                      <span
                        class="pill"
                        [class.good]="promotion.enabled"
                        [class.bad]="!promotion.enabled"
                      >
                        {{ promotion.enabled ? 'enabled' : 'disabled' }}
                      </span><br />
                      <small class="muted">revision {{ promotion.revision }}</small><br />
                      <button
                        class="btn ghost toggle"
                        type="button"
                        (click)="toggleEnabled(promotion)"
                        [disabled]="togglingId() === promotion.promotion_id || !canMutate()"
                      >
                        {{ promotion.enabled ? 'Disable' : 'Enable' }}
                      </button>
                    </td>
                  </tr>
                }
              </tbody>
            </table>
          </div>
          @if (nextAfterPromotionId()) {
            <button
              class="btn load-more"
              type="button"
              (click)="loadNextPage()"
              [disabled]="loading()"
            >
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
    .catalogs-layout { grid-template-columns: minmax(310px, .72fr) minmax(520px, 1.28fr); }
    .roles { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
    .load-more { width: 100%; margin-top: 14px; }
    .toggle { margin-top: 8px; }
    small { display: inline-block; margin-top: 5px; }
    textarea { resize: vertical; }
    @media (max-width: 1180px) { .catalogs-layout { grid-template-columns: 1fr; } }
  `,
})
export class CatalogsPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly canMutate = computed(
    () => this.session.configured() && this.session.adminRole() === 'owner',
  );
  readonly promotions = signal<readonly AdminPromotion[]>([]);
  readonly nextAfterPromotionId = signal<string | null>(null);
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
      this.promotions.set([]);
      this.nextAfterPromotionId.set(null);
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
    this.promotions.set([]);
    this.nextAfterPromotionId.set(null);
    this.loadPage(null, false);
  }

  loadNextPage(): void {
    const cursor = this.nextAfterPromotionId();
    if (cursor && !this.loading()) {
      this.loadPage(cursor, true);
    }
  }

  createPromotion(): void {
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
        idempotencyKey: mutationKey('promotion-create'),
      };
    }
    const attempt = this.createAttempt;
    const generation = ++this.saveGeneration;
    this.saving.set(true);
    this.api.createPromotion(payload, attempt.idempotencyKey).subscribe({
      next: (response) => {
        if (generation !== this.saveGeneration) {
          return;
        }
        this.saving.set(false);
        const promotion = response.promotion;
        if (
          this.session.tenantId() !== expectedTenant ||
          this.session.adminRole() !== 'owner' ||
          response.receipt.tenant_id !== expectedTenant ||
          response.receipt.target.tenant_id !== expectedTenant ||
          response.receipt.target.resource_kind !== 'promotion' ||
          response.receipt.target.resource_id !== payload.promotion_id ||
          response.receipt.operation !== 'create' ||
          response.receipt.idempotency_key !== attempt.idempotencyKey
        ) {
          this.createAttempt = null;
          this.formError.set('The API returned a receipt outside this authenticated mutation.');
          return;
        }
        if (response.receipt.status !== 'completed') {
          this.createAttempt = null;
          this.formError.set(`Promotion was not created: ${response.receipt.result_code}.`);
          this.loadFirstPage();
          return;
        }
        if (
          !promotion ||
          promotion.tenant_id !== expectedTenant ||
          promotion.promotion_id !== payload.promotion_id ||
          !sameValues(promotion.eligible_countries, payload.eligible_countries) ||
          !samePresentations(promotion.presentations, payload.presentations) ||
          promotion.enabled !== payload.enabled ||
          !sameInstant(promotion.active_from, payload.active_from) ||
          !sameInstant(promotion.active_until, payload.active_until) ||
          promotion.revision !== 1 ||
          response.receipt.before_revision !== 0 ||
          response.receipt.after_revision !== 1 ||
          !response.receipt.result_fingerprint
        ) {
          this.createAttempt = null;
          this.formError.set('The API returned a promotion that contradicts the create request.');
          return;
        }
        this.createAttempt = null;
        this.createdMessage.set(`Created ${promotion.promotion_id}.`);
        this.form = EMPTY_FORM();
        this.loadFirstPage();
      },
      error: (error: unknown) => {
        if (generation !== this.saveGeneration) {
          return;
        }
        this.saving.set(false);
        if (this.session.tenantId() !== expectedTenant) {
          this.formError.set('The tenant changed while the promotion was being created.');
          return;
        }
        this.formError.set(apiErrorMessage(error, 'Unable to create promotion'));
      },
    });
  }

  toggleEnabled(promotion: AdminPromotion): void {
    if (!this.requireMutationAuthority('list') || this.togglingId()) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    this.listError.set('');
    const desiredState = !promotion.enabled;
    if (
      !this.toggleAttempt ||
      this.toggleAttempt.promotionId !== promotion.promotion_id ||
      this.toggleAttempt.enabled !== desiredState ||
      this.toggleAttempt.expectedRevision !== promotion.revision
    ) {
      this.toggleAttempt = {
        promotionId: promotion.promotion_id,
        enabled: desiredState,
        expectedRevision: promotion.revision,
        idempotencyKey: mutationKey('promotion-enabled'),
      };
    }
    const attempt = this.toggleAttempt;
    const generation = ++this.toggleGeneration;
    this.togglingId.set(promotion.promotion_id);
    this.api
      .setPromotionEnabled(
        promotion.promotion_id,
        attempt.enabled,
        attempt.expectedRevision,
        attempt.idempotencyKey,
      )
      .subscribe({
      next: (response) => {
        if (generation !== this.toggleGeneration) {
          return;
        }
        this.togglingId.set(null);
        const updated = response.promotion;
        if (
          this.session.tenantId() !== expectedTenant ||
          this.session.adminRole() !== 'owner' ||
          response.receipt.tenant_id !== expectedTenant ||
          response.receipt.target.tenant_id !== expectedTenant ||
          response.receipt.target.resource_kind !== 'promotion' ||
          response.receipt.target.resource_id !== promotion.promotion_id ||
          response.receipt.operation !== 'set_enabled' ||
          response.receipt.idempotency_key !== attempt.idempotencyKey
        ) {
          this.toggleAttempt = null;
          this.listError.set('The API returned a receipt outside this authenticated mutation.');
          return;
        }
        if (response.receipt.status !== 'completed') {
          this.toggleAttempt = null;
          const message = `Promotion state was not changed: ${response.receipt.result_code}.`;
          this.loadFirstPage();
          this.listError.set(message);
          return;
        }
        if (
          !updated ||
          updated.tenant_id !== expectedTenant ||
          updated.promotion_id !== promotion.promotion_id ||
          !sameValues(updated.eligible_countries, promotion.eligible_countries) ||
          !samePresentations(updated.presentations, promotion.presentations) ||
          !sameInstant(updated.active_from, promotion.active_from) ||
          !sameInstant(updated.active_until, promotion.active_until) ||
          updated.enabled !== attempt.enabled ||
          updated.revision !== attempt.expectedRevision + 1 ||
          response.receipt.before_revision !== attempt.expectedRevision ||
          response.receipt.after_revision !== attempt.expectedRevision + 1 ||
          !response.receipt.result_fingerprint
        ) {
          this.toggleAttempt = null;
          this.listError.set('The API returned a promotion outside this tenant request.');
          return;
        }
        this.toggleAttempt = null;
        this.promotions.set(
          this.promotions().map((item) =>
            item.promotion_id === updated.promotion_id ? updated : item,
          ),
        );
      },
      error: (error: unknown) => {
        if (generation !== this.toggleGeneration) {
          return;
        }
        this.togglingId.set(null);
        if (this.session.tenantId() !== expectedTenant) {
          this.listError.set('The tenant changed while the promotion was being updated.');
          return;
        }
        this.listError.set(apiErrorMessage(error, 'Unable to change the promotion'));
      },
    });
  }

  normalizeCountries(): void {
    this.form.countries = this.form.countries.toUpperCase();
  }

  resetForm(): void {
    this.form = EMPTY_FORM();
    this.formError.set('');
    this.createdMessage.set('');
    this.createAttempt = null;
  }

  private loadPage(afterPromotionId: string | null, append: boolean): void {
    this.loading.set(true);
    this.listError.set('');
    const expectedTenant = this.session.tenantId();
    const generation = ++this.listGeneration;
    this.api.listPromotions(afterPromotionId).subscribe({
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
        this.promotions.set(append ? [...this.promotions(), ...page.items] : page.items);
        this.nextAfterPromotionId.set(page.next_after_promotion_id);
      },
      error: (error: unknown) => {
        if (generation !== this.listGeneration) {
          return;
        }
        this.loading.set(false);
        if (this.session.tenantId() !== expectedTenant) {
          this.listError.set('The tenant changed while promotions were loading.');
          return;
        }
        this.listError.set(apiErrorMessage(error, 'Unable to list promotions'));
      },
    });
  }

  private validatedPayload(): CreateAdminPromotionRequest | null {
    const promotionId = this.form.promotionId.trim();
    const countries = this.form.countries
      .split(',')
      .map((country) => country.trim().toUpperCase())
      .filter(Boolean);
    const language = this.form.language.trim();
    const name = this.form.name.trim();
    const description = this.form.description.trim();

    if (!promotionId) {
      this.formError.set('Enter a promotion identifier.');
      return null;
    }
    if (!countries.length || countries.some((country) => !COUNTRY.test(country))) {
      this.formError.set('Each country must contain exactly two letters.');
      return null;
    }
    if (new Set(countries).size !== countries.length) {
      this.formError.set('Countries cannot be repeated.');
      return null;
    }
    if (!LANGUAGE.test(language)) {
      this.formError.set('Language must look like "ru" or "pt-BR".');
      return null;
    }
    if (!name || !description) {
      this.formError.set('Both a display name and a description are required.');
      return null;
    }
    const activeFrom = toUtcInstant(this.form.activeFrom);
    if (!activeFrom) {
      this.formError.set('Enter a valid "active from" date and time.');
      return null;
    }
    const activeUntil = this.form.activeUntil ? toUtcInstant(this.form.activeUntil) : null;
    if (this.form.activeUntil && !activeUntil) {
      this.formError.set('Enter a valid "active until" date and time.');
      return null;
    }
    if (activeUntil && activeUntil <= activeFrom) {
      this.formError.set('"Active until" must be after "active from".');
      return null;
    }
    return {
      promotion_id: promotionId,
      eligible_countries: countries,
      presentations: [{ language, name, description }],
      enabled: this.form.enabled,
      active_from: activeFrom,
      active_until: activeUntil,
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
    const message = 'Owner authority is required for promotion mutations.';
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

function samePresentations(
  left: AdminPromotion['presentations'],
  right: AdminPromotion['presentations'],
): boolean {
  return JSON.stringify(left) === JSON.stringify(right);
}

function sameInstant(left: string | null, right: string | null): boolean {
  if (left === null || right === null) {
    return left === right;
  }
  const leftTime = Date.parse(left);
  const rightTime = Date.parse(right);
  return Number.isFinite(leftTime) && leftTime === rightTime;
}

let mutationSequence = 0;

function mutationKey(prefix: string): string {
  mutationSequence += 1;
  const random = globalThis.crypto?.randomUUID?.();
  return random
    ? `${prefix}-${random}`
    : `${prefix}-${Date.now().toString(36)}-${mutationSequence.toString(36)}`;
}

function toUtcInstant(localValue: string): string | null {
  if (!localValue) {
    return null;
  }
  // The control yields wall-clock text without a zone. The backend refuses a naive
  // instant, so read it as UTC rather than silently applying the browser offset.
  const parsed = new Date(`${localValue}Z`);
  if (Number.isNaN(parsed.getTime())) {
    return null;
  }
  return parsed.toISOString();
}
