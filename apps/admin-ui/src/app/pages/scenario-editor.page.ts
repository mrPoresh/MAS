import { Component, effect, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';

import { AdminApiService } from '../core/admin-api.service';
import { apiErrorMessage } from '../core/api-error';
import {
  AdminScenarioLifecycleReceipt,
  AdminScenarioLifecycleResponse,
  CompiledScenarioDefinition,
  ScenarioCatalogBaseProfile,
  ScenarioCatalogTool,
  ScenarioCompilationResponse,
  ScenarioCompilerCatalog,
  ScenarioDraft,
  ScenarioIntentId,
  VersionedReference,
} from '../core/api.models';
import { AdminSessionService } from '../core/admin-session.service';

interface EditableReadBinding {
  bindingId: string;
  intentId: ScenarioIntentId;
  toolKey: string;
  purpose: string;
  dependencyId: string;
  timeoutMs: number;
  outputLimitBytes: number;
}

@Component({
  selector: 'mas-scenario-editor-page',
  standalone: true,
  imports: [FormsModule],
  template: `
    <header class="page-header">
      <div>
        <p class="eyebrow">Bounded scenario authoring</p>
        <h1>Scenario editor</h1>
        <p class="subtitle">
          Select only server-catalogued intents, read tools, schemas, and exact tenant grants.
          Compilation validates an immutable candidate and returns an inactive draft.
        </p>
      </div>
      @if (catalog(); as currentCatalog) {
        <div class="catalog-badge">
          <span class="pill good">catalog loaded</span>
          <small class="mono">{{ referenceLabel(currentCatalog.compiler_ref) }}</small>
        </div>
      }
    </header>

    @if (!session.configured()) {
      <p class="notice" role="status">
        Configure a tenant and bearer token on the Environment page before authoring a scenario.
      </p>
    }

    @if (catalogError()) {
      <div class="error catalog-error" role="alert">
        <span>{{ catalogError() }}</span>
        <button class="btn" type="button" (click)="loadCatalog()">Retry catalog</button>
      </div>
    }

    @if (loadingCatalog()) {
      <div class="empty">Loading this tenant's allowlisted scenario catalog…</div>
    } @else if (catalog(); as currentCatalog) {
      <div class="editor-layout">
        <div class="editor-stack">
          <section class="card" aria-labelledby="scenario-metadata-heading">
            <div class="card-header">
              <div>
                <h2 id="scenario-metadata-heading">Draft identity</h2>
                <small class="section-hint">Tenant scope is supplied by the authenticated session.</small>
              </div>
              <span class="pill">{{ session.tenantId() }}</span>
            </div>
            <div class="form-grid">
              <label for="scenario-definition-id">
                Definition ID
                <input
                  id="scenario-definition-id"
                  name="definitionId"
                  autocomplete="off"
                  [(ngModel)]="definitionId"
                  (ngModelChange)="draftChanged()"
                  placeholder="customer-support"
                  required
                />
              </label>
              <label for="scenario-version">
                Version
                <input
                  id="scenario-version"
                  name="version"
                  autocomplete="off"
                  [(ngModel)]="version"
                  (ngModelChange)="draftChanged()"
                  placeholder="1.0.0"
                  required
                />
              </label>
              <label class="wide" for="scenario-base-profile">
                Base profile
                <select
                  id="scenario-base-profile"
                  name="baseProfile"
                  [(ngModel)]="baseProfileId"
                  (ngModelChange)="onBaseProfileChanged()"
                >
                  @for (profile of currentCatalog.base_profiles; track profile.profile_id) {
                    <option [value]="profile.profile_id">{{ profile.profile_id }}</option>
                  }
                </select>
                <small class="field-hint">
                  The profile fixes the allowed intent and tool boundary for this draft.
                </small>
              </label>
            </div>
          </section>

          <section class="card" aria-labelledby="scenario-intents-heading">
            <div class="card-header">
              <div>
                <h2 id="scenario-intents-heading">Supported intents</h2>
                <small class="section-hint">
                  Choose one or more scenario capabilities. A single run can combine at most
                  {{ currentCatalog.ceilings.max_intents_per_run }} of them.
                </small>
              </div>
              <span class="pill">
                {{ selectedIntents.length }}/{{ activeProfile()?.allowed_intents?.length ?? 0 }} selected
              </span>
            </div>
            <div class="intent-grid">
              @for (intent of activeProfile()?.allowed_intents ?? []; track intent) {
                <label class="intent-option" [class.selected]="isIntentSelected(intent)">
                  <input
                    type="checkbox"
                    [name]="'intent-' + intent"
                    [checked]="isIntentSelected(intent)"
                    (change)="toggleIntent(intent)"
                  />
                  <span>{{ intentLabel(intent) }}</span>
                  <small class="mono">{{ intent }}</small>
                </label>
              }
            </div>
          </section>

          <section class="card bindings-card" aria-labelledby="scenario-bindings-heading">
            <div class="card-header">
              <div>
                <h2 id="scenario-bindings-heading">Ordered read bindings</h2>
                <small class="section-hint">
                  Every read pins one catalog tool, its schemas, and one exact granted purpose.
                </small>
              </div>
              <button
                class="btn"
                type="button"
                (click)="addBinding()"
                [disabled]="!canAddBinding()"
              >
                Add read
              </button>
            </div>

            <div class="ceiling-strip" aria-label="Compilation ceilings">
              <span><strong>{{ bindings.length }}</strong>/{{ maxDraftBindings }} catalog bindings</span>
              <span><strong>{{ worstCaseReadCount() }}</strong>/{{ currentCatalog.ceilings.max_read_calls_per_run }} reads in any permitted run</span>
              <span><strong>{{ worstCaseParallelReadCount() }}</strong>/{{ currentCatalog.ceilings.max_parallel_reads_per_run }} parallel reads in any permitted run</span>
              <span><strong>1</strong> maximum dependency depth</span>
            </div>

            <div class="binding-list">
              @for (binding of bindings; track binding; let index = $index) {
                <article class="binding" [attr.aria-labelledby]="'binding-title-' + index">
                  <div class="binding-heading">
                    <div>
                      <span class="order mono">{{ index + 1 }}</span>
                      <h3 [id]="'binding-title-' + index">Read binding</h3>
                    </div>
                    <div class="binding-actions">
                      <button class="btn ghost" type="button" (click)="moveBinding(index, -1)" [disabled]="index === 0" [attr.aria-label]="'Move read ' + (index + 1) + ' up'">↑</button>
                      <button class="btn ghost" type="button" (click)="moveBinding(index, 1)" [disabled]="index === bindings.length - 1" [attr.aria-label]="'Move read ' + (index + 1) + ' down'">↓</button>
                      <button class="btn ghost remove" type="button" (click)="removeBinding(index)" [attr.aria-label]="'Remove read ' + (index + 1)">Remove</button>
                    </div>
                  </div>

                  <div class="form-grid binding-fields">
                    <label>
                      Binding ID
                      <input [name]="'bindingId' + index" [(ngModel)]="binding.bindingId" (ngModelChange)="draftChanged()" required />
                    </label>
                    <label>
                      Intent owner
                      <select [name]="'bindingIntent' + index" [(ngModel)]="binding.intentId" (ngModelChange)="onBindingIntentChanged(binding)">
                        @for (intent of readCapableSelectedIntents(); track intent) {
                          <option [value]="intent">{{ intent }}</option>
                        }
                      </select>
                    </label>
                    <label class="wide">
                      Allowlisted tool
                      <select [name]="'bindingTool' + index" [(ngModel)]="binding.toolKey" (ngModelChange)="onBindingToolChanged(binding)">
                        @for (tool of allowedToolsForIntent(binding.intentId); track referenceKey(tool.tool_ref)) {
                          <option [value]="referenceKey(tool.tool_ref)">{{ tool.tool_ref.definition_id }} · {{ tool.tool_ref.version }}</option>
                        }
                      </select>
                    </label>
                    <label class="wide">
                      Exact granted purpose
                      <select [name]="'bindingPurpose' + index" [(ngModel)]="binding.purpose" (ngModelChange)="draftChanged()">
                        @for (purpose of grantedPurposes(binding); track purpose) {
                          <option [value]="purpose">{{ purpose }}</option>
                        }
                      </select>
                    </label>
                    <label>
                      Same-intent dependency
                      <select [name]="'bindingDependency' + index" [(ngModel)]="binding.dependencyId" (ngModelChange)="draftChanged()">
                        <option value="">None — parallel root</option>
                        @for (candidate of dependencyCandidates(binding); track candidate.bindingId) {
                          <option [value]="candidate.bindingId">{{ candidate.bindingId }}</option>
                        }
                      </select>
                    </label>
                    <label>
                      Timeout (ms)
                      <input type="number" min="1" max="30000" step="1" [name]="'bindingTimeout' + index" [(ngModel)]="binding.timeoutMs" (ngModelChange)="draftChanged()" />
                    </label>
                    <label>
                      Output limit (bytes)
                      <input type="number" min="1" max="1000000" step="1" [name]="'bindingOutputLimit' + index" [(ngModel)]="binding.outputLimitBytes" (ngModelChange)="draftChanged()" />
                    </label>
                  </div>

                  @if (selectedTool(binding); as tool) {
                    <dl class="schema-locks">
                      <div>
                        <dt>Input schema</dt>
                        <dd class="mono">{{ referenceLabel(tool.input_schema_ref) }}</dd>
                      </div>
                      <div>
                        <dt>Output schema</dt>
                        <dd class="mono">{{ referenceLabel(tool.output_schema_ref) }}</dd>
                      </div>
                      <div>
                        <dt>Argument artifacts</dt>
                        <dd class="mono">{{ tool.input_artifact_kinds.join(', ') || 'none' }}</dd>
                      </div>
                    </dl>
                  }
                </article>
              } @empty {
                <div class="empty compact">Select an intent, then add an allowlisted read if the intent needs authoritative data.</div>
              }
            </div>
          </section>

          <div class="compile-bar">
            <div>
              <strong>Compile and save</strong>
              <small>Successful output is inactive/draft and can be saved durably.</small>
            </div>
            <div class="actions">
              <button class="btn ghost" type="button" (click)="resetDraft()">Reset draft</button>
              <button class="btn accent" type="button" (click)="compile()" [disabled]="compiling() || !session.configured()">
                {{ compiling() ? 'Compiling…' : 'Compile Draft' }}
              </button>
            </div>
          </div>
          @if (compileError()) {
            <p class="error" role="alert">{{ compileError() }}</p>
          }
        </div>

        <aside class="result-stack" aria-live="polite">
          @if (compilation(); as outcome) {
            <section class="card outcome-card">
              <div class="card-header">
                <h2>Compilation outcome</h2>
                <span class="pill" [class.good]="outcome.status === 'compiled'" [class.bad]="outcome.status === 'rejected'">{{ outcome.status }}</span>
              </div>
              <dl class="audit-grid">
                <dt>Compilation</dt><dd class="mono">{{ outcome.audit_trace.compilation_id }}</dd>
                <dt>Base profile</dt><dd>{{ outcome.audit_trace.base_profile_id }}</dd>
                <dt>Created</dt><dd>{{ outcome.audit_trace.created_at }}</dd>
                <dt>Draft fingerprint</dt><dd class="mono fingerprint">{{ outcome.audit_trace.draft_fingerprint }}</dd>
                <dt>Catalog fingerprint</dt><dd class="mono fingerprint">{{ outcome.audit_trace.catalog_fingerprint }}</dd>
              </dl>
            </section>

            @if (outcome.diagnostics.length) {
              <section class="card diagnostics" aria-labelledby="diagnostics-heading">
                <div class="card-header">
                  <h2 id="diagnostics-heading">Typed diagnostics</h2>
                  <span class="pill bad">{{ outcome.diagnostics.length }}</span>
                </div>
                <ol>
                  @for (diagnostic of outcome.diagnostics; track $index) {
                    <li>
                      <code>{{ diagnostic.code }}</code>
                      <strong>{{ diagnostic.path.join(' › ') || 'draft' }}</strong>
                      <p>{{ diagnostic.message }}</p>
                    </li>
                  }
                </ol>
              </section>
            }

            @if (outcome.scenario; as scenario) {
              <section class="card compiled-summary" aria-labelledby="compiled-summary-heading">
                <div class="card-header">
                  <h2 id="compiled-summary-heading">Compiled draft summary</h2>
                  <div class="status-pair">
                    <span class="pill good">{{ scenario.lifecycle_status }}</span>
                    <span class="pill good">{{ scenario.publication_status }}</span>
                  </div>
                </div>
                <p class="scenario-name mono">{{ referenceLabel(scenario.scenario_ref) }}</p>
                <div class="summary-counts">
                  <div><strong>{{ scenario.supported_intents.length }}</strong><small>intents</small></div>
                  <div><strong>{{ scenario.read_bindings.length }}</strong><small>reads</small></div>
                  <div><strong>{{ scenario.dependency_lock.tools.length }}</strong><small>pinned tools</small></div>
                </div>
                <div class="summary-section">
                  <h3>Supported intents</h3>
                  <div class="token-list">
                    @for (intent of scenario.supported_intents; track intent) { <span class="pill">{{ intent }}</span> }
                  </div>
                </div>
                <div class="summary-section">
                  <h3>Read order</h3>
                  <ol class="compiled-reads">
                    @for (read of scenario.read_bindings; track read.binding_id) {
                      <li><strong>{{ read.binding_id }}</strong><small>{{ read.intent_id }} · {{ read.tool_ref.definition_id }}</small></li>
                    } @empty {
                      <li class="muted">No read bindings.</li>
                    }
                  </ol>
                </div>
                <div class="draft-save">
                  <div>
                    <strong>Persist immutable draft</strong>
                    <small>
                      The server recompiles the structured authoring draft before storing it.
                      No tenant, role, or lifecycle authority is sent in the body.
                    </small>
                  </div>
                  <button
                    class="btn primary"
                    type="button"
                    (click)="saveDraft()"
                    [disabled]="savingDraft() || draftSaveReceipt() !== null || !canSaveDraft()"
                  >
                    {{ savingDraft() ? 'Saving…' : draftSaveReceipt() ? 'Draft saved' : 'Save durable draft' }}
                  </button>
                </div>
                @if (draftSaveError()) {
                  <p class="error" role="alert">{{ draftSaveError() }}</p>
                }
                @if (draftSaveReceipt(); as receipt) {
                  <p class="success" role="status">
                    Draft stored with receipt <span class="mono">{{ receipt.receipt_id }}</span>.
                    An owner can now publish it from Scenario versions.
                  </p>
                }
              </section>
            }
          } @else {
            <section class="card result-placeholder">
              <span aria-hidden="true">✓</span>
              <h2>Validation appears here</h2>
              <p>The server returns either typed diagnostics or an inactive draft summary with an auditable fingerprint.</p>
            </section>
          }
        </aside>
      </div>
    }
  `,
  styles: `
    .catalog-badge { display: grid; justify-items: end; gap: 7px; max-width: 340px; text-align: right; }
    .catalog-badge small { color: var(--muted); overflow-wrap: anywhere; }
    .catalog-error { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
    .editor-layout { display: grid; grid-template-columns: minmax(560px, 1.15fr) minmax(360px, .85fr); gap: 18px; align-items: start; }
    .editor-stack, .result-stack, .binding-list { display: grid; gap: 18px; }
    .result-stack { position: sticky; top: 24px; }
    .section-hint, .field-hint { display: block; margin-top: 5px; color: var(--muted); font-size: 10px; line-height: 1.5; }
    .intent-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 9px; }
    .intent-option { display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: center; gap: 5px 8px; min-width: 0; padding: 12px; border: 1px solid var(--line); border-radius: 9px; background: #fafbf9; cursor: pointer; }
    .intent-option.selected { border-color: #6aab91; background: var(--green-100); }
    .intent-option input { grid-row: 1 / 3; width: auto; }
    .intent-option span { overflow-wrap: anywhere; }
    .intent-option small { color: var(--muted); overflow-wrap: anywhere; font-size: 9px; }
    .ceiling-strip { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
    .ceiling-strip span { padding: 7px 9px; border-radius: 7px; background: #eef3f0; color: var(--muted); font: 600 9px/1 var(--font-mono); }
    .ceiling-strip strong { color: var(--ink); }
    .binding { padding: 17px; border: 1px solid var(--line); border-radius: 11px; background: #fbfcfa; }
    .binding-heading, .binding-heading > div, .binding-actions { display: flex; align-items: center; gap: 8px; }
    .binding-heading { justify-content: space-between; margin-bottom: 15px; }
    .binding-actions { flex-wrap: wrap; justify-content: flex-end; }
    .binding-actions .btn { padding: 7px 9px; }
    .binding-actions .remove { color: var(--red-700); }
    .order { display: grid; place-items: center; width: 25px; height: 25px; border-radius: 7px; background: var(--navy-950); color: white; font-size: 9px; }
    .schema-locks { display: grid; gap: 8px; margin: 14px 0 0; }
    .schema-locks div { min-width: 0; padding: 9px 10px; border-left: 3px solid #93aa9e; background: #f0f4f1; }
    .schema-locks dt { color: var(--muted); font-size: 9px; text-transform: uppercase; letter-spacing: .05em; }
    .schema-locks dd { margin: 4px 0 0; overflow-wrap: anywhere; font-size: 9px; }
    .compact { padding: 18px; }
    .compile-bar { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 17px 19px; border-radius: 12px; background: var(--navy-950); color: white; }
    .compile-bar strong, .compile-bar small { display: block; }
    .compile-bar small { margin-top: 5px; color: #9eafb8; font-size: 10px; }
    .compile-bar .btn.ghost { color: #c3cfd4; }
    .audit-grid { display: grid; grid-template-columns: 110px minmax(0, 1fr); gap: 9px 12px; margin: 0; font-size: 10px; }
    .audit-grid dt { color: var(--muted); }
    .audit-grid dd { min-width: 0; margin: 0; overflow-wrap: anywhere; }
    .fingerprint { font-size: 8px; }
    .diagnostics ol { display: grid; gap: 10px; margin: 0; padding: 0; list-style: none; }
    .diagnostics li { padding: 12px; border-left: 3px solid var(--red-700); border-radius: 7px; background: var(--red-100); }
    .diagnostics code, .diagnostics strong { display: block; overflow-wrap: anywhere; }
    .diagnostics code { color: var(--red-700); font-size: 9px; }
    .diagnostics strong { margin-top: 5px; font-size: 10px; }
    .diagnostics p { margin: 7px 0 0; font-size: 11px; line-height: 1.5; }
    .status-pair, .token-list { display: flex; flex-wrap: wrap; gap: 6px; }
    .scenario-name { margin: 0; padding: 11px; border-radius: 8px; background: #f2f5f3; overflow-wrap: anywhere; font-size: 10px; }
    .summary-counts { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 14px; }
    .summary-counts div { padding: 11px; border: 1px solid var(--line); border-radius: 8px; text-align: center; }
    .summary-counts strong, .summary-counts small { display: block; }
    .summary-counts strong { font: 700 18px/1 var(--font-mono); }
    .summary-counts small { margin-top: 6px; color: var(--muted); font-size: 9px; }
    .summary-section { margin-top: 17px; }
    .summary-section h3 { margin-bottom: 9px; }
    .compiled-reads { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; }
    .compiled-reads li { display: grid; gap: 4px; padding: 9px; border-radius: 7px; background: #f5f7f5; font-size: 10px; }
    .compiled-reads small { color: var(--muted); }
    .draft-save { display: flex; align-items: center; justify-content: space-between; gap: 14px; margin-top: 18px; padding-top: 16px; border-top: 1px solid var(--line); }
    .draft-save strong, .draft-save small { display: block; }
    .draft-save small { max-width: 360px; margin-top: 5px; color: var(--muted); font-size: 10px; line-height: 1.5; }
    .result-placeholder { min-height: 300px; display: grid; place-content: center; justify-items: center; text-align: center; color: var(--muted); }
    .result-placeholder > span { display: grid; place-items: center; width: 48px; height: 48px; border: 1px solid #a7b8af; border-radius: 50%; color: var(--green-700); font-size: 22px; }
    .result-placeholder h2 { margin-top: 13px; }
    .result-placeholder p { max-width: 290px; font-size: 11px; line-height: 1.6; }
    @media (max-width: 1190px) { .editor-layout { grid-template-columns: 1fr; } .result-stack { position: static; } }
    @media (max-width: 760px) { .intent-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    @media (max-width: 560px) { .intent-grid { grid-template-columns: 1fr; } .compile-bar, .catalog-error, .draft-save { align-items: stretch; flex-direction: column; } }
  `,
})
export class ScenarioEditorPage {
  private readonly api = inject(AdminApiService);
  readonly session = inject(AdminSessionService);
  readonly catalog = signal<ScenarioCompilerCatalog | null>(null);
  readonly compilation = signal<ScenarioCompilationResponse | null>(null);
  readonly loadingCatalog = signal(false);
  readonly compiling = signal(false);
  readonly savingDraft = signal(false);
  readonly catalogError = signal('');
  readonly compileError = signal('');
  readonly draftSaveError = signal('');
  readonly draftSaveReceipt = signal<AdminScenarioLifecycleReceipt | null>(null);

  definitionId = 'customer-support';
  version = '1.0.0';
  baseProfileId = '';
  selectedIntents: ScenarioIntentId[] = [];
  bindings: EditableReadBinding[] = [];
  readonly maxDraftBindings = 32;

  private loadedTenant = '';
  private requestedCatalogTenant = '';
  private catalogGeneration = 0;
  private compilationGeneration = 0;
  private draftSaveGeneration = 0;
  private compiledDraft: ScenarioDraft | null = null;
  private draftSaveIdempotencyKey = '';
  private nextBindingNumber = 1;

  private readonly tenantReload = effect(() => {
    const tenantId = this.session.tenantId();
    const configured = this.session.configured();
    if (tenantId !== this.loadedTenant) {
      this.loadedTenant = tenantId;
      this.invalidateRequests();
      this.clearTenantState();
    }
    if (configured && tenantId && this.requestedCatalogTenant !== tenantId) {
      this.loadCatalog();
    }
  });

  loadCatalog(): void {
    if (!this.session.configured()) {
      this.catalogError.set('Configure the tenant and bearer token first.');
      return;
    }
    const expectedTenant = this.session.tenantId();
    const generation = ++this.catalogGeneration;
    this.requestedCatalogTenant = expectedTenant;
    this.loadingCatalog.set(true);
    this.catalogError.set('');
    this.api.getScenarioEditorCatalog().subscribe({
      next: (catalog) => {
        if (generation !== this.catalogGeneration || this.session.tenantId() !== expectedTenant) {
          return;
        }
        this.loadingCatalog.set(false);
        if (catalog.tenant_id !== expectedTenant) {
          this.requestedCatalogTenant = '';
          this.catalogError.set('The API returned a scenario catalog for another tenant.');
          return;
        }
        this.catalog.set(catalog);
        this.initializeDraft(catalog);
      },
      error: (error: unknown) => {
        if (generation !== this.catalogGeneration || this.session.tenantId() !== expectedTenant) {
          return;
        }
        this.loadingCatalog.set(false);
        this.requestedCatalogTenant = '';
        this.catalogError.set(apiErrorMessage(error, 'Scenario catalog failed safely'));
      },
    });
  }

  activeProfile(): ScenarioCatalogBaseProfile | null {
    return this.catalog()?.base_profiles.find((profile) => profile.profile_id === this.baseProfileId) ?? null;
  }

  allowedToolsForIntent(intent: ScenarioIntentId): readonly ScenarioCatalogTool[] {
    const catalog = this.catalog();
    const profile = this.activeProfile();
    if (!catalog || !profile) {
      return [];
    }
    const allowed = new Set(
      profile.read_capabilities
        .filter((capability) => capability.intent_id === intent)
        .map((capability) => this.referenceKey(capability.tool_ref)),
    );
    return catalog.tools.filter((tool) => allowed.has(this.referenceKey(tool.tool_ref)));
  }

  selectedTool(binding: EditableReadBinding): ScenarioCatalogTool | null {
    return this.allowedToolsForIntent(binding.intentId).find((tool) => this.referenceKey(tool.tool_ref) === binding.toolKey) ?? null;
  }

  grantedPurposes(binding: EditableReadBinding): readonly string[] {
    const profile = this.activeProfile();
    if (!profile) {
      return [];
    }
    return profile.read_capabilities
      .filter((capability) =>
        capability.intent_id === binding.intentId &&
        this.referenceKey(capability.tool_ref) === binding.toolKey,
      )
      .map((capability) => capability.purpose);
  }

  canAddBinding(): boolean {
    return (
      this.bindings.length < this.maxDraftBindings &&
      this.selectedIntents.some((intent) => this.allowedToolsForIntent(intent).length > 0)
    );
  }

  readCapableSelectedIntents(): readonly ScenarioIntentId[] {
    return this.selectedIntents.filter(
      (intent) => this.allowedToolsForIntent(intent).length > 0,
    );
  }

  referenceKey(reference: VersionedReference): string {
    return [reference.kind, reference.definition_id, reference.version, reference.fingerprint].join(':');
  }

  referenceLabel(reference: VersionedReference): string {
    return `${reference.definition_id}@${reference.version} · ${reference.fingerprint.slice(0, 12)}`;
  }

  onBaseProfileChanged(): void {
    this.selectedIntents = [];
    this.bindings = [];
    this.nextBindingNumber = 1;
    this.clearCompilation();
  }

  isIntentSelected(intent: ScenarioIntentId): boolean {
    return this.selectedIntents.includes(intent);
  }

  toggleIntent(intent: ScenarioIntentId): void {
    const index = this.selectedIntents.indexOf(intent);
    if (index >= 0) {
      this.selectedIntents.splice(index, 1);
      this.bindings = this.bindings.filter((binding) => binding.intentId !== intent);
      this.removeMissingDependencies();
    } else {
      if (this.activeProfile()?.allowed_intents.includes(intent)) {
        this.selectedIntents.push(intent);
      }
    }
    this.clearCompilation();
  }

  intentLabel(intent: ScenarioIntentId): string {
    return intent.split('_').map((part) => `${part[0]?.toUpperCase() ?? ''}${part.slice(1)}`).join(' ');
  }

  addBinding(): void {
    const catalog = this.catalog();
    const intent = this.readCapableSelectedIntents()[0];
    const tool = intent ? this.allowedToolsForIntent(intent)[0] : undefined;
    if (!catalog || !tool || !intent || this.bindings.length >= this.maxDraftBindings) {
      return;
    }
    const existingIds = new Set(this.bindings.map((binding) => binding.bindingId));
    let bindingId = '';
    do {
      bindingId = `read-${this.nextBindingNumber++}`;
    } while (existingIds.has(bindingId));
    this.bindings.push({
      bindingId,
      intentId: intent,
      toolKey: this.referenceKey(tool.tool_ref),
      purpose: this.firstGrantedPurpose(intent, tool.tool_ref),
      dependencyId: '',
      timeoutMs: 5_000,
      outputLimitBytes: 64_000,
    });
    this.clearCompilation();
  }

  removeBinding(index: number): void {
    this.bindings.splice(index, 1);
    this.removeMissingDependencies();
    this.clearCompilation();
  }

  moveBinding(index: number, offset: -1 | 1): void {
    const target = index + offset;
    if (target < 0 || target >= this.bindings.length) {
      return;
    }
    [this.bindings[index], this.bindings[target]] = [this.bindings[target]!, this.bindings[index]!];
    this.bindings = [...this.bindings];
    this.clearCompilation();
  }

  onBindingIntentChanged(binding: EditableReadBinding): void {
    const tool = this.allowedToolsForIntent(binding.intentId)[0];
    binding.toolKey = tool ? this.referenceKey(tool.tool_ref) : '';
    binding.purpose = tool ? this.firstGrantedPurpose(binding.intentId, tool.tool_ref) : '';
    if (!this.dependencyCandidates(binding).some((candidate) => candidate.bindingId === binding.dependencyId)) {
      binding.dependencyId = '';
    }
    this.clearCompilation();
  }

  onBindingToolChanged(binding: EditableReadBinding): void {
    binding.purpose = this.grantedPurposes(binding)[0] ?? '';
    this.clearCompilation();
  }

  dependencyCandidates(binding: EditableReadBinding): readonly EditableReadBinding[] {
    return this.bindings.filter((candidate) =>
      candidate !== binding &&
      candidate.intentId === binding.intentId &&
      candidate.dependencyId === '',
    );
  }

  worstCaseReadCount(): number {
    return this.worstCaseCount(() => true);
  }

  worstCaseParallelReadCount(): number {
    return Math.max(
      this.worstCaseCount((binding) => !binding.dependencyId),
      this.worstCaseCount((binding) => Boolean(binding.dependencyId)),
    );
  }

  draftChanged(): void {
    this.clearCompilation();
  }

  resetDraft(): void {
    const catalog = this.catalog();
    if (catalog) {
      this.initializeDraft(catalog);
    }
  }

  compile(): void {
    this.compileError.set('');
    this.compilation.set(null);
    this.clearDraftSave();
    const payload = this.validatedDraft();
    if (!payload) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    const generation = ++this.compilationGeneration;
    this.compiling.set(true);
    this.api.compileScenarioDraft(payload).subscribe({
      next: (outcome) => {
        if (generation !== this.compilationGeneration || this.session.tenantId() !== expectedTenant) {
          return;
        }
        this.compiling.set(false);
        if (
          outcome.audit_trace.tenant_id !== expectedTenant ||
          (outcome.scenario !== null && outcome.scenario.tenant_id !== expectedTenant)
        ) {
          this.compileError.set('The API returned a compilation for another tenant.');
          return;
        }
        if (
          outcome.scenario !== null &&
          (outcome.scenario.lifecycle_status !== 'inactive' || outcome.scenario.publication_status !== 'draft')
        ) {
          this.compileError.set('The compiler returned a scenario outside the safe draft lifecycle.');
          return;
        }
        this.compilation.set(outcome);
        if (outcome.status === 'compiled' && outcome.scenario !== null) {
          this.compiledDraft = payload;
          this.draftSaveIdempotencyKey = `scenario-draft-${globalThis.crypto.randomUUID()}`;
        }
      },
      error: (error: unknown) => {
        if (generation !== this.compilationGeneration || this.session.tenantId() !== expectedTenant) {
          return;
        }
        this.compiling.set(false);
        this.compileError.set(apiErrorMessage(error, 'Scenario compilation failed safely'));
      },
    });
  }

  canSaveDraft(): boolean {
    const outcome = this.compilation();
    return this.session.configured() &&
      this.compiledDraft !== null &&
      outcome?.status === 'compiled' &&
      outcome.scenario !== null &&
      outcome.scenario.tenant_id === this.session.tenantId();
  }

  saveDraft(): void {
    const payload = this.compiledDraft;
    const scenario = this.compilation()?.scenario;
    if (
      !payload ||
      !scenario ||
      !this.canSaveDraft() ||
      this.savingDraft() ||
      this.draftSaveReceipt() !== null
    ) {
      return;
    }
    const expectedTenant = this.session.tenantId();
    const expectedRef = scenario.scenario_ref;
    const generation = ++this.draftSaveGeneration;
    this.savingDraft.set(true);
    this.draftSaveError.set('');
    this.api.createScenarioDraft(payload, this.draftSaveIdempotencyKey).subscribe({
      next: (response) => {
        if (
          generation !== this.draftSaveGeneration ||
          this.session.tenantId() !== expectedTenant
        ) {
          return;
        }
        this.savingDraft.set(false);
        if (!this.validDraftStorageResponse(
          response,
          expectedTenant,
          scenario,
          this.draftSaveIdempotencyKey,
        )) {
          this.draftSaveError.set('The API returned an invalid scenario draft receipt.');
          return;
        }
        const receipt = response.receipt;
        if (receipt.status !== 'completed') {
          this.draftSaveIdempotencyKey =
            `scenario-draft-${globalThis.crypto.randomUUID()}`;
          this.draftSaveError.set(`Draft storage did not complete: ${receipt.result_code}.`);
          return;
        }
        this.draftSaveReceipt.set(receipt);
      },
      error: (error: unknown) => {
        if (
          generation !== this.draftSaveGeneration ||
          this.session.tenantId() !== expectedTenant
        ) {
          return;
        }
        this.savingDraft.set(false);
        this.draftSaveError.set(apiErrorMessage(error, 'Scenario draft storage failed safely'));
      },
    });
  }

  private validDraftStorageResponse(
    response: AdminScenarioLifecycleResponse,
    tenantId: string,
    expectedScenario: CompiledScenarioDefinition,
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
      receipt.command_ref.tenant_id !== tenantId ||
      receipt.command_ref.artifact_kind !== 'scenario_lifecycle_command' ||
      receipt.operation !== 'create_draft' ||
      receipt.idempotency_key !== idempotencyKey ||
      this.referenceKey(receipt.scenario_ref) !==
        this.referenceKey(expectedScenario.scenario_ref)
    ) {
      return false;
    }
    if (receipt.status !== 'completed') {
      return response.version === null &&
        receipt.after_revision === receipt.before_revision &&
        receipt.result_fingerprint === null;
    }

    const result = response.version;
    return result !== null &&
      receipt.before_revision === 0 &&
      receipt.after_revision === 1 &&
      receipt.result_fingerprint !== null &&
      result.schema_version === '1.0' &&
      result.tenant_id === tenantId &&
      result.lane === 'read-runtime' &&
      result.provenance === 'authority-free' &&
      result.definition.tenant_id === tenantId &&
      this.referenceKey(result.definition.scenario_ref) ===
        this.referenceKey(expectedScenario.scenario_ref) &&
      JSON.stringify(result.definition) === JSON.stringify(expectedScenario) &&
      result.lifecycle_status === 'inactive' &&
      result.publication_status === 'draft' &&
      result.state_revision === receipt.after_revision &&
      result.created_at === receipt.completed_at &&
      result.updated_at === receipt.completed_at &&
      result.record_fingerprint === receipt.result_fingerprint;
  }

  private validatedDraft(): ScenarioDraft | null {
    const catalog = this.catalog();
    const profile = this.activeProfile();
    if (!this.session.configured() || !catalog || catalog.tenant_id !== this.session.tenantId() || !profile) {
      this.compileError.set('Load the current tenant catalog before compiling.');
      return null;
    }
    const definitionId = this.definitionId.trim();
    const version = this.version.trim();
    if (!/^[a-z][a-z0-9_.-]{1,79}$/.test(definitionId)) {
      this.compileError.set('Definition ID must start with a lowercase letter and use only lowercase letters, digits, dot, dash, or underscore.');
      return null;
    }
    if (!/^[0-9]+\.[0-9]+\.[0-9]+(?:-[a-z0-9.-]+)?$/.test(version)) {
      this.compileError.set('Version must be a semantic version such as 1.0.0 or 1.0.0-rc.1.');
      return null;
    }
    if (this.selectedIntents.length < 1 || this.selectedIntents.length > profile.allowed_intents.length) {
      this.compileError.set('Choose at least one supported intent from the base profile.');
      return null;
    }
    if (new Set(this.selectedIntents).size !== this.selectedIntents.length || this.selectedIntents.some((intent) => !profile.allowed_intents.includes(intent))) {
      this.compileError.set('Every selected intent must be unique and allowed by the base profile.');
      return null;
    }
    if (this.bindings.length > this.maxDraftBindings) {
      this.compileError.set(`The draft exceeds the ${this.maxDraftBindings}-binding authoring ceiling.`);
      return null;
    }
    if (this.worstCaseReadCount() > catalog.ceilings.max_read_calls_per_run) {
      this.compileError.set(`A permitted intent combination exceeds the ${catalog.ceilings.max_read_calls_per_run}-read runtime ceiling.`);
      return null;
    }
    if (this.worstCaseParallelReadCount() > catalog.ceilings.max_parallel_reads_per_run) {
      this.compileError.set(`A permitted intent combination exceeds the ${catalog.ceilings.max_parallel_reads_per_run}-parallel-read runtime ceiling.`);
      return null;
    }
    const ids = this.bindings.map((binding) => binding.bindingId.trim());
    if (ids.some((id) => !/^[a-z][a-z0-9_.-]{1,79}$/.test(id)) || new Set(ids).size !== ids.length) {
      this.compileError.set('Read binding IDs must be unique bounded lowercase identifiers.');
      return null;
    }

    const readBindings = [];
    for (const [index, binding] of this.bindings.entries()) {
      const tool = this.selectedTool(binding);
      if (
        !tool ||
        !this.selectedIntents.includes(binding.intentId) ||
        !this.grantedPurposes(binding).includes(binding.purpose)
      ) {
        this.compileError.set(`Read ${index + 1} must use an exact intent, tool, and purpose capability from the base profile.`);
        return null;
      }
      if (!Number.isInteger(binding.timeoutMs) || binding.timeoutMs < 1 || binding.timeoutMs > 30_000) {
        this.compileError.set(`Read ${index + 1} timeout must be an integer from 1 to 30000 ms.`);
        return null;
      }
      if (!Number.isInteger(binding.outputLimitBytes) || binding.outputLimitBytes < 1 || binding.outputLimitBytes > 1_000_000) {
        this.compileError.set(`Read ${index + 1} output limit must be an integer from 1 to 1000000 bytes.`);
        return null;
      }
      const dependency = binding.dependencyId
        ? this.bindings.find((candidate) => candidate.bindingId.trim() === binding.dependencyId)
        : null;
      if (binding.dependencyId && (!dependency || dependency === binding || dependency.intentId !== binding.intentId || dependency.dependencyId)) {
        this.compileError.set(`Read ${index + 1} dependency must be a root read owned by the same intent.`);
        return null;
      }
      readBindings.push({
        binding_id: ids[index]!,
        intent_id: binding.intentId,
        tool_ref: tool.tool_ref,
        purpose: binding.purpose,
        input_schema_ref: tool.input_schema_ref,
        output_schema_ref: tool.output_schema_ref,
        argument_artifact_kinds: tool.input_artifact_kinds,
        depends_on: binding.dependencyId ? [binding.dependencyId] : [],
        timeout_ms: binding.timeoutMs,
        output_limit_bytes: binding.outputLimitBytes,
      });
    }
    return {
      definition_id: definitionId,
      version,
      base_profile_id: profile.profile_id,
      supported_intents: [...this.selectedIntents],
      read_bindings: readBindings,
    };
  }

  private initializeDraft(catalog: ScenarioCompilerCatalog): void {
    this.definitionId = 'customer-support';
    this.version = '1.0.0';
    this.baseProfileId = catalog.base_profiles[0]?.profile_id ?? '';
    this.selectedIntents = [];
    this.bindings = [];
    this.nextBindingNumber = 1;
    this.clearCompilation();
  }

  private firstGrantedPurpose(
    intent: ScenarioIntentId,
    toolRef: VersionedReference,
  ): string {
    const toolKey = this.referenceKey(toolRef);
    return this.activeProfile()?.read_capabilities.find(
      (capability) =>
        capability.intent_id === intent &&
        this.referenceKey(capability.tool_ref) === toolKey,
    )?.purpose ?? '';
  }

  private worstCaseCount(include: (binding: EditableReadBinding) => boolean): number {
    const runIntentLimit = this.catalog()?.ceilings.max_intents_per_run ?? 0;
    const counts = this.selectedIntents
      .map((intent) => this.bindings.filter((binding) => binding.intentId === intent && include(binding)).length)
      .sort((left, right) => right - left);
    return counts.slice(0, runIntentLimit).reduce((total, count) => total + count, 0);
  }

  private clearCompilation(): void {
    this.compilationGeneration += 1;
    this.compiling.set(false);
    this.compilation.set(null);
    this.compileError.set('');
    this.clearDraftSave();
  }

  private clearDraftSave(): void {
    this.draftSaveGeneration += 1;
    this.savingDraft.set(false);
    this.compiledDraft = null;
    this.draftSaveIdempotencyKey = '';
    this.draftSaveError.set('');
    this.draftSaveReceipt.set(null);
  }

  private removeMissingDependencies(): void {
    const ids = new Set(this.bindings.map((binding) => binding.bindingId));
    for (const binding of this.bindings) {
      if (binding.dependencyId && !ids.has(binding.dependencyId)) {
        binding.dependencyId = '';
      }
    }
  }

  private invalidateRequests(): void {
    this.catalogGeneration += 1;
    this.compilationGeneration += 1;
    this.draftSaveGeneration += 1;
    this.loadingCatalog.set(false);
    this.compiling.set(false);
    this.savingDraft.set(false);
  }

  private clearTenantState(): void {
    this.requestedCatalogTenant = '';
    this.catalog.set(null);
    this.compilation.set(null);
    this.catalogError.set('');
    this.compileError.set('');
    this.clearDraftSave();
    this.definitionId = 'customer-support';
    this.version = '1.0.0';
    this.baseProfileId = '';
    this.selectedIntents = [];
    this.bindings = [];
    this.nextBindingNumber = 1;
  }
}
