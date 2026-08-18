import { provideHttpClient, withInterceptors } from '@angular/common/http';
import {
  ApplicationConfig,
  provideBrowserGlobalErrorListeners,
} from '@angular/core';
import { provideRouter, withComponentInputBinding } from '@angular/router';

import { routes } from './app.routes';
import { adminContextInterceptor } from './core/admin-context.interceptor';
import { RUNTIME_CONFIG, RuntimeConfig } from './core/runtime-config';

export function createAppConfig(runtimeConfig: RuntimeConfig): ApplicationConfig {
  return {
    providers: [
      provideBrowserGlobalErrorListeners(),
      { provide: RUNTIME_CONFIG, useValue: runtimeConfig },
      // The run inspector reads its run id as a signal input.
      provideRouter(routes, withComponentInputBinding()),
      provideHttpClient(withInterceptors([adminContextInterceptor])),
    ],
  };
}
