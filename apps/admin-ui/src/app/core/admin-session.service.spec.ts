import { TestBed } from '@angular/core/testing';
import { beforeEach, describe, expect, it } from 'vitest';

import { MemoryStorage } from '../testing/memory-storage';
import { AdminSessionService, SESSION_STORAGE } from './admin-session.service';

describe('AdminSessionService', () => {
  let storage: MemoryStorage;
  let service: AdminSessionService;

  beforeEach(() => {
    storage = new MemoryStorage();
    TestBed.configureTestingModule({
      providers: [{ provide: SESSION_STORAGE, useValue: storage }],
    });
    service = TestBed.inject(AdminSessionService);
  });

  it('keeps separate Admin and ingress credentials only in the injected tab session', () => {
    service.setBearerToken('admin-secret-token');
    service.setIngressBearerToken('ingress-secret-token');
    service.setTenant('tenant-a');

    expect(service.configured()).toBe(true);
    expect(service.ingressConfigured()).toBe(true);
    expect(service.liveChatConfigured()).toBe(true);
    expect(storage.getItem('mas.admin.bearer')).toBe('admin-secret-token');
    expect(storage.getItem('mas.ingress.bearer')).toBe('ingress-secret-token');
    expect(storage.getItem('mas.admin.tenant')).toBe('tenant-a');
    expect(service.adminRole()).toBe('tester');
  });

  it('persists only a bounded tester or owner role and defaults closed', () => {
    expect(service.adminRole()).toBe('tester');

    service.setAdminRole('owner');

    expect(service.adminRole()).toBe('owner');
    expect(storage.getItem('mas.admin.role')).toBe('owner');
    expect(() => service.setAdminRole('administrator' as never)).toThrow(
      'Admin role must be tester or owner',
    );
    expect(service.adminRole()).toBe('owner');
  });

  it('clears all session material', () => {
    service.setBearerToken('secret-token');
    service.setIngressBearerToken('ingress-secret-token');
    service.setTenant('tenant-a');
    service.clear();

    expect(service.configured()).toBe(false);
    expect(service.bearerToken()).toBe('');
    expect(service.ingressBearerToken()).toBe('');
    expect(service.adminRole()).toBe('tester');
    expect(storage.length).toBe(0);
  });
});
