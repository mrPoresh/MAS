import { TestBed } from '@angular/core/testing';
import { Observable, of, Subject, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminScenarioAssignmentResponse,
  AdminScenarioLifecycleRequest,
  AdminScenarioLifecycleResponse,
  AdminScenarioVersion,
  AdminScenarioVersionPage,
  ScenarioLifecycleOperation,
  VersionedReference,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { ScenarioLifecyclePage } from './scenario-lifecycle.page';

type ScenarioTransition = Exclude<ScenarioLifecycleOperation, 'create_draft'>;

const reference = (
  definitionId: string,
  version: string,
  character: string,
): VersionedReference => ({
  kind: 'scenario',
  definition_id: definitionId,
  version,
  fingerprint: character.repeat(64),
});

const DRAFT_REF = reference('customer-support', '2.0.0', 'a');
const PUBLISHED_REF = reference('customer-support', '1.0.0', 'b');

const versionRecord = (
  scenarioRef: VersionedReference,
  publicationStatus: 'draft' | 'published',
  lifecycleStatus: 'active' | 'inactive' | 'revoked' = 'inactive',
  tenantId = 'tenant-a',
  stateRevision = 1,
  createdAt = '2026-08-24T12:00:00Z',
): AdminScenarioVersion => ({
  schema_version: '1.0',
  tenant_id: tenantId,
  lane: 'read-runtime',
  provenance: 'authority-free',
  definition: {
    tenant_id: tenantId,
    scenario_ref: scenarioRef,
    lifecycle_status: 'inactive',
    publication_status: 'draft',
    supported_intents: ['greeting'],
    dependency_lock: {
      scenario: scenarioRef,
      prompt_bundle: {
        kind: 'prompt',
        definition_id: 'support',
        version: '1.0.0',
        fingerprint: 'c'.repeat(64),
      },
      model_profile: {
        kind: 'model',
        definition_id: 'structured',
        version: '1.0.0',
        fingerprint: 'd'.repeat(64),
      },
      policies: [],
      tools: [],
      verifiers: [],
      authenticators: [],
      approval_roles: [],
      actions: [],
      action_bindings: [],
    },
    read_bindings: [],
  },
  definition_fingerprint: 'e'.repeat(64),
  record_fingerprint: '0'.repeat(64),
  lifecycle_status: lifecycleStatus,
  publication_status: publicationStatus,
  state_revision: stateRevision,
  created_at: createdAt,
  updated_at: createdAt,
});

const DRAFT = versionRecord(DRAFT_REF, 'draft');
const PUBLISHED = versionRecord(PUBLISHED_REF, 'published', 'inactive', 'tenant-a', 4);

const pageFor = (
  tenantId: string,
  items: readonly AdminScenarioVersion[],
): AdminScenarioVersionPage => ({
  schema_version: '1.0',
  tenant_id: tenantId,
  lane: 'read-runtime',
  items,
  next_after_scenario_ref: null,
});

const noAssignment = (): AdminScenarioAssignmentResponse => ({ assignment: null });

const completed = (
  operation: ScenarioTransition,
  source: AdminScenarioVersion,
  idempotencyKey: string,
  tenantId = source.tenant_id,
): AdminScenarioLifecycleResponse => {
  const resultFingerprint = '1'.repeat(64);
  const completedAt = '2026-08-24T12:01:00Z';
  const resultState = operation === 'publish'
    ? { lifecycle_status: 'inactive' as const, publication_status: 'published' as const }
    : operation === 'revoke'
      ? { lifecycle_status: 'revoked' as const, publication_status: 'published' as const }
      : { lifecycle_status: 'active' as const, publication_status: 'published' as const };
  return {
    receipt: {
    receipt_id: `receipt-${operation}`,
    tenant_id: tenantId,
    command_ref: {
      artifact_id: `command-${operation}`,
      artifact_kind: 'scenario_lifecycle_command',
      tenant_id: tenantId,
      fingerprint: 'f'.repeat(64),
    },
    operation,
    scenario_ref: source.definition.scenario_ref,
    idempotency_key: idempotencyKey,
    status: 'completed',
    before_revision: source.state_revision,
    after_revision: source.state_revision + 1,
    result_fingerprint: resultFingerprint,
    result_code: 'scenario_lifecycle_completed',
    completed_at: completedAt,
  },
    version: {
      ...source,
      tenant_id: tenantId,
      definition: { ...source.definition, tenant_id: tenantId },
      ...resultState,
      state_revision: source.state_revision + 1,
      updated_at: completedAt,
      record_fingerprint: resultFingerprint,
    },
  };
};

const definitiveFailure = (
  operation: ScenarioTransition,
  source: AdminScenarioVersion,
  idempotencyKey: string,
): AdminScenarioLifecycleResponse => ({
  receipt: {
    ...completed(operation, source, idempotencyKey).receipt,
    status: 'failed',
    after_revision: source.state_revision,
    result_fingerprint: null,
    result_code: 'scenario_transition_invalid',
  },
  version: null,
});

describe('ScenarioLifecyclePage', () => {
  const listScenarioVersions = vi.fn<
    (
      after: VersionedReference | null,
      limit?: number,
    ) => Observable<AdminScenarioVersionPage>
  >();
  const getActiveScenarioAssignment = vi.fn<
    () => Observable<AdminScenarioAssignmentResponse>
  >();
  const transitionScenario = vi.fn<
    (
      operation: ScenarioTransition,
      payload: AdminScenarioLifecycleRequest,
      idempotencyKey: string,
    ) => Observable<AdminScenarioLifecycleResponse>
  >();

  beforeEach(() => {
    listScenarioVersions.mockReset();
    getActiveScenarioAssignment.mockReset();
    transitionScenario.mockReset();
    listScenarioVersions.mockReturnValue(of(pageFor('tenant-a', [DRAFT, PUBLISHED])));
    getActiveScenarioAssignment.mockReturnValue(of(noAssignment()));
    transitionScenario.mockImplementation((operation, payload, idempotencyKey) => {
      const source = [DRAFT, PUBLISHED].find(
        (item) => item.definition.scenario_ref === payload.scenario_ref,
      ) ?? versionRecord(
        payload.scenario_ref,
        operation === 'publish' ? 'draft' : 'published',
        'inactive',
        'tenant-a',
        payload.expected_revision,
      );
      return of(completed(operation, source, idempotencyKey));
    });
    TestBed.configureTestingModule({
      imports: [ScenarioLifecyclePage],
      providers: [
        {
          provide: AdminApiService,
          useValue: {
            listScenarioVersions,
            getActiveScenarioAssignment,
            transitionScenario,
          },
        },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('shows durable state to a tester without rendering owner mutation controls', () => {
    const fixture = configuredFixture('tester');
    fixture.detectChanges();

    expect(listScenarioVersions).toHaveBeenCalledWith(null);
    expect(getActiveScenarioAssignment).toHaveBeenCalledTimes(1);
    expect(fixture.componentInstance.versions()).toEqual([DRAFT, PUBLISHED]);
    const buttonText = Array.from(
      (fixture.nativeElement as HTMLElement).querySelectorAll('button'),
    ).map((button) => button.textContent?.trim());
    expect(buttonText).not.toContain('Publish');
    expect(buttonText).not.toContain('Activate');
    expect(buttonText).not.toContain('Rollback to this version');
    expect(buttonText).not.toContain('Revoke');

    fixture.componentInstance.transition(DRAFT, 'publish');
    expect(transitionScenario).not.toHaveBeenCalled();
  });

  it('renders owner-only controls and sends a revisioned idempotent transition', () => {
    const fixture = configuredFixture('owner');
    fixture.detectChanges();
    const page = fixture.componentInstance;
    const buttonText = Array.from(
      (fixture.nativeElement as HTMLElement).querySelectorAll('button'),
    ).map((button) => button.textContent?.trim());
    expect(buttonText).toContain('Publish');
    expect(buttonText).toContain('Activate');
    expect(buttonText).toContain('Revoke');

    page.transition(DRAFT, 'publish');

    expect(transitionScenario).toHaveBeenCalledTimes(1);
    const [operation, payload, idempotencyKey] = transitionScenario.mock.calls[0]!;
    expect(operation).toBe('publish');
    expect(payload).toEqual({ scenario_ref: DRAFT_REF, expected_revision: 1 });
    expect(payload).not.toHaveProperty('tenant_id');
    expect(payload).not.toHaveProperty('role');
    expect(idempotencyKey).toMatch(/^scenario-publish-[0-9a-f-]{36}$/);
    expect(page.success()).toContain('receipt-publish');
  });

  it('uses activate for an upgrade and rollback only for a version older than active', () => {
    const older = versionRecord(
      reference('customer-support', '1.0.0', '2'),
      'published',
      'inactive',
      'tenant-a',
      3,
      '2026-08-24T12:00:00Z',
    );
    const current = versionRecord(
      reference('customer-support', '2.0.0', '3'),
      'published',
      'active',
      'tenant-a',
      5,
      '2026-08-24T12:00:00Z',
    );
    const newer = versionRecord(
      reference('customer-support', '3.0.0', '4'),
      'published',
      'inactive',
      'tenant-a',
      2,
      '2026-08-24T12:00:00Z',
    );
    listScenarioVersions.mockReturnValue(of(pageFor('tenant-a', [older, current, newer])));
    getActiveScenarioAssignment.mockReturnValue(of({
      assignment: {
        tenant_id: 'tenant-a',
        assignment_key: 'read-runtime',
        scenario_ref: current.definition.scenario_ref,
        scenario_state_revision: current.state_revision,
        assignment_revision: 6,
        created_at: '2026-08-23T12:01:00Z',
        updated_at: '2026-08-23T12:01:00Z',
      },
    }));
    const fixture = configuredFixture('owner');
    fixture.detectChanges();
    const page = fixture.componentInstance;

    expect(page.canActivate(newer)).toBe(true);
    expect(page.canRollback(newer)).toBe(false);
    expect(page.canActivate(older)).toBe(false);
    expect(page.canRollback(older)).toBe(true);
    expect(page.canActivate(current)).toBe(false);
    expect(page.canRollback(current)).toBe(false);

    page.transition(newer, 'activate');
    page.transition(older, 'rollback');

    expect(transitionScenario.mock.calls.map(([operation]) => operation)).toEqual([
      'activate',
      'rollback',
    ]);
  });

  it('reuses an operation idempotency key after a transport failure', () => {
    transitionScenario
      .mockReturnValueOnce(throwError(() => new Error('network failed')))
      .mockImplementationOnce((operation, payload, idempotencyKey) =>
        of(completed(operation, DRAFT, idempotencyKey)),
      );
    const fixture = configuredFixture('owner');
    fixture.detectChanges();
    const page = fixture.componentInstance;

    page.transition(DRAFT, 'publish');
    page.transition(DRAFT, 'publish');

    expect(transitionScenario).toHaveBeenCalledTimes(2);
    expect(transitionScenario.mock.calls[1]![2]).toBe(
      transitionScenario.mock.calls[0]![2],
    );
  });

  it('uses a new key after a definitive non-completed receipt', () => {
    transitionScenario
      .mockImplementationOnce((operation, _payload, idempotencyKey) =>
        of(definitiveFailure(operation, DRAFT, idempotencyKey)),
      )
      .mockImplementationOnce((operation, _payload, idempotencyKey) =>
        of(completed(operation, DRAFT, idempotencyKey)),
      );
    const fixture = configuredFixture('owner');
    fixture.detectChanges();
    const page = fixture.componentInstance;

    page.transition(DRAFT, 'publish');
    page.transition(DRAFT, 'publish');

    expect(transitionScenario).toHaveBeenCalledTimes(2);
    expect(transitionScenario.mock.calls[1]![2]).not.toBe(
      transitionScenario.mock.calls[0]![2],
    );
  });

  it.each([
    [
      'before revision',
      (response: AdminScenarioLifecycleResponse) => ({
        ...response,
        receipt: { ...response.receipt, before_revision: 0 },
      }),
    ],
    [
      'revision jump',
      (response: AdminScenarioLifecycleResponse) => ({
        ...response,
        receipt: { ...response.receipt, after_revision: 3 },
        version: { ...response.version!, state_revision: 3 },
      }),
    ],
    [
      'result fingerprint',
      (response: AdminScenarioLifecycleResponse) => ({
        ...response,
        version: { ...response.version!, record_fingerprint: '9'.repeat(64) },
      }),
    ],
    [
      'runtime provenance',
      (response: AdminScenarioLifecycleResponse) => ({
        ...response,
        version: {
          ...response.version!,
          provenance: 'code-owned' as never,
        },
      }),
    ],
  ])('rejects a completed response with mismatched %s', (_label, mutate) => {
    transitionScenario.mockImplementationOnce((operation, _payload, idempotencyKey) =>
      of(mutate(completed(operation, DRAFT, idempotencyKey))),
    );
    const fixture = configuredFixture('owner');
    fixture.detectChanges();

    fixture.componentInstance.transition(DRAFT, 'publish');

    expect(fixture.componentInstance.success()).toBe('');
    expect(fixture.componentInstance.error()).toContain('invalid');
  });

  it('clears tenant state and ignores an older tenant list response', () => {
    const tenantAList = new Subject<AdminScenarioVersionPage>();
    const tenantAActive = new Subject<AdminScenarioAssignmentResponse>();
    const tenantBVersion = versionRecord(
      reference('tenant-b-support', '1.0.0', '9'),
      'draft',
      'inactive',
      'tenant-b',
    );
    listScenarioVersions
      .mockReturnValueOnce(tenantAList)
      .mockReturnValueOnce(of(pageFor('tenant-b', [tenantBVersion])));
    getActiveScenarioAssignment
      .mockReturnValueOnce(tenantAActive)
      .mockReturnValueOnce(of(noAssignment()));
    const fixture = configuredFixture('tester');
    fixture.detectChanges();

    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    fixture.detectChanges();
    expect(fixture.componentInstance.versions()).toEqual([tenantBVersion]);

    tenantAList.next(pageFor('tenant-a', [DRAFT]));
    tenantAList.complete();
    tenantAActive.next(noAssignment());
    tenantAActive.complete();
    expect(fixture.componentInstance.versions()).toEqual([tenantBVersion]);
  });

  it('ignores a lifecycle receipt that arrives after the tenant changes', () => {
    const pending = new Subject<AdminScenarioLifecycleResponse>();
    transitionScenario.mockReturnValue(pending);
    const fixture = configuredFixture('owner');
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.transition(DRAFT, 'publish');
    expect(page.actionPending()).toBe(true);

    const tenantBVersion = versionRecord(
      reference('tenant-b-support', '1.0.0', '7'),
      'draft',
      'inactive',
      'tenant-b',
    );
    listScenarioVersions.mockReturnValue(of(pageFor('tenant-b', [tenantBVersion])));
    getActiveScenarioAssignment.mockReturnValue(of(noAssignment()));
    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    fixture.detectChanges();
    pending.next(completed('publish', DRAFT, transitionScenario.mock.calls[0]![2]));

    expect(page.actionPending()).toBe(false);
    expect(page.versions()).toEqual([tenantBVersion]);
    expect(page.success()).toBe('');
  });

  function configuredFixture(role: 'tester' | 'owner') {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    session.setAdminRole(role);
    return TestBed.createComponent(ScenarioLifecyclePage);
  }
});
