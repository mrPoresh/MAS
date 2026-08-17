import { HttpErrorResponse } from '@angular/common/http';

import { ApiErrorResponse } from './api.models';

export function apiErrorMessage(error: unknown, fallback: string): string {
  if (!(error instanceof HttpErrorResponse)) {
    return fallback;
  }
  const payload: unknown = error.error;
  if (isApiError(payload)) {
    return payload.detail;
  }
  if (error.status === 0) {
    return 'The API is unreachable. Check the runtime URL and backend process.';
  }
  return `${fallback} (HTTP ${error.status})`;
}

function isApiError(value: unknown): value is ApiErrorResponse {
  return (
    typeof value === 'object' &&
    value !== null &&
    typeof Reflect.get(value, 'code') === 'string' &&
    typeof Reflect.get(value, 'detail') === 'string'
  );
}
