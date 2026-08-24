import { TestBed } from '@angular/core/testing';
import { Observable, of, Subject, throwError } from 'rxjs';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { AdminApiService } from '../core/admin-api.service';
import {
  AdminScenarioLifecycleResponse,
  ScenarioCompilationResponse,
  ScenarioCompilerCatalog,
  ScenarioDraft,
  VersionedReference,
} from '../core/api.models';
import { AdminSessionService, SESSION_STORAGE } from '../core/admin-session.service';
import { MemoryStorage } from '../testing/memory-storage';
import { ScenarioEditorPage } from './scenario-editor.page';

const ref = (
  kind: string,
  definitionId: string,
  fingerprintCharacter: string,
): VersionedReference => ({
  kind,
  definition_id: definitionId,
  version: '1.0.0',
  fingerprint: fingerprintCharacter.repeat(64),
});

const COMPILER_REF = ref('scenario-compiler', 'bounded-scenario-compiler', 'a');
const TOOL_REF = ref('tool', 'account-profile', 'b');
const INPUT_REF = ref('tool-input-schema', 'account-profile-input', 'c');
const OUTPUT_REF = ref('tool-output-schema', 'account-profile-output', 'd');
const PROMOTIONS_TOOL_REF = ref('tool', 'eligible-promotions', '6');
const PROMOTIONS_INPUT_REF = ref('tool-input-schema', 'promotions-input', '7');
const PROMOTIONS_OUTPUT_REF = ref('tool-output-schema', 'promotions-output', '8');
const SCENARIO_REF = ref('scenario', 'customer-support', 'e');
const PROMPT_REF = ref('prompt', 'support', 'f');
const MODEL_REF = ref('model', 'structured', '1');
const POLICY_REF = ref('policy', 'read-only', '2');
const VERIFIER_REF = ref('verifier', 'deterministic', '3');
const PURPOSE = 'read authoritative account profile for bonus_eligibility';
const PROMOTIONS_PURPOSE = 'read promotions eligible for the exact account';
const TECHNICAL_PURPOSE = 'read bounded history for technical_issue';
const OPERATOR_PURPOSE = 'read bounded history for human_operator';

const CATALOG: ScenarioCompilerCatalog = {
  tenant_id: 'tenant-a',
  compiler_ref: COMPILER_REF,
  base_profiles: [
    {
      profile_id: 'read-only-support',
      allowed_intents: [
        'bonus_eligibility',
        'promotions',
        'greeting',
        'technical_issue',
        'human_operator',
        'unknown',
      ],
      read_capabilities: [
        {
          intent_id: 'bonus_eligibility',
          tool_ref: TOOL_REF,
          purpose: PURPOSE,
        },
        {
          intent_id: 'promotions',
          tool_ref: PROMOTIONS_TOOL_REF,
          purpose: PROMOTIONS_PURPOSE,
        },
        {
          intent_id: 'technical_issue',
          tool_ref: TOOL_REF,
          purpose: TECHNICAL_PURPOSE,
        },
        {
          intent_id: 'human_operator',
          tool_ref: TOOL_REF,
          purpose: OPERATOR_PURPOSE,
        },
      ],
    },
  ],
  tools: [
    {
      tool_ref: TOOL_REF,
      input_schema_ref: INPUT_REF,
      output_schema_ref: OUTPUT_REF,
      input_artifact_kinds: ['account_subject'],
      purposes: [PURPOSE, TECHNICAL_PURPOSE, OPERATOR_PURPOSE],
    },
    {
      tool_ref: PROMOTIONS_TOOL_REF,
      input_schema_ref: PROMOTIONS_INPUT_REF,
      output_schema_ref: PROMOTIONS_OUTPUT_REF,
      input_artifact_kinds: ['account_subject', 'run_language'],
      purposes: [PROMOTIONS_PURPOSE],
    },
  ],
  ceilings: {
    max_intents_per_run: 3,
    max_read_calls_per_run: 4,
    max_parallel_reads_per_run: 4,
  },
};

const COMPILED: ScenarioCompilationResponse = {
  status: 'compiled',
  audit_trace: {
    compilation_id: 'compilation-1',
    tenant_id: 'tenant-a',
    compiler_ref: COMPILER_REF,
    base_profile_id: 'read-only-support',
    draft_fingerprint: '4'.repeat(64),
    catalog_fingerprint: '5'.repeat(64),
    created_at: '2026-08-24T12:00:00Z',
  },
  diagnostics: [],
  scenario: {
    tenant_id: 'tenant-a',
    scenario_ref: SCENARIO_REF,
    lifecycle_status: 'inactive',
    publication_status: 'draft',
    supported_intents: ['bonus_eligibility'],
    dependency_lock: {
      scenario: SCENARIO_REF,
      prompt_bundle: PROMPT_REF,
      model_profile: MODEL_REF,
      policies: [POLICY_REF],
      tools: [TOOL_REF],
      verifiers: [VERIFIER_REF],
      authenticators: [],
      approval_roles: [],
      actions: [],
      action_bindings: [],
    },
    read_bindings: [
      {
        binding_id: 'read-1',
        intent_id: 'bonus_eligibility',
        tool_ref: TOOL_REF,
        purpose: PURPOSE,
        input_schema_ref: INPUT_REF,
        output_schema_ref: OUTPUT_REF,
        argument_artifact_kinds: ['account_subject'],
        depends_on: [],
        timeout_ms: 5000,
        output_limit_bytes: 64000,
      },
    ],
  },
};

const REJECTED: ScenarioCompilationResponse = {
  ...COMPILED,
  status: 'rejected',
  diagnostics: [
    {
      code: 'read_capability_not_allowed',
      path: ['read_bindings', '0', 'purpose'],
      message: 'The exact intent, tool, and purpose capability is not allowed.',
    },
  ],
  scenario: null,
};

const SAVED_DRAFT: AdminScenarioLifecycleResponse = {
  receipt: {
    receipt_id: 'scenario-receipt-1',
    tenant_id: 'tenant-a',
    command_ref: {
      artifact_id: 'scenario-command-1',
      artifact_kind: 'scenario_lifecycle_command',
      tenant_id: 'tenant-a',
      fingerprint: '9'.repeat(64),
    },
    operation: 'create_draft',
    scenario_ref: SCENARIO_REF,
    idempotency_key: 'server-echoes-key',
    status: 'completed',
    before_revision: 0,
    after_revision: 1,
    result_fingerprint: '8'.repeat(64),
    result_code: 'scenario_lifecycle_completed',
    completed_at: '2026-08-24T12:01:00Z',
  },
  version: {
    schema_version: '1.0',
    tenant_id: 'tenant-a',
    lane: 'read-runtime',
    provenance: 'authority-free',
    definition: COMPILED.scenario!,
    definition_fingerprint: '7'.repeat(64),
    record_fingerprint: '8'.repeat(64),
    lifecycle_status: 'inactive',
    publication_status: 'draft',
    state_revision: 1,
    created_at: '2026-08-24T12:01:00Z',
    updated_at: '2026-08-24T12:01:00Z',
  },
};

const savedDraft = (idempotencyKey: string): AdminScenarioLifecycleResponse => ({
  ...SAVED_DRAFT,
  receipt: { ...SAVED_DRAFT.receipt, idempotency_key: idempotencyKey },
});

const definitiveDraftFailure = (
  idempotencyKey: string,
): AdminScenarioLifecycleResponse => ({
  receipt: {
    ...savedDraft(idempotencyKey).receipt,
    status: 'failed',
    after_revision: 0,
    result_fingerprint: null,
    result_code: 'scenario_version_already_exists',
  },
  version: null,
});

describe('ScenarioEditorPage', () => {
  const getScenarioEditorCatalog = vi.fn<() => Observable<ScenarioCompilerCatalog>>();
  const compileScenarioDraft = vi.fn<
    (payload: ScenarioDraft) => Observable<ScenarioCompilationResponse>
  >();
  const createScenarioDraft = vi.fn<
    (
      payload: ScenarioDraft,
      idempotencyKey: string,
    ) => Observable<AdminScenarioLifecycleResponse>
  >();

  beforeEach(() => {
    getScenarioEditorCatalog.mockReset();
    compileScenarioDraft.mockReset();
    createScenarioDraft.mockReset();
    getScenarioEditorCatalog.mockReturnValue(of(CATALOG));
    compileScenarioDraft.mockReturnValue(of(COMPILED));
    createScenarioDraft.mockImplementation((_payload, idempotencyKey) =>
      of(savedDraft(idempotencyKey)),
    );
    TestBed.configureTestingModule({
      imports: [ScenarioEditorPage],
      providers: [
        {
          provide: AdminApiService,
          useValue: {
            getScenarioEditorCatalog,
            compileScenarioDraft,
            createScenarioDraft,
          },
        },
        { provide: SESSION_STORAGE, useValue: new MemoryStorage() },
      ],
    });
  });

  it('loads the tenant catalog and exposes only structured bounded controls', () => {
    const fixture = configuredFixture();
    fixture.detectChanges();

    expect(getScenarioEditorCatalog).toHaveBeenCalledTimes(1);
    expect(fixture.componentInstance.catalog()).toEqual(CATALOG);
    const element = fixture.nativeElement as HTMLElement;
    expect(element.querySelector('textarea')).toBeNull();
    const buttonText = Array.from(element.querySelectorAll('button'))
      .map((button) => button.textContent?.trim().toLowerCase())
      .join(' ');
    expect(buttonText).not.toMatch(/save|publish|activate/);
    expect(element.textContent).toContain('exact granted purpose');
    expect(element.textContent).toContain('schemas');
  });

  it('compiles ordered bindings with server-owned refs, schemas, artifacts, and purpose', () => {
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.addBinding();
    page.bindings[0]!.bindingId = 'profile-root';
    page.bindings[0]!.timeoutMs = 4200;
    page.bindings[1]!.bindingId = 'profile-detail';
    page.bindings[1]!.dependencyId = 'profile-root';
    page.bindings[1]!.outputLimitBytes = 32000;

    page.compile();

    expect(compileScenarioDraft).toHaveBeenCalledWith({
      definition_id: 'customer-support',
      version: '1.0.0',
      base_profile_id: 'read-only-support',
      supported_intents: ['bonus_eligibility'],
      read_bindings: [
        {
          binding_id: 'profile-root',
          intent_id: 'bonus_eligibility',
          tool_ref: TOOL_REF,
          purpose: PURPOSE,
          input_schema_ref: INPUT_REF,
          output_schema_ref: OUTPUT_REF,
          argument_artifact_kinds: ['account_subject'],
          depends_on: [],
          timeout_ms: 4200,
          output_limit_bytes: 64000,
        },
        {
          binding_id: 'profile-detail',
          intent_id: 'bonus_eligibility',
          tool_ref: TOOL_REF,
          purpose: PURPOSE,
          input_schema_ref: INPUT_REF,
          output_schema_ref: OUTPUT_REF,
          argument_artifact_kinds: ['account_subject'],
          depends_on: ['profile-root'],
          timeout_ms: 5000,
          output_limit_bytes: 32000,
        },
      ],
    });
    expect(page.compilation()).toEqual(COMPILED);
  });

  it('offers dependency roots only from the same intent', () => {
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.toggleIntent('promotions');
    page.addBinding();
    page.addBinding();
    page.bindings[0]!.bindingId = 'bonus-root';
    page.bindings[1]!.bindingId = 'promotion-read';
    page.bindings[1]!.intentId = 'promotions';

    expect(page.dependencyCandidates(page.bindings[1]!)).toEqual([]);
    page.bindings[1]!.intentId = 'bonus_eligibility';
    expect(page.dependencyCandidates(page.bindings[1]!).map((item) => item.bindingId)).toEqual([
      'bonus-root',
    ]);
  });

  it('filters tools and purposes by the exact profile capability triple', () => {
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.toggleIntent('promotions');
    page.addBinding();
    const binding = page.bindings[0]!;

    expect(page.allowedToolsForIntent('bonus_eligibility').map((tool) => tool.tool_ref)).toEqual([
      TOOL_REF,
    ]);
    expect(page.grantedPurposes(binding)).toEqual([PURPOSE]);

    binding.intentId = 'promotions';
    page.onBindingIntentChanged(binding);
    expect(page.allowedToolsForIntent('promotions').map((tool) => tool.tool_ref)).toEqual([
      PROMOTIONS_TOOL_REF,
    ]);
    expect(page.selectedTool(binding)?.tool_ref).toEqual(PROMOTIONS_TOOL_REF);
    expect(page.grantedPurposes(binding)).toEqual([PROMOTIONS_PURPOSE]);
  });

  it('rejects cross-intent purpose laundering even when the tool exposes that purpose', () => {
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.bindings[0]!.purpose = TECHNICAL_PURPOSE;

    page.compile();

    expect(compileScenarioDraft).not.toHaveBeenCalled();
    expect(page.compileError()).toContain('intent, tool, and purpose capability');
  });

  it('cannot add reads for intents without a server-owned read capability', () => {
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('greeting');
    page.toggleIntent('unknown');

    expect(page.allowedToolsForIntent('greeting')).toEqual([]);
    expect(page.allowedToolsForIntent('unknown')).toEqual([]);
    expect(page.readCapableSelectedIntents()).toEqual([]);
    expect(page.canAddBinding()).toBe(false);
    page.addBinding();
    expect(page.bindings).toEqual([]);
  });

  it('allows a scenario broader than one run while enforcing worst-case run ceilings', () => {
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.toggleIntent('promotions');
    page.toggleIntent('technical_issue');
    page.toggleIntent('human_operator');
    page.addBinding();
    page.addBinding();
    page.addBinding();
    page.addBinding();
    page.addBinding();
    page.bindings[0]!.intentId = 'bonus_eligibility';
    page.bindings[1]!.intentId = 'bonus_eligibility';
    page.bindings[2]!.intentId = 'promotions';
    page.onBindingIntentChanged(page.bindings[2]!);
    page.bindings[3]!.intentId = 'technical_issue';
    page.onBindingIntentChanged(page.bindings[3]!);
    page.bindings[4]!.intentId = 'human_operator';
    page.onBindingIntentChanged(page.bindings[4]!);
    page.bindings[1]!.dependencyId = page.bindings[0]!.bindingId;

    expect(page.selectedIntents).toHaveLength(4);
    expect(page.bindings).toHaveLength(5);
    expect(page.worstCaseReadCount()).toBe(4);
    expect(page.worstCaseParallelReadCount()).toBe(3);
    page.compile();
    expect(compileScenarioDraft).toHaveBeenCalledTimes(1);
  });

  it('renders typed rejection diagnostics instead of an unstructured response', () => {
    compileScenarioDraft.mockReturnValue(of(REJECTED));
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.compile();
    fixture.detectChanges();

    expect(page.compilation()).toEqual(REJECTED);
    expect((fixture.nativeElement as HTMLElement).textContent).toContain(
      'read_capability_not_allowed',
    );
    expect((fixture.nativeElement as HTMLElement).textContent).toContain(
      'read_bindings › 0 › purpose',
    );
  });

  it('lets a tester persist only the structured draft after a successful compile', () => {
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();

    page.compile();
    page.saveDraft();

    expect(TestBed.inject(AdminSessionService).adminRole()).toBe('tester');
    expect(createScenarioDraft).toHaveBeenCalledTimes(1);
    const [payload, idempotencyKey] = createScenarioDraft.mock.calls[0]!;
    expect(payload).toEqual(compileScenarioDraft.mock.calls[0]![0]);
    expect(payload).not.toHaveProperty('tenant_id');
    expect(payload).not.toHaveProperty('role');
    expect(payload).not.toHaveProperty('publication_status');
    expect(idempotencyKey).toMatch(/^scenario-draft-[0-9a-f-]{36}$/);
    expect(page.draftSaveReceipt()?.receipt_id).toBe(SAVED_DRAFT.receipt.receipt_id);
    expect(page.draftSaveReceipt()?.idempotency_key).toBe(idempotencyKey);
  });

  it('reuses the draft idempotency key after a transport failure', () => {
    createScenarioDraft
      .mockReturnValueOnce(throwError(() => new Error('network failed')))
      .mockImplementationOnce((_payload, idempotencyKey) =>
        of(savedDraft(idempotencyKey)),
      );
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.compile();

    page.saveDraft();
    page.saveDraft();

    expect(createScenarioDraft).toHaveBeenCalledTimes(2);
    expect(createScenarioDraft.mock.calls[1]![1]).toBe(
      createScenarioDraft.mock.calls[0]![1],
    );
    expect(page.draftSaveReceipt()?.receipt_id).toBe(SAVED_DRAFT.receipt.receipt_id);
  });

  it('uses a new draft key after a definitive non-completed receipt', () => {
    createScenarioDraft
      .mockImplementationOnce((_payload, idempotencyKey) =>
        of(definitiveDraftFailure(idempotencyKey)),
      )
      .mockImplementationOnce((_payload, idempotencyKey) =>
        of(savedDraft(idempotencyKey)),
      );
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.compile();

    page.saveDraft();
    page.saveDraft();

    expect(createScenarioDraft).toHaveBeenCalledTimes(2);
    expect(createScenarioDraft.mock.calls[1]![1]).not.toBe(
      createScenarioDraft.mock.calls[0]![1],
    );
    expect(page.draftSaveReceipt()?.status).toBe('completed');
  });

  it.each([
    [
      'before revision',
      (response: AdminScenarioLifecycleResponse) => ({
        ...response,
        receipt: { ...response.receipt, before_revision: 1 },
      }),
    ],
    [
      'revision jump',
      (response: AdminScenarioLifecycleResponse) => ({
        ...response,
        receipt: { ...response.receipt, after_revision: 2 },
        version: { ...response.version!, state_revision: 2 },
      }),
    ],
    [
      'result fingerprint',
      (response: AdminScenarioLifecycleResponse) => ({
        ...response,
        version: { ...response.version!, record_fingerprint: '0'.repeat(64) },
      }),
    ],
    [
      'runtime lane',
      (response: AdminScenarioLifecycleResponse) => ({
        ...response,
        version: { ...response.version!, lane: 'action-runtime' as never },
      }),
    ],
  ])('rejects a saved draft response with mismatched %s', (_label, mutate) => {
    createScenarioDraft.mockImplementationOnce((_payload, idempotencyKey) =>
      of(mutate(savedDraft(idempotencyKey))),
    );
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.compile();

    page.saveDraft();

    expect(page.draftSaveReceipt()).toBeNull();
    expect(page.draftSaveError()).toContain('invalid');
  });

  it('drops a draft storage receipt that arrives after the tenant changes', () => {
    const pending = new Subject<AdminScenarioLifecycleResponse>();
    createScenarioDraft.mockReturnValue(pending);
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.compile();
    page.saveDraft();

    getScenarioEditorCatalog.mockReturnValue(
      of({ ...CATALOG, tenant_id: 'tenant-b' }),
    );
    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    fixture.detectChanges();
    pending.next(SAVED_DRAFT);

    expect(page.savingDraft()).toBe(false);
    expect(page.draftSaveReceipt()).toBeNull();
  });

  it('resets on a tenant switch and ignores the stale catalog response', () => {
    const tenantA = new Subject<ScenarioCompilerCatalog>();
    const tenantB = new Subject<ScenarioCompilerCatalog>();
    getScenarioEditorCatalog
      .mockReturnValueOnce(tenantA)
      .mockReturnValueOnce(tenantB);
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.definitionId = 'changed-draft';
    page.selectedIntents = ['greeting'];

    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    fixture.detectChanges();
    expect(page.definitionId).toBe('customer-support');
    expect(page.selectedIntents).toEqual([]);
    expect(page.catalog()).toBeNull();

    tenantA.next(CATALOG);
    expect(page.catalog()).toBeNull();
    const catalogB = { ...CATALOG, tenant_id: 'tenant-b' };
    tenantB.next(catalogB);
    expect(page.catalog()).toEqual(catalogB);
  });

  it('ignores a compile response that finishes after the tenant changes', () => {
    const pending = new Subject<ScenarioCompilationResponse>();
    compileScenarioDraft.mockReturnValue(pending);
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.compile();
    expect(page.compiling()).toBe(true);

    getScenarioEditorCatalog.mockReturnValue(
      of({ ...CATALOG, tenant_id: 'tenant-b' }),
    );
    TestBed.inject(AdminSessionService).setTenant('tenant-b');
    fixture.detectChanges();
    pending.next(COMPILED);

    expect(page.compiling()).toBe(false);
    expect(page.compilation()).toBeNull();
  });

  it('fails closed if a compiler response is not an inactive draft', () => {
    compileScenarioDraft.mockReturnValue(
      of({
        ...COMPILED,
        scenario: { ...COMPILED.scenario!, lifecycle_status: 'active' },
      }),
    );
    const fixture = configuredFixture();
    fixture.detectChanges();
    const page = fixture.componentInstance;
    page.toggleIntent('bonus_eligibility');
    page.addBinding();
    page.compile();

    expect(page.compilation()).toBeNull();
    expect(page.compileError()).toContain('safe draft lifecycle');
  });

  function configuredFixture() {
    const session = TestBed.inject(AdminSessionService);
    session.setTenant('tenant-a');
    session.setBearerToken('token-value');
    return TestBed.createComponent(ScenarioEditorPage);
  }
});
