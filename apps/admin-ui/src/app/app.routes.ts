import { Routes } from '@angular/router';

export const routes: Routes = [
  { path: '', pathMatch: 'full', redirectTo: 'environment' },
  {
    path: 'environment',
    title: 'Environment · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/environment.page').then((module) => module.EnvironmentPage),
  },
  {
    path: 'users',
    title: 'Users · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/users.page').then((module) => module.UsersPage),
  },
  {
    path: 'simulator',
    title: 'Simulator · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/simulator.page').then((module) => module.SimulatorPage),
  },
  { path: '**', redirectTo: 'environment' },
];
