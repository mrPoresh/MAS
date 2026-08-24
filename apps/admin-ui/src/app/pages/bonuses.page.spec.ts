import { TestBed } from '@angular/core/testing';
import { of, Subject, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminBonus,
  AdminBonusMutationResponse,
  AdminBonusPage,
  AdminConfigOperation,
  AdminConfigReceiptStatus,
  CreateAdminBonusRequest,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { BonusesPage } from './bonuses.page';

const BONUS: AdminBonus = {
  tenant_id: 'tenant-a',
  bonus_id: 'welcome-bonus',
  country: 'PL',
  required_roles: ['vip'],
  active: true,
  revision: 1,
};

const PAGE: AdminBonusPage = {
  tenant_id: 'tenant-a',
  items: [BONUS],
  next_after_bonus_id: null,
};

function outcome(
  operation: AdminConfigOperation,
  idempotencyKey: string,
  bonus: AdminBonus | null,
  status: AdminConfigReceiptStatus = 'completed',
): AdminBonusMutationResponse {
  const before = operation === 'create' ? 0 : 1;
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
        resource_kind: 'bonus',
        resource_id: bonus?.bonus_id ?? 'welcome-bonus',
      },
      idempotency_key: idempotencyKey,
      status,
      before_revision: before,
      after_revision: status === 'completed' ? before + 1 : before,
      result_fingerprint: status === 'completed' ? 'b'.repeat(64) : null,
      result_code:
        status === 'completed' ? 'bonus_mutation_completed' : 'bonus_revision_stale',
      completed_at: '2026-08-24T12:00:00Z',
    },
    bonus,
  };
}

describe('BonusesPage', () => {
  const listBonuses = vi.fn((_cursor: string | null) => of(PAGE));
  const createBonus = vi.fn(
    (payload: CreateAdminBonusRequest, idempotencyKey: string) =>
      of(
        outcome('create', idempotencyKey, {
          ...BONUS,
          bonus_id: payload.bonus_id,
          country: payload.country,
          required_roles: payload.required_roles,
          active: payload.active,
        }),
      ),
  );
  const setBonusActive = vi.fn(
    (_id: string, active: boolean, expectedRevision: number, idempotencyKey: string) =>
      of(
        outcome('set_active', idempotencyKey, {
          ...BONUS,
          active,
          revision: expectedRevision + 1,
        }),
      ),
  );

  beforeEach(() => {
    listBonuses.mockReset();
    listBonuses.mockReturnValue(of(PAGE));
    createBonus.mockReset();
    createBonus.mockImplementation(
      (payload: CreateAdminBonusRequest, idempotencyKey: string) =>
        of(
          outcome('create', idempotencyKey, {
            ...BONUS,
            bonus_id: payload.bonus_id,
            country: payload.country,
            required_roles: payload.required_roles,
            active: payload.active,
          }),
        ),
    );
    setBonusActive.mockReset();
    setBonusActive.mockImplementation(
      (_id: string, active: boolean, expectedRevision: number, idempotencyKey: string) =>
        of(
          outcome('set_active', idempotencyKey, {
            ...BONUS,
            active,
            revision: expectedRevision + 1,
          }),
        ),
    );
    TestBed.configureTestingModule({
      imports: [BonusesPage],
      providers: [
        {
          provide: AdminApiService,
          useValue: { listBonuses, createBonus, setBonusActive },
        },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('loads only the current tenant page on first render', () => {
    const page = configured();
    expect(listBonuses).toHaveBeenCalledWith(null);
    expect(page.bonuses()).toEqual([BONUS]);
  });

  it('creates only after an exact completed receipt', () => {
    const page = configured();
    page.form = {
      bonusId: 'summer-bonus',
      country: 'pl',
      requiredRoles: 'vip, verified',
      active: true,
    };

    page.createBonus();

    expect(createBonus).toHaveBeenCalledOnce();
    const [payload, idempotencyKey] = createBonus.mock.calls[0];
    expect(payload).toEqual({
      bonus_id: 'summer-bonus',
      country: 'PL',
      required_roles: ['vip', 'verified'],
      active: true,
    });
    expect(idempotencyKey).toMatch(/^bonus-create-/);
    expect(page.createdMessage()).toBe('Created summer-bonus.');
  });

  it('sends expected revision and accepts only a completed CAS receipt', () => {
    const page = configured();
    page.toggleActive(BONUS);

    expect(setBonusActive).toHaveBeenCalledOnce();
    const [id, active, expectedRevision, idempotencyKey] = setBonusActive.mock.calls[0];
    expect([id, active, expectedRevision]).toEqual(['welcome-bonus', false, 1]);
    expect(idempotencyKey).toMatch(/^bonus-active-/);
    expect(page.bonuses()[0]).toMatchObject({ active: false, revision: 2 });
  });

  it('does not treat a durable stale receipt as success and refreshes', () => {
    setBonusActive.mockImplementationOnce(
      (_id: string, _active: boolean, _revision: number, key: string) =>
        of(outcome('set_active', key, BONUS, 'rejected_stale')),
    );
    const page = configured();
    listBonuses.mockClear();

    page.toggleActive(BONUS);

    expect(page.listError()).toContain('bonus_revision_stale');
    expect(page.bonuses()).toEqual([BONUS]);
    expect(listBonuses).toHaveBeenCalledWith(null);
  });

  it('reuses the same idempotency key after an unknown network outcome', () => {
    createBonus.mockReturnValueOnce(throwError(() => new Error('network')));
    const page = configured();
    page.form = {
      bonusId: 'summer-bonus',
      country: 'PL',
      requiredRoles: '',
      active: true,
    };

    page.createBonus();
    const firstKey = createBonus.mock.calls[0][1];
    page.createBonus();
    const secondKey = createBonus.mock.calls[1][1];

    expect(secondKey).toBe(firstKey);
    expect(page.createdMessage()).toBe('Created summer-bonus.');
  });

  it('fails closed on a cross-tenant receipt or page', () => {
    listBonuses.mockReturnValueOnce(
      of({ ...PAGE, items: [{ ...BONUS, tenant_id: 'tenant-b' }] }),
    );
    const page = configured();
    expect(page.bonuses()).toEqual([]);

    page.bonuses.set([BONUS]);
    setBonusActive.mockImplementationOnce(
      (_id: string, active: boolean, revision: number, key: string) => {
        const response = outcome('set_active', key, {
          ...BONUS,
          active,
          revision: revision + 1,
        });
        return of({
          ...response,
          receipt: { ...response.receipt, tenant_id: 'tenant-b' },
        });
      },
    );
    page.toggleActive(BONUS);
    expect(page.bonuses()).toEqual([BONUS]);
    expect(page.listError()).toContain('receipt outside');
  });

  it('ignores stale mutation responses after tenant changes', () => {
    const pending = new Subject<AdminBonusMutationResponse>();
    setBonusActive.mockReturnValueOnce(pending);
    const fixture = configuredFixture();
    const page = fixture.componentInstance;
    page.toggleActive(BONUS);

    const tenantBRecord = { ...BONUS, tenant_id: 'tenant-b' };
    listBonuses.mockReturnValueOnce(
      of({ tenant_id: 'tenant-b', items: [tenantBRecord], next_after_bonus_id: null }),
    );
    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    fixture.detectChanges();
    pending.next(outcome('set_active', 'stale-key', { ...BONUS, active: false, revision: 2 }));

    expect(page.bonuses()).toEqual([tenantBRecord]);
  });

  it('keeps tester access read-only', () => {
    const fixture = configuredFixture('tester');
    const page = fixture.componentInstance;
    page.form = {
      bonusId: 'summer-bonus',
      country: 'PL',
      requiredRoles: '',
      active: true,
    };

    page.createBonus();
    page.toggleActive(BONUS);

    expect(createBonus).not.toHaveBeenCalled();
    expect(setBonusActive).not.toHaveBeenCalled();
    expect(page.formError()).toContain('Owner authority');
  });

  it('rejects duplicate malformed and over-limit roles locally', () => {
    const page = configured();
    for (const requiredRoles of [
      'vip, vip',
      'VIP',
      Array.from({ length: 33 }, (_, index) => `role-${index}`).join(','),
    ]) {
      page.form = {
        bonusId: 'summer-bonus',
        country: 'PL',
        requiredRoles,
        active: true,
      };
      page.createBonus();
    }
    expect(createBonus).not.toHaveBeenCalled();
  });

  function configured(): BonusesPage {
    return configuredFixture().componentInstance;
  }

  function configuredFixture(role: 'tester' | 'owner' = 'owner') {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    session.setAdminRole(role);
    const fixture = TestBed.createComponent(BonusesPage);
    fixture.detectChanges();
    return fixture;
  }
});
