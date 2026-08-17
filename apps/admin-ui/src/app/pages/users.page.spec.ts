import { TestBed } from '@angular/core/testing';
import { of } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminUser,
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

describe('UsersPage', () => {
  const listUsers = vi.fn((_cursor: string | null) => of(PAGE));
  const createUser = vi.fn((_payload: CreateAdminUserRequest) => of(USER));

  beforeEach(() => {
    listUsers.mockClear();
    createUser.mockClear();
    TestBed.configureTestingModule({
      imports: [UsersPage],
      providers: [
        { provide: AdminApiService, useValue: { listUsers, createUser } },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('loads the exact tenant page and sends decimal strings with parsed roles', () => {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    const fixture = TestBed.createComponent(UsersPage);
    fixture.detectChanges();
    const page = fixture.componentInstance;

    expect(listUsers).toHaveBeenCalledWith(null);
    expect(page.users()).toEqual([USER]);

    page.form = {
      email: 'new@example.test',
      country: 'de',
      roles: 'vip, bonus_req',
      turnover: '42.50',
      totalDeposit: '10.00',
      isActive: true,
    };
    page.createUser();

    expect(createUser).toHaveBeenCalledWith({
      email: 'new@example.test',
      country: 'DE',
      roles: ['vip', 'bonus_req'],
      turnover: '42.50',
      total_deposit: '10.00',
      is_active: true,
    });
  });
});
