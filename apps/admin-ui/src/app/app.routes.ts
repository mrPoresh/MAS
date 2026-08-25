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
    path: 'catalogs',
    title: 'Catalogs · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/catalogs.page').then((module) => module.CatalogsPage),
  },
  {
    path: 'bonuses',
    title: 'Bonus catalog · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/bonuses.page').then((module) => module.BonusesPage),
  },
  {
    path: 'conversations',
    title: 'Conversations · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/conversations.page').then((module) => module.ConversationsPage),
  },
  {
    path: 'worker',
    title: 'Worker operations · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/worker-operations.page').then(
        (module) => module.WorkerOperationsPage,
      ),
  },
  {
    path: 'runs/:runId',
    title: 'Run inspector · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/run-inspector.page').then((module) => module.RunInspectorPage),
  },
  {
    path: 'chat',
    title: 'Live chat · Intent Platform Lab',
    loadComponent: () => import('./pages/chat.page').then((module) => module.ChatPage),
  },
  {
    path: 'simulator',
    title: 'Simulator · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/simulator.page').then((module) => module.SimulatorPage),
  },
  {
    path: 'scenario-editor',
    title: 'Scenario editor · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/scenario-editor.page').then(
        (module) => module.ScenarioEditorPage,
      ),
  },
  {
    path: 'scenario-lifecycle',
    title: 'Scenario versions · Intent Platform Lab',
    loadComponent: () =>
      import('./pages/scenario-lifecycle.page').then(
        (module) => module.ScenarioLifecyclePage,
      ),
  },
  { path: '**', redirectTo: 'environment' },
];
