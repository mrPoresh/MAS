import { HttpClient, provideHttpClient, withInterceptors } from '@angular/common/http';
import {
  HttpTestingController,
  provideHttpClientTesting,
} from '@angular/common/http/testing';
import { TestBed } from '@angular/core/testing';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { MemoryStorage } from '../testing/memory-storage';
import { adminContextInterceptor } from './admin-context.interceptor';
import { AdminSessionService, SESSION_STORAGE } from './admin-session.service';
import { RUNTIME_CONFIG } from './runtime-config';

describe('adminContextInterceptor', () => {
  let http: HttpTestingController;
  let client: HttpClient;
  let session: AdminSessionService;

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(withInterceptors([adminContextInterceptor])),
        provideHttpClientTesting(),
        { provide: RUNTIME_CONFIG, useValue: { apiBaseUrl: '/api' } },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    client = TestBed.inject(HttpClient);
    session = TestBed.inject(AdminSessionService);
  });

  afterEach(() => http.verify());

  it('adds bearer and tenant headers to API requests', () => {
    session.setBearerToken('token-value');
    session.setTenant('tenant-a');

    client.get('/api/health/live').subscribe();

    const request = http.expectOne('/api/health/live');
    expect(request.request.headers.get('Authorization')).toBe('Bearer token-value');
    expect(request.request.headers.get('X-MAS-Tenant-ID')).toBe('tenant-a');
    expect(request.request.headers.has('X-MAS-Admin-Role')).toBe(false);
    expect(request.request.headers.has('X-MAS-Admin-Actor-ID')).toBe(false);
    request.flush({ status: 'ok' });
  });

  it('keeps the selected presentation role out of the authority boundary', () => {
    session.setBearerToken('token-value');
    session.setTenant('tenant-a');
    session.setAdminRole('owner');

    client.post('/api/v1/admin/scenario-editor/publish', {}).subscribe();

    const request = http.expectOne('/api/v1/admin/scenario-editor/publish');
    expect(session.adminRole()).toBe('owner');
    expect(request.request.headers.has('X-MAS-Admin-Role')).toBe(false);
    expect(request.request.headers.has('X-MAS-Admin-Actor-ID')).toBe(false);
    expect(request.request.body).not.toHaveProperty('role');
    request.flush({ receipt: null, version: null });
  });

  it('uses the dedicated ingress credential only for ingress routes', () => {
    session.setBearerToken('admin-token');
    session.setIngressBearerToken('ingress-token');
    session.setTenant('tenant-a');

    client.post('/api/v1/ingress/messages', {}).subscribe();
    const ingress = http.expectOne('/api/v1/ingress/messages');
    expect(ingress.request.headers.get('Authorization')).toBe('Bearer ingress-token');
    expect(ingress.request.headers.get('X-MAS-Tenant-ID')).toBe('tenant-a');
    ingress.flush({ disposition: 'accepted' });

    client.get('/api/v1/admin/users').subscribe();
    const admin = http.expectOne('/api/v1/admin/users');
    expect(admin.request.headers.get('Authorization')).toBe('Bearer admin-token');
    admin.flush({ tenant_id: 'tenant-a', items: [], next_after_user_id: null });
  });

  it('does not leak session headers outside the configured API base', () => {
    session.setBearerToken('token-value');
    session.setTenant('tenant-a');

    client.get('/runtime-config.json').subscribe();

    const request = http.expectOne('/runtime-config.json');
    expect(request.request.headers.has('Authorization')).toBe(false);
    expect(request.request.headers.has('X-MAS-Tenant-ID')).toBe(false);
    expect(request.request.headers.has('X-MAS-Admin-Role')).toBe(false);
    expect(request.request.headers.has('X-MAS-Admin-Actor-ID')).toBe(false);
    request.flush({ apiBaseUrl: '/api' });
  });
});
