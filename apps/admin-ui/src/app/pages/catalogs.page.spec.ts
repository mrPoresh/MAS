import { TestBed } from '@angular/core/testing';
import { of, Subject, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminConfigOperation,
  AdminConfigReceiptStatus,
  AdminPromotion,
  AdminPromotionMutationResponse,
  AdminPromotionPage,
  CreateAdminPromotionRequest,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { CatalogsPage } from './catalogs.page';

const PROMOTION: AdminPromotion = {
  tenant_id: 'tenant-a',
  promotion_id: 'promo-welcome',
  eligible_countries: ['PL', 'DE'],
  presentations: [
    { language: 'ru', name: 'Приветственный бонус', description: 'Для новых игроков.' },
  ],
  enabled: true,
  active_from: '2026-08-17T12:00:00Z',
  active_until: null,
  revision: 1,
};

const PAGE: AdminPromotionPage = {
  tenant_id: 'tenant-a',
  items: [PROMOTION],
  next_after_promotion_id: null,
};

function outcome(
  operation: AdminConfigOperation,
  idempotencyKey: string,
  promotion: AdminPromotion | null,
  status: AdminConfigReceiptStatus = 'completed',
  expectedRevision = operation === 'create' ? 0 : 1,
): AdminPromotionMutationResponse {
  return {
    receipt: {
      schema_version: '1.0',
      receipt_id: `receipt-${idempotencyKey}`,
      tenant_id: 'tenant-a',
      command_ref: {
        schema_version: '1.0',
        artifact_id: `command-${idempotencyKey}`,
        artifact_kind: 'admin_config_command',
        tenant_id: 'tenant-a',
        fingerprint: 'a'.repeat(64),
      },
      operation,
      target: {
        schema_version: '1.0',
        tenant_id: 'tenant-a',
        resource_kind: 'promotion',
        resource_id: promotion?.promotion_id ?? 'promo-welcome',
      },
      idempotency_key: idempotencyKey,
      status,
      before_revision: expectedRevision,
      after_revision: status === 'completed' ? expectedRevision + 1 : expectedRevision,
      result_fingerprint: status === 'completed' ? 'b'.repeat(64) : null,
      result_code:
        status === 'completed' ? 'promotion_mutation_completed' : 'promotion_revision_stale',
      completed_at: '2026-08-24T12:00:00Z',
    },
    promotion,
  };
}

function form(overrides: Partial<CatalogsPage['form']> = {}): CatalogsPage['form'] {
  return {
    promotionId: 'promo-summer',
    countries: 'pl, de',
    language: 'ru',
    name: 'Летняя акция',
    description: 'Описание акции.',
    enabled: true,
    activeFrom: '2026-09-01T10:00',
    activeUntil: '',
    ...overrides,
  };
}

describe('CatalogsPage', () => {
  const listPromotions = vi.fn((_cursor: string | null) => of(PAGE));
  const createPromotion = vi.fn(
    (payload: CreateAdminPromotionRequest, idempotencyKey: string) =>
      of(outcome('create', idempotencyKey, fromPayload(payload))),
  );
  const setPromotionEnabled = vi.fn(
    (_id: string, enabled: boolean, expectedRevision: number, idempotencyKey: string) =>
      of(
        outcome(
          'set_enabled',
          idempotencyKey,
          { ...PROMOTION, enabled, revision: expectedRevision + 1 },
          'completed',
          expectedRevision,
        ),
      ),
  );

  beforeEach(() => {
    listPromotions.mockReset();
    listPromotions.mockReturnValue(of(PAGE));
    createPromotion.mockReset();
    createPromotion.mockImplementation(
      (payload: CreateAdminPromotionRequest, idempotencyKey: string) =>
        of(outcome('create', idempotencyKey, fromPayload(payload))),
    );
    setPromotionEnabled.mockReset();
    setPromotionEnabled.mockImplementation(
      (_id: string, enabled: boolean, expectedRevision: number, idempotencyKey: string) =>
        of(
          outcome(
            'set_enabled',
            idempotencyKey,
            { ...PROMOTION, enabled, revision: expectedRevision + 1 },
            'completed',
            expectedRevision,
          ),
        ),
    );
    TestBed.configureTestingModule({
      imports: [CatalogsPage],
      providers: [
        {
          provide: AdminApiService,
          useValue: { listPromotions, createPromotion, setPromotionEnabled },
        },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('creates only after an exact completed receipt', () => {
    const page = configured();
    expect(listPromotions).toHaveBeenCalledWith(null);
    expect(page.promotions()).toEqual([PROMOTION]);
    page.form = form();

    page.createPromotion();

    expect(createPromotion).toHaveBeenCalledOnce();
    const [payload, idempotencyKey] = createPromotion.mock.calls[0];
    expect(payload).toEqual({
      promotion_id: 'promo-summer',
      eligible_countries: ['PL', 'DE'],
      presentations: [
        { language: 'ru', name: 'Летняя акция', description: 'Описание акции.' },
      ],
      enabled: true,
      active_from: '2026-09-01T10:00:00.000Z',
      active_until: null,
    });
    expect(idempotencyKey).toMatch(/^promotion-create-/);
    expect(page.createdMessage()).toBe('Created promo-summer.');
  });

  it('sends the expected revision and accepts only a completed CAS receipt', () => {
    const page = configured();
    page.toggleEnabled(PROMOTION);

    expect(setPromotionEnabled).toHaveBeenCalledOnce();
    const [id, enabled, expectedRevision, idempotencyKey] =
      setPromotionEnabled.mock.calls[0];
    expect([id, enabled, expectedRevision]).toEqual(['promo-welcome', false, 1]);
    expect(idempotencyKey).toMatch(/^promotion-enabled-/);
    expect(page.promotions()[0]).toMatchObject({ enabled: false, revision: 2 });
  });

  it('does not treat a durable stale receipt as success and refreshes', () => {
    setPromotionEnabled.mockImplementationOnce(
      (_id: string, _enabled: boolean, revision: number, key: string) =>
        of(outcome('set_enabled', key, PROMOTION, 'rejected_stale', revision)),
    );
    const page = configured();
    listPromotions.mockClear();

    page.toggleEnabled(PROMOTION);

    expect(page.listError()).toContain('promotion_revision_stale');
    expect(page.promotions()).toEqual([PROMOTION]);
    expect(listPromotions).toHaveBeenCalledWith(null);
  });

  it('reuses stable keys after unknown create and toggle outcomes', () => {
    createPromotion.mockReturnValueOnce(throwError(() => new Error('network')));
    const page = configured();
    page.form = form();
    page.createPromotion();
    const firstCreateKey = createPromotion.mock.calls[0][1];
    page.createPromotion();
    expect(createPromotion.mock.calls[1][1]).toBe(firstCreateKey);

    setPromotionEnabled.mockReturnValueOnce(throwError(() => new Error('network')));
    page.promotions.set([PROMOTION]);
    page.toggleEnabled(PROMOTION);
    const firstToggleKey = setPromotionEnabled.mock.calls[0][3];
    page.toggleEnabled(PROMOTION);
    expect(setPromotionEnabled.mock.calls[1][3]).toBe(firstToggleKey);
  });

  it('fails closed on cross-tenant pages and receipts', () => {
    listPromotions.mockReturnValueOnce(
      of({ ...PAGE, items: [{ ...PROMOTION, tenant_id: 'tenant-b' }] }),
    );
    const page = configured();
    expect(page.promotions()).toEqual([]);

    page.promotions.set([PROMOTION]);
    setPromotionEnabled.mockImplementationOnce(
      (_id: string, enabled: boolean, revision: number, key: string) => {
        const response = outcome(
          'set_enabled',
          key,
          { ...PROMOTION, enabled, revision: revision + 1 },
          'completed',
          revision,
        );
        return of({ ...response, receipt: { ...response.receipt, tenant_id: 'tenant-b' } });
      },
    );
    page.toggleEnabled(PROMOTION);
    expect(page.promotions()).toEqual([PROMOTION]);
    expect(page.listError()).toContain('receipt outside');
  });

  it('ignores a stale mutation response after the tenant changes', () => {
    const pending = new Subject<AdminPromotionMutationResponse>();
    setPromotionEnabled.mockReturnValueOnce(pending);
    const fixture = configuredFixture();
    const page = fixture.componentInstance;
    page.toggleEnabled(PROMOTION);

    const tenantBPromotion = { ...PROMOTION, tenant_id: 'tenant-b' };
    listPromotions.mockReturnValueOnce(
      of({
        tenant_id: 'tenant-b',
        items: [tenantBPromotion],
        next_after_promotion_id: null,
      }),
    );
    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    fixture.detectChanges();
    pending.next(outcome('set_enabled', 'stale-key', PROMOTION));

    expect(page.promotions()).toEqual([tenantBPromotion]);
  });

  it('keeps tester access read-only', () => {
    const page = configuredFixture('tester').componentInstance;
    page.form = form();

    page.createPromotion();
    page.toggleEnabled(PROMOTION);

    expect(createPromotion).not.toHaveBeenCalled();
    expect(setPromotionEnabled).not.toHaveBeenCalled();
    expect(page.formError()).toContain('Owner authority');
  });

  it('refuses invalid windows, duplicate countries, and malformed language locally', () => {
    const page = configured();
    for (const invalid of [
      form({ activeUntil: '2026-08-01T10:00' }),
      form({ countries: 'PL, PL' }),
      form({ language: 'russian' }),
    ]) {
      page.form = invalid;
      page.createPromotion();
    }
    expect(createPromotion).not.toHaveBeenCalled();
  });

  function configured(): CatalogsPage {
    return configuredFixture().componentInstance;
  }

  function configuredFixture(role: 'tester' | 'owner' = 'owner') {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    session.setAdminRole(role);
    const fixture = TestBed.createComponent(CatalogsPage);
    fixture.detectChanges();
    return fixture;
  }
});

function fromPayload(payload: CreateAdminPromotionRequest): AdminPromotion {
  return {
    tenant_id: 'tenant-a',
    promotion_id: payload.promotion_id,
    eligible_countries: payload.eligible_countries,
    presentations: payload.presentations,
    enabled: payload.enabled,
    active_from: withoutFractionalSeconds(payload.active_from),
    active_until:
      payload.active_until === null ? null : withoutFractionalSeconds(payload.active_until),
    revision: 1,
  };
}

function withoutFractionalSeconds(value: string): string {
  return value.replace('.000Z', 'Z');
}
