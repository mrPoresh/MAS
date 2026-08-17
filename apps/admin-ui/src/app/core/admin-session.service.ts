import { Injectable, InjectionToken, computed, inject, signal } from '@angular/core';

const TOKEN_KEY = 'mas.admin.bearer';
const TENANT_KEY = 'mas.admin.tenant';

export const SESSION_STORAGE = new InjectionToken<Storage>('SESSION_STORAGE', {
  factory: () => globalThis.sessionStorage,
});

@Injectable({ providedIn: 'root' })
export class AdminSessionService {
  private readonly storage = inject(SESSION_STORAGE);
  private readonly tokenState = signal(this.storage.getItem(TOKEN_KEY) ?? '');
  private readonly tenantState = signal(this.storage.getItem(TENANT_KEY) ?? '');

  readonly tenantId = this.tenantState.asReadonly();
  readonly configured = computed(
    () => this.tokenState().length > 0 && this.tenantState().length > 0,
  );

  bearerToken(): string {
    return this.tokenState();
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

  clear(): void {
    this.tokenState.set('');
    this.tenantState.set('');
    this.storage.removeItem(TOKEN_KEY);
    this.storage.removeItem(TENANT_KEY);
  }
}
