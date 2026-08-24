import { Component, effect, inject, signal } from '@angular/core';
import { forkJoin } from 'rxjs';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import {
  AdminScenarioAssignment,
  AdminScenarioLifecycleResponse,
  AdminScenarioVersion,
  ScenarioLifecycleOperation,
  VersionedReference,
} from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';

type ScenarioTransition = Exclude<ScenarioLifecycleOperation, 'create_draft'>;

@Component({
  selector: 'mas-scenario-lifecycle-page',
  standalone: true,
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Durable scenario control</p>
        <h1>Scenario versions</h1>
        <p class="subtitle">
          Inspect immutable tenant versions and the exact runtime assignment. Only an
          authenticated owner can publish or change lifecycle state.
        </p>
      </div>
      <div class="header-actions">
        <span class="pill" [class.good]="session.adminRole() === 'owner'">
          {{ session.adminRole() }}
        </span>
        <button
          class="btn"
          type="button"
          (click)="load()"
          [disabled]="loading() || !session.configured()"
        >
          {{ loading() ? 'Refreshing…' : 'Refresh' }}
        </button>
      </div>
    </header>

    @if (!session.configured()) {
      <p class="notice" role="status">
        Configure a tenant and bearer token before reading scenario state.
      </p>
    }

    @if (session.configured() && session.adminRole() === 'tester') {
      <p class="notice" role="status">
        Tester access is read-only here. Use Scenario editor to compile, test, and save
        durable drafts; an owner must publish or activate them.
      </p>
    }

    @if (error()) {
      <p class="error" role="alert">{{ error() }}</p>
    }
    @if (success()) {
      <p class="success" role="status">{{ success() }}</p>
    }

    <section class="card assignment-card" aria-labelledby="active-assignment-heading">
      <div class="card-header">
        <div>
          <p class="eyebrow">Runtime pointer</p>
          <h2 id="active-assignment-heading">Active assignment</h2>
        </div>
        @if (assignment()) {
          <span class="pill good">revision {{ assignment()!.assignment_revision }}</span>
        } @else {
          <span class="pill warn">unassigned</span>
        }
      </div>
      @if (assignment(); as active) {
        <dl class="assignment-grid">
          <dt>Lane</dt><dd class="mono">{{ active.assignment_key }}</dd>
          <dt>Scenario</dt>
          <dd class="mono">{{ active.scenario_ref ? referenceLabel(active.scenario_ref) : 'none' }}</dd>
          <dt>State revision</dt><dd>{{ active.scenario_state_revision ?? '—' }}</dd>
          <dt>Updated</dt><dd>{{ active.updated_at }}</dd>
        </dl>
      } @else {
        <p class="muted assignment-empty">
          No published scenario is assigned to this runtime lane.
        </p>
      }
    </section>

    <section class="card versions-card" aria-labelledby="scenario-versions-heading">
      <div class="card-header">
        <div>
          <p class="eyebrow">Immutable catalog</p>
          <h2 id="scenario-versions-heading">Durable versions</h2>
        </div>
        <span class="pill">{{ versions().length }} loaded</span>
      </div>

      @if (loading() && versions().length === 0) {
        <div class="empty">Loading this tenant's durable scenario versions…</div>
      } @else if (versions().length === 0) {
        <div class="empty">No durable drafts have been saved for this tenant.</div>
      } @else {
        <div class="version-list">
          @for (version of versions(); track referenceKey(version.definition.scenario_ref)) {
            <article class="version" [class.active-version]="isAssigned(version)">
              <div class="version-heading">
                <div>
                  <h3>{{ version.definition.scenario_ref.definition_id }}</h3>
                  <p class="mono version-ref">
                    {{ referenceLabel(version.definition.scenario_ref) }}
                  </p>
                </div>
                <div class="status-pills">
                  @if (isAssigned(version)) {
                    <span class="pill good">runtime assigned</span>
                  }
                  <span
                    class="pill"
                    [class.good]="version.lifecycle_status === 'active'"
                    [class.bad]="version.lifecycle_status === 'revoked'"
                  >
                    {{ version.lifecycle_status }}
                  </span>
                  <span
                    class="pill"
                    [class.good]="version.publication_status === 'published'"
                  >
                    {{ version.publication_status }}
                  </span>
                </div>
              </div>

              <dl class="version-meta">
                <div><dt>State revision</dt><dd>{{ version.state_revision }}</dd></div>
                <div><dt>Intents</dt><dd>{{ version.definition.supported_intents.length }}</dd></div>
                <div><dt>Reads</dt><dd>{{ version.definition.read_bindings.length }}</dd></div>
                <div><dt>Updated</dt><dd>{{ version.updated_at }}</dd></div>
              </dl>
              <p class="mono fingerprint">{{ version.definition_fingerprint }}</p>

              @if (session.adminRole() === 'owner') {
                <div class="actions lifecycle-actions">
                  @if (canPublish(version)) {
                    <button
                      class="btn primary"
                      type="button"
                      (click)="transition(version, 'publish')"
                      [disabled]="actionPending()"
                    >Publish</button>
                  }
                  @if (canActivate(version)) {
                    <button
                      class="btn accent"
                      type="button"
                      (click)="transition(version, 'activate')"
                      [disabled]="actionPending()"
                    >Activate</button>
                  }
                  @if (canRollback(version)) {
                    <button
                      class="btn accent"
                      type="button"
                      (click)="transition(version, 'rollback')"
                      [disabled]="actionPending()"
                    >Rollback to this version</button>
                  }
                  @if (canRevoke(version)) {
                    <button
                      class="btn danger"
                      type="button"
                      (click)="transition(version, 'revoke')"
                      [disabled]="actionPending()"
                    >Revoke</button>
                  }
                  @if (!canPublish(version) && !canActivate(version) && !canRollback(version) && !canRevoke(version)) {
                    <span class="muted no-actions">No valid owner transition from this state.</span>
                  }
                </div>
              }
            </article>
          }
        </div>
      }

      @if (nextCursor()) {
        <div class="pagination">
          <button
            class="btn"
            type="button"
            (click)="loadMore()"
            [disabled]="loadingMore()"
          >
            {{ loadingMore() ? 'Loading…' : 'Load more versions' }}
          </button>
        </div>
      }
    </section>
  `,
  styles: `
    .header-actions, .status-pills, .version-heading { display: flex; align-items: center; gap: 9px; }
    .header-actions { flex-wrap: wrap; justify-content: flex-end; }
    .assignment-card { margin-bottom: 18px; }
    .assignment-grid { display: grid; grid-template-columns: 120px minmax(0, 1fr); gap: 10px 14px; margin: 0; font-size: 11px; }
    .assignment-grid dt { color: var(--muted); }
    .assignment-grid dd { margin: 0; overflow-wrap: anywhere; }
    .assignment-empty { margin: 0; font-size: 12px; }
    .version-list { display: grid; gap: 12px; }
    .version { padding: 17px; border: 1px solid var(--line); border-radius: 11px; background: #fbfcfa; }
    .version.active-version { border-color: #74a991; box-shadow: inset 4px 0 0 var(--green-700); }
    .version-heading { justify-content: space-between; align-items: flex-start; }
    .version-ref { margin: 7px 0 0; color: var(--muted); font-size: 10px; overflow-wrap: anywhere; }
    .status-pills { flex-wrap: wrap; justify-content: flex-end; }
    .version-meta { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; margin: 15px 0 0; }
    .version-meta div { padding: 9px; border-radius: 7px; background: #eef3f0; }
    .version-meta dt { color: var(--muted); font: 600 8px/1 var(--font-mono); text-transform: uppercase; }
    .version-meta dd { margin: 5px 0 0; font-size: 10px; overflow-wrap: anywhere; }
    .fingerprint { margin: 10px 0 0; color: var(--muted); font-size: 9px; overflow-wrap: anywhere; }
    .lifecycle-actions { margin-top: 14px; padding-top: 13px; border-top: 1px solid var(--line); }
    .btn.danger { border-color: #d9aab0; color: var(--red-700); }
    .no-actions { font-size: 10px; }
    .pagination { display: flex; justify-content: center; margin-top: 17px; }
    @media (max-width: 720px) {
      .version-heading { align-items: stretch; flex-direction: column; }
      .status-pills { justify-content: flex-start; }
      .version-meta { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    @media (max-width: 480px) {
      .assignment-grid { grid-template-columns: 1fr; }
      .version-meta { grid-template-columns: 1fr; }
    }
  `,
})
export class ScenarioLifecyclePage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly versions = signal<readonly AdminScenarioVersion[]>([]);
  readonly assignment = signal<AdminScenarioAssignment | null>(null);
  readonly nextCursor = signal<VersionedReference | null>(null);
  readonly loading = signal(false);
  readonly loadingMore = signal(false);
  readonly actionPending = signal(false);
  readonly error = signal('');
  readonly success = signal('');

  private loadedTenant = '';
  private requestedTenant = '';
  private generation = 0;
  private readonly retryKeys = new Map<string, string>();

  private readonly tenantReload = effect(() => {
    const tenantId = this.session.tenantId();
    const configured = this.session.configured();
    if (tenantId !== this.loadedTenant) {
      this.loadedTenant = tenantId;
      this.invalidateRequests();
      this.clearTenantState();
    }
    if (configured && tenantId && this.requestedTenant !== tenantId) {
      this.load();
    }
  });

  load(): void {
    if (!this.session.configured()) {
      this.error.set('Configure the tenant and bearer token first.');
      return;
    }
    const expectedTenant = this.session.tenantId();
    const generation = ++this.generation;
    this.requestedTenant = expectedTenant;
    this.loading.set(true);
    this.loadingMore.set(false);
    this.error.set('');
    this.success.set('');
    forkJoin({
      page: this.api.listScenarioVersions(null),
      active: this.api.getActiveScenarioAssignment(),
    }).subscribe({
      next: ({ page, active }) => {
        if (!this.isCurrent(generation, expectedTenant)) {
          return;
        }
        this.loading.set(false);
        if (
          page.schema_version !== '1.0' ||
          page.tenant_id !== expectedTenant ||
          page.lane !== 'read-runtime' ||
          (active.assignment !== null && active.assignment.tenant_id !== expectedTenant) ||
          page.items.some(
            (item) =>
              item.schema_version !== '1.0' ||
              item.tenant_id !== expectedTenant ||
              item.lane !== 'read-runtime' ||
              item.provenance !== 'authority-free' ||
              item.definition.tenant_id !== expectedTenant,
          )
        ) {
          this.requestedTenant = '';
          this.error.set('The API returned scenario state for another tenant.');
          return;
        }
        this.versions.set(page.items);
        this.nextCursor.set(page.next_after_scenario_ref);
        this.assignment.set(active.assignment);
      },
      error: (error: unknown) => {
        if (!this.isCurrent(generation, expectedTenant)) {
          return;
        }
        this.loading.set(false);
        this.requestedTenant = '';
        this.error.set(apiErrorMessage(error, 'Scenario versions failed safely'));
      },
    });
  }

  loadMore(): void {
    const cursor = this.nextCursor();
    if (!cursor || this.loadingMore() || !this.session.configured()) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    const generation = this.generation;
    this.loadingMore.set(true);
    this.error.set('');
    this.api.listScenarioVersions(cursor).subscribe({
      next: (page) => {
        if (!this.isCurrent(generation, expectedTenant)) {
          return;
        }
        this.loadingMore.set(false);
        if (
          page.schema_version !== '1.0' ||
          page.tenant_id !== expectedTenant ||
          page.lane !== 'read-runtime' ||
          page.items.some(
            (item) =>
              item.schema_version !== '1.0' ||
              item.tenant_id !== expectedTenant ||
              item.lane !== 'read-runtime' ||
              item.provenance !== 'authority-free' ||
              item.definition.tenant_id !== expectedTenant,
          )
        ) {
          this.error.set('The API returned scenario versions for another tenant.');
          return;
        }
        const known = new Set(
          this.versions().map((item) => this.referenceKey(item.definition.scenario_ref)),
        );
        this.versions.update((items) => [
          ...items,
          ...page.items.filter(
            (item) => !known.has(this.referenceKey(item.definition.scenario_ref)),
          ),
        ]);
        this.nextCursor.set(page.next_after_scenario_ref);
      },
      error: (error: unknown) => {
        if (!this.isCurrent(generation, expectedTenant)) {
          return;
        }
        this.loadingMore.set(false);
        this.error.set(apiErrorMessage(error, 'More scenario versions failed safely'));
      },
    });
  }

  transition(version: AdminScenarioVersion, operation: ScenarioTransition): void {
    if (
      this.session.adminRole() !== 'owner' ||
      !this.session.configured() ||
      version.tenant_id !== this.session.tenantId() ||
      !this.isAllowed(version, operation) ||
      this.actionPending()
    ) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    const generation = this.generation;
    const actionKey = `${operation}:${this.referenceKey(version.definition.scenario_ref)}:${version.state_revision}`;
    const idempotencyKey = this.retryKeys.get(actionKey) ?? this.newIdempotencyKey(operation);
    this.retryKeys.set(actionKey, idempotencyKey);
    this.actionPending.set(true);
    this.error.set('');
    this.success.set('');
    this.api.transitionScenario(
      operation,
      {
        scenario_ref: version.definition.scenario_ref,
        expected_revision: version.state_revision,
      },
      idempotencyKey,
    ).subscribe({
      next: (response) => {
        if (!this.isCurrent(generation, expectedTenant)) {
          return;
        }
        this.actionPending.set(false);
        if (!this.validResponse(
          response,
          expectedTenant,
          operation,
          version,
          idempotencyKey,
        )) {
          this.error.set('The API returned an invalid scenario lifecycle receipt.');
          return;
        }
        const receipt = response.receipt;
        if (receipt.status !== 'completed') {
          this.retryKeys.delete(actionKey);
          this.refreshAfterMutation(expectedTenant);
          this.error.set(`Lifecycle ${operation} did not complete: ${receipt.result_code}.`);
          return;
        }
        this.retryKeys.delete(actionKey);
        this.refreshAfterMutation(expectedTenant);
        this.success.set(`Scenario ${operation} completed with receipt ${receipt.receipt_id}.`);
      },
      error: (error: unknown) => {
        if (!this.isCurrent(generation, expectedTenant)) {
          return;
        }
        this.actionPending.set(false);
        this.error.set(apiErrorMessage(error, `Scenario ${operation} failed safely`));
      },
    });
  }

  isAssigned(version: AdminScenarioVersion): boolean {
    const assignedRef = this.assignment()?.scenario_ref;
    return assignedRef !== null && assignedRef !== undefined &&
      this.referenceKey(assignedRef) === this.referenceKey(version.definition.scenario_ref);
  }

  canPublish(version: AdminScenarioVersion): boolean {
    return version.lifecycle_status === 'inactive' && version.publication_status === 'draft';
  }

  canActivate(version: AdminScenarioVersion): boolean {
    if (!this.isPublishedInactive(version)) {
      return false;
    }
    if (this.assignment() === null) {
      return true;
    }
    const active = this.assignedVersion();
    return active !== null && this.compareCreationOrder(version, active) > 0;
  }

  canRollback(version: AdminScenarioVersion): boolean {
    if (!this.isPublishedInactive(version)) {
      return false;
    }
    const active = this.assignedVersion();
    return active !== null && this.compareCreationOrder(version, active) < 0;
  }

  canRevoke(version: AdminScenarioVersion): boolean {
    return !this.isAssigned(version) && this.isPublishedInactive(version);
  }

  referenceKey(reference: VersionedReference): string {
    return [reference.kind, reference.definition_id, reference.version, reference.fingerprint].join(':');
  }

  referenceLabel(reference: VersionedReference): string {
    return `${reference.definition_id}@${reference.version} · ${reference.fingerprint.slice(0, 12)}`;
  }

  private isAllowed(version: AdminScenarioVersion, operation: ScenarioTransition): boolean {
    if (operation === 'publish') {
      return this.canPublish(version);
    }
    if (operation === 'activate') {
      return this.canActivate(version);
    }
    if (operation === 'rollback') {
      return this.canRollback(version);
    }
    return this.canRevoke(version);
  }

  private isPublishedInactive(version: AdminScenarioVersion): boolean {
    return version.lifecycle_status === 'inactive' && version.publication_status === 'published';
  }

  private assignedVersion(): AdminScenarioVersion | null {
    return this.versions().find((version) => this.isAssigned(version)) ?? null;
  }

  private compareCreationOrder(
    candidate: AdminScenarioVersion,
    active: AdminScenarioVersion,
  ): -1 | 0 | 1 {
    const candidateCreatedAt = Date.parse(candidate.created_at);
    const activeCreatedAt = Date.parse(active.created_at);
    if (!Number.isFinite(candidateCreatedAt) || !Number.isFinite(activeCreatedAt)) {
      return 0;
    }
    if (candidateCreatedAt < activeCreatedAt) {
      return -1;
    }
    if (candidateCreatedAt > activeCreatedAt) {
      return 1;
    }
    const candidateKey = this.referenceKey(candidate.definition.scenario_ref);
    const activeKey = this.referenceKey(active.definition.scenario_ref);
    if (candidateKey < activeKey) {
      return -1;
    }
    if (candidateKey > activeKey) {
      return 1;
    }
    return 0;
  }

  private validResponse(
    response: AdminScenarioLifecycleResponse,
    tenantId: string,
    operation: ScenarioTransition,
    version: AdminScenarioVersion,
    idempotencyKey: string,
  ): boolean {
    const receipt = response.receipt;
    const knownStatuses = new Set([
      'completed',
      'failed',
      'ambiguous',
      'rejected_stale',
      'cancelled',
    ]);
    if (
      !knownStatuses.has(receipt.status) ||
      receipt.tenant_id !== tenantId ||
      receipt.idempotency_key !== idempotencyKey ||
      receipt.command_ref.tenant_id !== tenantId ||
      receipt.command_ref.artifact_kind !== 'scenario_lifecycle_command' ||
      this.referenceKey(receipt.scenario_ref) !==
        this.referenceKey(version.definition.scenario_ref)
    ) {
      return false;
    }
    if (receipt.operation !== operation) {
      return false;
    }
    if (receipt.status !== 'completed') {
      return response.version === null &&
        receipt.after_revision === receipt.before_revision &&
        receipt.result_fingerprint === null;
    }

    const result = response.version;
    const expectedState = this.resultState(operation);
    return result !== null &&
      receipt.before_revision === version.state_revision &&
      receipt.after_revision === receipt.before_revision + 1 &&
      receipt.result_fingerprint !== null &&
      result.schema_version === '1.0' &&
      result.tenant_id === tenantId &&
      result.lane === 'read-runtime' &&
      result.provenance === 'authority-free' &&
      result.definition.tenant_id === tenantId &&
      this.referenceKey(result.definition.scenario_ref) ===
        this.referenceKey(version.definition.scenario_ref) &&
      result.definition_fingerprint === version.definition_fingerprint &&
      result.created_at === version.created_at &&
      result.updated_at === receipt.completed_at &&
      result.state_revision === receipt.after_revision &&
      result.lifecycle_status === expectedState.lifecycle &&
      result.publication_status === expectedState.publication &&
      result.record_fingerprint === receipt.result_fingerprint;
  }

  private resultState(operation: ScenarioTransition): {
    readonly lifecycle: 'active' | 'inactive' | 'revoked';
    readonly publication: 'draft' | 'published';
  } {
    if (operation === 'publish') {
      return { lifecycle: 'inactive', publication: 'published' };
    }
    if (operation === 'revoke') {
      return { lifecycle: 'revoked', publication: 'published' };
    }
    return { lifecycle: 'active', publication: 'published' };
  }

  private refreshAfterMutation(expectedTenant: string): void {
    if (this.session.tenantId() !== expectedTenant) {
      return;
    }
    this.requestedTenant = '';
    this.load();
  }

  private newIdempotencyKey(operation: ScenarioTransition): string {
    return `scenario-${operation}-${globalThis.crypto.randomUUID()}`;
  }

  private isCurrent(generation: number, tenantId: string): boolean {
    return generation === this.generation && this.session.tenantId() === tenantId;
  }

  private invalidateRequests(): void {
    this.generation += 1;
    this.loading.set(false);
    this.loadingMore.set(false);
    this.actionPending.set(false);
  }

  private clearTenantState(): void {
    this.requestedTenant = '';
    this.versions.set([]);
    this.assignment.set(null);
    this.nextCursor.set(null);
    this.error.set('');
    this.success.set('');
    this.retryKeys.clear();
  }
}
