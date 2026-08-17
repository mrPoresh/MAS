import { describe, expect, it, vi } from 'vitest';

import { loadRuntimeConfig } from './runtime-config';

describe('loadRuntimeConfig', () => {
  it('loads a replaceable API base without caching it', async () => {
    const fetchConfig = vi.fn(async () =>
      new Response(JSON.stringify({ apiBaseUrl: 'https://api.example.test/' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    await expect(loadRuntimeConfig(fetchConfig as typeof fetch)).resolves.toEqual({
      apiBaseUrl: 'https://api.example.test',
    });
    expect(fetchConfig).toHaveBeenCalledWith('/runtime-config.json', {
      cache: 'no-store',
    });
  });

  it('rejects non-HTTP external schemes', async () => {
    const fetchConfig = vi.fn(async () =>
      new Response(JSON.stringify({ apiBaseUrl: 'javascript:alert(1)' }), {
        status: 200,
      }),
    );

    await expect(loadRuntimeConfig(fetchConfig as typeof fetch)).rejects.toThrow(
      'Runtime apiBaseUrl must be relative or use HTTP(S)',
    );
  });
});
