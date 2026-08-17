import { InjectionToken } from '@angular/core';

export interface RuntimeConfig {
  readonly apiBaseUrl: string;
}

export const RUNTIME_CONFIG = new InjectionToken<RuntimeConfig>('RUNTIME_CONFIG');

export async function loadRuntimeConfig(
  fetchConfig: typeof fetch = globalThis.fetch,
): Promise<RuntimeConfig> {
  const response = await fetchConfig('/runtime-config.json', { cache: 'no-store' });
  if (!response.ok) {
    throw new Error(`Runtime configuration returned HTTP ${response.status}`);
  }

  const payload: unknown = await response.json();
  if (!isRecord(payload) || typeof payload['apiBaseUrl'] !== 'string') {
    throw new Error('Runtime configuration is missing apiBaseUrl');
  }

  const apiBaseUrl = payload['apiBaseUrl'].trim().replace(/\/+$/, '');
  if (!apiBaseUrl || (!apiBaseUrl.startsWith('/') && !isHttpUrl(apiBaseUrl))) {
    throw new Error('Runtime apiBaseUrl must be relative or use HTTP(S)');
  }
  return { apiBaseUrl };
}

function isHttpUrl(value: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:';
  } catch {
    return false;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
