import { Component, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { RouterLink, RouterLinkActive, RouterOutlet } from '@angular/router';

import { AdminRole, AdminSessionService } from './core/admin-session.service';
import { RUNTIME_CONFIG } from './core/runtime-config';

@Component({
  selector: 'mas-root',
  standalone: true,
  imports: [FormsModule, RouterLink, RouterLinkActive, RouterOutlet],
  template: `
    <div class="shell">
      <aside class="sidebar" aria-label="Application navigation">
        <a class="brand" routerLink="/environment" aria-label="Intent Platform Lab home">
          <span class="brand-mark" aria-hidden="true">IP</span>
          <span>
            <strong>Intent Platform</strong>
            <small>Experimental control room</small>
          </span>
        </a>

        <nav aria-label="Primary">
          <a routerLink="/environment" routerLinkActive="active">
            <span aria-hidden="true">01</span> Environment
          </a>
          <a routerLink="/users" routerLinkActive="active">
            <span aria-hidden="true">02</span> Test users
          </a>
          <a routerLink="/catalogs" routerLinkActive="active">
            <span aria-hidden="true">03</span> Promotions
          </a>
          <a routerLink="/bonuses" routerLinkActive="active">
            <span aria-hidden="true">04</span> Bonus catalog
          </a>
          <a routerLink="/conversations" routerLinkActive="active">
            <span aria-hidden="true">05</span> Conversations
          </a>
          <a routerLink="/worker" routerLinkActive="active">
            <span aria-hidden="true">06</span> Worker operations
          </a>
          <a routerLink="/chat" routerLinkActive="active">
            <span aria-hidden="true">07</span> Live chat
          </a>
          <a routerLink="/simulator" routerLinkActive="active">
            <span aria-hidden="true">08</span> Simulator
          </a>
          <a routerLink="/scenario-editor" routerLinkActive="active">
            <span aria-hidden="true">09</span> Scenario editor
          </a>
          <a routerLink="/scenario-lifecycle" routerLinkActive="active">
            <span aria-hidden="true">10</span> Scenario versions
          </a>
        </nav>

        <section class="tenant-switcher" aria-labelledby="tenant-switcher-title">
          <p id="tenant-switcher-title">Tenant scope</p>
          <form (ngSubmit)="applyTenant()">
            <label for="shell-tenant">Tenant ID</label>
            <div class="tenant-control">
              <input
                id="shell-tenant"
                name="tenant"
                autocomplete="off"
                [(ngModel)]="tenantDraft"
                placeholder="tenant-a"
                required
              />
              <button type="submit" title="Apply tenant scope">Apply</button>
            </div>
          </form>
          <label for="shell-role">Admin UI mode</label>
          <select
            id="shell-role"
            name="role"
            [ngModel]="session.adminRole()"
            (ngModelChange)="applyRole($event)"
          >
            <option value="tester">Tester view · draft/test</option>
            <option value="owner">Owner controls · publish/activate</option>
          </select>
          <small class="authority-note">
            The credential determines server authority; this UI mode cannot elevate access.
          </small>
          @if (tenantError()) {
            <p class="mini-error" role="alert">{{ tenantError() }}</p>
          }
        </section>

        <div class="session-state">
          <span class="status-dot" [class.ready]="session.configured()"></span>
          <span>
            <strong>{{ session.configured() ? 'Session ready' : 'Setup required' }}</strong>
            <small>{{ runtime.apiBaseUrl }}</small>
          </span>
        </div>
      </aside>

      <main class="content" id="main-content">
        <router-outlet />
      </main>
    </div>
  `,
  styles: `
    .shell {
      min-height: 100vh;
      display: grid;
      grid-template-columns: 248px minmax(0, 1fr);
    }
    .sidebar {
      min-height: 100vh;
      height: 100vh;
      position: sticky;
      top: 0;
      display: flex;
      flex-direction: column;
      padding: 28px 18px 20px;
      background: var(--navy-950);
      color: var(--paper);
      border-right: 1px solid #26333b;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 0 8px 30px;
      color: inherit;
      text-decoration: none;
    }
    .brand-mark {
      display: grid;
      place-items: center;
      width: 40px;
      height: 40px;
      border-radius: 12px;
      background: var(--amber-400);
      color: var(--navy-950);
      font: 800 12px/1 var(--font-mono);
      box-shadow: 0 8px 24px #0004;
    }
    .brand strong,
    .brand small,
    .session-state strong,
    .session-state small {
      display: block;
    }
    .brand strong { font-size: 14px; letter-spacing: .01em; }
    .brand small,
    .session-state small {
      margin-top: 3px;
      color: #8fa0ab;
      font-size: 10px;
      overflow-wrap: anywhere;
    }
    nav { display: grid; gap: 5px; }
    nav a {
      display: flex;
      gap: 10px;
      align-items: center;
      padding: 11px 12px;
      border-radius: 9px;
      color: #aab8c0;
      text-decoration: none;
      font-size: 13px;
      font-weight: 700;
    }
    nav a span { color: #657985; font: 600 9px/1 var(--font-mono); }
    nav a:hover { color: white; background: #17262f; }
    nav a.active { color: var(--navy-950); background: var(--amber-400); }
    nav a.active span { color: #73550e; }
    .tenant-switcher {
      margin-top: auto;
      padding: 18px 8px;
      border-top: 1px solid #2a3942;
    }
    .tenant-switcher p,
    .tenant-switcher label {
      color: #8fa0ab;
      font: 600 9px/1 var(--font-mono);
      text-transform: uppercase;
      letter-spacing: .08em;
    }
    .tenant-switcher label { display: block; margin-bottom: 7px; }
    .tenant-control { display: grid; grid-template-columns: minmax(0, 1fr) auto; }
    .tenant-control input {
      min-width: 0;
      border-radius: 7px 0 0 7px;
      border-color: #3a4a53;
      background: #16242c;
      color: white;
    }
    .tenant-switcher select {
      width: 100%;
      margin-top: 0;
      margin-bottom: 10px;
      border-color: #3a4a53;
      background: #16242c;
      color: white;
    }
    .authority-note {
      display: block;
      margin: -2px 0 10px;
      color: #8fa0ab;
      font-size: 10px;
      line-height: 1.4;
    }
    .tenant-control button {
      border: 1px solid #53646e;
      border-left: 0;
      border-radius: 0 7px 7px 0;
      background: #263640;
      color: white;
      padding: 0 9px;
      font-size: 10px;
    }
    .mini-error { color: #ffb7bf !important; line-height: 1.4 !important; }
    .session-state {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 14px 8px 0;
      border-top: 1px solid #2a3942;
      font-size: 11px;
    }
    .status-dot {
      flex: 0 0 auto;
      width: 9px;
      height: 9px;
      border-radius: 50%;
      background: #d96d77;
      box-shadow: 0 0 0 4px #d96d7722;
    }
    .status-dot.ready { background: #52c692; box-shadow: 0 0 0 4px #52c69222; }
    .content { min-width: 0; padding: 38px 44px 54px; }
    @media (max-width: 820px) {
      .shell { grid-template-columns: 1fr; }
      .sidebar { position: static; min-height: auto; height: auto; }
      .brand { padding-bottom: 18px; }
      nav { grid-template-columns: repeat(4, minmax(0, 1fr)); }
      nav a { display: grid; justify-items: center; gap: 5px; text-align: center; }
      .tenant-switcher { margin-top: 18px; }
      .session-state { display: none; }
      .content { padding: 26px 18px 42px; }
    }
    @media (max-width: 520px) {
      nav { grid-template-columns: 1fr; }
      nav a { display: flex; justify-items: initial; }
    }
  `,
})
export class AppComponent {
  readonly session = inject(AdminSessionService);
  readonly runtime = inject(RUNTIME_CONFIG);
  readonly tenantError = signal('');
  tenantDraft = this.session.tenantId();

  applyTenant(): void {
    try {
      this.session.setTenant(this.tenantDraft);
      this.tenantDraft = this.session.tenantId();
      this.tenantError.set('');
    } catch (error: unknown) {
      this.tenantError.set(
        error instanceof Error ? error.message : 'Unable to change tenant',
      );
    }
  }

  applyRole(role: AdminRole): void {
    this.session.setAdminRole(role);
  }
}
