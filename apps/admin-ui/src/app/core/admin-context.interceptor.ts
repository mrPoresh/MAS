import { HttpInterceptorFn } from '@angular/common/http';
import { inject } from '@angular/core';

import { AdminSessionService } from './admin-session.service';
import { RUNTIME_CONFIG } from './runtime-config';

export const adminContextInterceptor: HttpInterceptorFn = (request, next) => {
  const config = inject(RUNTIME_CONFIG);
  const session = inject(AdminSessionService);
  if (!isApiRequest(request.url, config.apiBaseUrl)) {
    return next(request);
  }

  const token = isIngressRequest(request.url, config.apiBaseUrl)
    ? session.ingressBearerToken()
    : session.bearerToken();
  const tenantId = session.tenantId();
  const setHeaders: Record<string, string> = {};
  if (token) {
    setHeaders['Authorization'] = `Bearer ${token}`;
  }
  if (tenantId) {
    setHeaders['X-MAS-Tenant-ID'] = tenantId;
  }
  return next(request.clone({ setHeaders }));
};

function isApiRequest(requestUrl: string, apiBaseUrl: string): boolean {
  return requestUrl === apiBaseUrl || requestUrl.startsWith(`${apiBaseUrl}/`);
}

function isIngressRequest(requestUrl: string, apiBaseUrl: string): boolean {
  return requestUrl.startsWith(`${apiBaseUrl}/v1/ingress/`);
}
