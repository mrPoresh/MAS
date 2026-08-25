import { Injectable, InjectionToken, computed, inject, signal } from '@angular/core';

const TOKEN_KEY = 'mas.admin.bearer';
const INGRESS_TOKEN_KEY = 'mas.ingress.bearer';
const TENANT_KEY = 'mas.admin.tenant';
const ROLE_KEY = 'mas.admin.role';

export type AdminRole = 'tester' | 'owner';

export const SESSION_STORAGE = new InjectionToken<Storage>('SESSION_STORAGE', {
  factory: () => globalThis.sessionStorage,
});

@Injectable({ providedIn: 'root' })
export class AdminSessionService {
  private readonly storage = inject(SESSION_STORAGE);
  private readonly tokenState = signal(this.storage.getItem(TOKEN_KEY) ?? '');
  private readonly ingressTokenState = signal(
    this.storage.getItem(INGRESS_TOKEN_KEY) ?? '',
  );
  private readonly tenantState = signal(this.storage.getItem(TENANT_KEY) ?? '');
  private readonly roleState = signal<AdminRole>(
    this.storage.getItem(ROLE_KEY) === 'owner' ? 'owner' : 'tester',
  );

  readonly tenantId = this.tenantState.asReadonly();
  readonly adminRole = this.roleState.asReadonly();
  readonly configured = computed(
    () => this.tokenState().length > 0 && this.tenantState().length > 0,
  );
  readonly ingressConfigured = computed(
    () => this.ingressTokenState().length > 0 && this.tenantState().length > 0,
  );
  readonly liveChatConfigured = computed(
    () => this.configured() && this.ingressConfigured(),
  );

  bearerToken(): string {
    return this.tokenState();
  }

  ingressBearerToken(): string {
    return this.ingressTokenState();
  }

  setTenant(tenantId: string): void {
    const value = tenantId.trim();
    if (!/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}$/.test(value)) {
      throw new Error('Tenant ID contains unsupported characters');
    }
    this.tenantState.set(value);
    this.storage.setItem(TENANT_KEY, value);
  }

  setBearerToken(token: string): void {
    const value = token.trim();
    if (!value) {
      throw new Error('Bearer token is required');
    }
    this.tokenState.set(value);
    this.storage.setItem(TOKEN_KEY, value);
  }

  setIngressBearerToken(token: string): void {
    const value = token.trim();
    if (!value) {
      throw new Error('Ingress bearer token is required');
    }
    this.ingressTokenState.set(value);
    this.storage.setItem(INGRESS_TOKEN_KEY, value);
  }

  setAdminRole(role: AdminRole): void {
    if (role !== 'tester' && role !== 'owner') {
      throw new Error('Admin role must be tester or owner');
    }
    this.roleState.set(role);
    this.storage.setItem(ROLE_KEY, role);
  }

  clear(): void {
    this.tokenState.set('');
    this.ingressTokenState.set('');
    this.tenantState.set('');
    this.roleState.set('tester');
    this.storage.removeItem(TOKEN_KEY);
    this.storage.removeItem(INGRESS_TOKEN_KEY);
    this.storage.removeItem(TENANT_KEY);
    this.storage.removeItem(ROLE_KEY);
  }
}
