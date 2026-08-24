import { TestBed } from '@angular/core/testing';
import { of, Subject, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminConfigReceiptStatus,
  AdminUser,
  AdminUserMutationResponse,
  AdminUserPage,
  CreateAdminUserRequest,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { UsersPage } from './users.page';

const USER: AdminUser = {
  tenant_id: 'tenant-a',
  user_id: 'user-1',
  email: 'user@example.test',
  country: 'PL',
  roles: ['vip'],
  turnover: '1200.00',
  total_deposit: '250.00',
  is_active: true,
  revision: 1,
  created_at: '2026-08-17T12:00:00Z',
  updated_at: '2026-08-17T12:00:00Z',
};

const PAGE: AdminUserPage = {
  tenant_id: 'tenant-a',
  items: [USER],
  next_after_user_id: null,
};

function outcome(
  idempotencyKey: string,
  user: AdminUser | null,
  status: AdminConfigReceiptStatus = 'completed',
): AdminUserMutationResponse {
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
      operation: 'create',
      target: {
        schema_version: '1.0',
        tenant_id: 'tenant-a',
        resource_kind: 'user',
        resource_id: user?.user_id ?? 'user-1',
      },
      idempotency_key: idempotencyKey,
      status,
      before_revision: 0,
      after_revision: status === 'completed' ? 1 : 0,
      result_fingerprint: status === 'completed' ? 'b'.repeat(64) : null,
      result_code: status === 'completed' ? 'user_mutation_completed' : 'user_email_exists',
      completed_at: '2026-08-24T12:00:00Z',
    },
    user,
  };
}

describe('UsersPage', () => {
  const listUsers = vi.fn((_cursor: string | null) => of(PAGE));
  const createUser = vi.fn(
    (payload: CreateAdminUserRequest, idempotencyKey: string) =>
      of(outcome(idempotencyKey, userFromPayload(payload))),
  );

  beforeEach(() => {
    listUsers.mockReset();
    listUsers.mockReturnValue(of(PAGE));
    createUser.mockReset();
    createUser.mockImplementation(
      (payload: CreateAdminUserRequest, idempotencyKey: string) =>
        of(outcome(idempotencyKey, userFromPayload(payload))),
    );
    TestBed.configureTestingModule({
      imports: [UsersPage],
      providers: [
        { provide: AdminApiService, useValue: { listUsers, createUser } },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('creates only after an exact completed receipt', () => {
    const page = configured();
    expect(listUsers).toHaveBeenCalledWith(null);
    expect(page.users()).toEqual([USER]);
    page.form = validForm();

    page.createUser();

    expect(createUser).toHaveBeenCalledOnce();
    const [payload, idempotencyKey] = createUser.mock.calls[0];
    expect(payload).toEqual({
      email: 'new@example.test',
      country: 'DE',
      roles: ['vip', 'bonus_req'],
      turnover: '42.50',
      total_deposit: '10.00',
      is_active: true,
    });
    expect(idempotencyKey).toMatch(/^user-create-/);
    expect(page.createdMessage()).toContain('new@example.test');
  });

  it('does not treat a durable rejected receipt as success and refreshes', () => {
    createUser.mockImplementationOnce(
      (_payload: CreateAdminUserRequest, key: string) => of(outcome(key, null, 'failed')),
    );
    const page = configured();
    listUsers.mockClear();
    page.form = validForm();

    page.createUser();

    expect(page.createdMessage()).toBe('');
    expect(page.formError()).toContain('user_email_exists');
    expect(listUsers).toHaveBeenCalledWith(null);
  });

  it('reuses the same idempotency key after an unknown network outcome', () => {
    createUser.mockReturnValueOnce(throwError(() => new Error('network')));
    const page = configured();
    page.form = validForm();

    page.createUser();
    const firstKey = createUser.mock.calls[0][1];
    page.createUser();

    expect(createUser.mock.calls[1][1]).toBe(firstKey);
    expect(page.createdMessage()).toContain('new@example.test');
  });

  it('fails closed on cross-tenant pages and receipts', () => {
    listUsers.mockReturnValueOnce(of({ ...PAGE, items: [{ ...USER, tenant_id: 'tenant-b' }] }));
    const page = configured();
    expect(page.users()).toEqual([]);

    page.form = validForm();
    createUser.mockImplementationOnce((payload: CreateAdminUserRequest, key: string) => {
      const response = outcome(key, userFromPayload(payload));
      return of({ ...response, receipt: { ...response.receipt, tenant_id: 'tenant-b' } });
    });
    page.createUser();
    expect(page.createdMessage()).toBe('');
    expect(page.formError()).toContain('receipt outside');
  });

  it('ignores a stale mutation response after the tenant changes', () => {
    const pending = new Subject<AdminUserMutationResponse>();
    createUser.mockReturnValueOnce(pending);
    const fixture = configuredFixture();
    const page = fixture.componentInstance;
    page.form = validForm();
    page.createUser();

    const tenantBUser = { ...USER, tenant_id: 'tenant-b' };
    listUsers.mockReturnValueOnce(
      of({ tenant_id: 'tenant-b', items: [tenantBUser], next_after_user_id: null }),
    );
    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    fixture.detectChanges();
    pending.next(outcome('stale-key', USER));

    expect(page.users()).toEqual([tenantBUser]);
    expect(page.createdMessage()).toBe('');
  });

  it('keeps tester access read-only', () => {
    const page = configuredFixture('tester').componentInstance;
    page.form = validForm();

    page.createUser();

    expect(createUser).not.toHaveBeenCalled();
    expect(page.formError()).toContain('Owner authority');
  });

  function validForm(): UsersPage['form'] {
    return {
      email: 'new@example.test',
      country: 'de',
      roles: 'vip, bonus_req',
      turnover: '42.50',
      totalDeposit: '10.00',
      isActive: true,
    };
  }

  function configured(): UsersPage {
    return configuredFixture().componentInstance;
  }

  function configuredFixture(role: 'tester' | 'owner' = 'owner') {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    session.setAdminRole(role);
    const fixture = TestBed.createComponent(UsersPage);
    fixture.detectChanges();
    return fixture;
  }
});

function userFromPayload(payload: CreateAdminUserRequest): AdminUser {
  return {
    ...USER,
    email: payload.email,
    country: payload.country,
    roles: payload.roles,
    turnover: payload.turnover,
    total_deposit: payload.total_deposit,
    is_active: payload.is_active,
  };
}
