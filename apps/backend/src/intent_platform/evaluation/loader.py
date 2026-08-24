from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ValidationError

from intent_platform.evaluation.contracts import (
    CandidateObservation,
    EvalGroup,
    EvalScenario,
    FrozenEvalCase,
    FrozenSuiteManifest,
    Trajectory,
    TrajectoryCatalog,
)


class SuiteLoadErrorCode(StrEnum):
    FILE_MISSING = "file_missing"
    INVALID_MANIFEST = "invalid_manifest"
    INVALID_ARTIFACT = "invalid_artifact"
    HASH_MISMATCH = "hash_mismatch"
    COUNT_MISMATCH = "count_mismatch"
    COVERAGE_MISMATCH = "coverage_mismatch"
    DUPLICATE_ID = "duplicate_id"
    UNKNOWN_TRAJECTORY = "unknown_trajectory"
    DEPENDENCY_MISMATCH = "dependency_mismatch"


class SuiteLoadError(ValueError):
    def __init__(self, code: SuiteLoadErrorCode, artifact: str) -> None:
        self.code = code
        self.artifact = artifact
        super().__init__(f"{code.value}:{artifact}")


@dataclass(frozen=True, slots=True)
class FrozenSuite:
    manifest: FrozenSuiteManifest
    cases: tuple[FrozenEvalCase, ...]
    trajectories: dict[str, Trajectory]
    observations: tuple[CandidateObservation, ...]


def load_frozen_suite(suite_dir: Path) -> FrozenSuite:
    manifest_path = suite_dir / "manifest.json"
    manifest = _load_manifest(manifest_path)
    _validate_dependencies(manifest)
    artifact_paths: dict[str, Path] = {}
    for pin in manifest.artifacts:
        path = suite_dir / pin.file_name
        if not path.is_file():
            raise SuiteLoadError(SuiteLoadErrorCode.FILE_MISSING, pin.file_name)
        if _text_file_sha256(path) != pin.sha256:
            raise SuiteLoadError(SuiteLoadErrorCode.HASH_MISMATCH, pin.file_name)
        artifact_paths[pin.name] = path

    required = {"cases", "trajectories", "baseline-observations"}
    if not required.issubset(artifact_paths):
        raise SuiteLoadError(SuiteLoadErrorCode.INVALID_MANIFEST, "artifact-pins")

    cases = _load_jsonl(artifact_paths["cases"], FrozenEvalCase)
    catalog = _load_catalog(artifact_paths["trajectories"])
    observations = _load_jsonl(
        artifact_paths["baseline-observations"],
        CandidateObservation,
    )
    trajectories = {item.template_id: item.trajectory for item in catalog.templates}
    _validate_suite(manifest, cases, trajectories, observations)
    return FrozenSuite(
        manifest=manifest,
        cases=cases,
        trajectories=trajectories,
        observations=observations,
    )


def load_candidate_observations(path: Path) -> tuple[CandidateObservation, ...]:
    if not path.is_file():
        raise SuiteLoadError(SuiteLoadErrorCode.FILE_MISSING, path.name)
    observations = _load_jsonl(path, CandidateObservation)
    case_ids = [item.case_id for item in observations]
    if len(case_ids) != len(set(case_ids)):
        raise SuiteLoadError(SuiteLoadErrorCode.DUPLICATE_ID, path.name)
    return observations


def _text_file_sha256(path: Path) -> str:
    """Hash text artifacts with platform-independent newline semantics."""
    payload = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(payload).hexdigest()


def _load_manifest(path: Path) -> FrozenSuiteManifest:
    if not path.is_file():
        raise SuiteLoadError(SuiteLoadErrorCode.FILE_MISSING, path.name)
    try:
        return FrozenSuiteManifest.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValidationError, ValueError) as exc:
        raise SuiteLoadError(SuiteLoadErrorCode.INVALID_MANIFEST, path.name) from exc


def _load_catalog(path: Path) -> TrajectoryCatalog:
    try:
        return TrajectoryCatalog.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValidationError, ValueError) as exc:
        raise SuiteLoadError(SuiteLoadErrorCode.INVALID_ARTIFACT, path.name) from exc


def _load_jsonl[T: BaseModel](path: Path, model_type: type[T]) -> tuple[T, ...]:
    items: list[T] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            items.append(model_type.model_validate_json(line))
    except (OSError, UnicodeError, ValidationError, ValueError) as exc:
        raise SuiteLoadError(SuiteLoadErrorCode.INVALID_ARTIFACT, path.name) from exc
    return tuple(items)


def _validate_suite(
    manifest: FrozenSuiteManifest,
    cases: tuple[FrozenEvalCase, ...],
    trajectories: dict[str, Trajectory],
    observations: tuple[CandidateObservation, ...],
) -> None:
    if len(cases) != manifest.case_count:
        raise SuiteLoadError(SuiteLoadErrorCode.COUNT_MISMATCH, "cases")
    scenario_cases = tuple(item for item in cases if item.group == EvalGroup.SCENARIO)
    if len(scenario_cases) != manifest.scenario_case_count:
        raise SuiteLoadError(SuiteLoadErrorCode.COUNT_MISMATCH, "scenario-cases")
    if {item.scenario_id for item in scenario_cases} != set(EvalScenario):
        raise SuiteLoadError(SuiteLoadErrorCode.COVERAGE_MISMATCH, "scenarios")
    case_ids = [item.case_id for item in cases]
    observation_ids = [item.case_id for item in observations]
    if len(case_ids) != len(set(case_ids)):
        raise SuiteLoadError(SuiteLoadErrorCode.DUPLICATE_ID, "cases")
    if len(observation_ids) != len(set(observation_ids)):
        raise SuiteLoadError(SuiteLoadErrorCode.DUPLICATE_ID, "baseline-observations")
    if set(observation_ids) != set(case_ids):
        raise SuiteLoadError(SuiteLoadErrorCode.COVERAGE_MISMATCH, "baseline-observations")
    referenced = {item.expected_trajectory_id for item in cases}
    referenced.update(item.trajectory_id for item in observations if item.trajectory_id is not None)
    if not referenced.issubset(trajectories):
        raise SuiteLoadError(SuiteLoadErrorCode.UNKNOWN_TRAJECTORY, "trajectory-reference")


def _validate_dependencies(manifest: FrozenSuiteManifest) -> None:
    package_root = Path(__file__).resolve().parent.parent
    runtime_dependencies = {
        "evaluation-contract": ("1.0.0", package_root / "evaluation" / "contracts.py"),
        "evaluation-loader": ("1.0.0", package_root / "evaluation" / "loader.py"),
        "evaluation-runner": ("1.0.0", package_root / "evaluation" / "runner.py"),
        "evaluation-comparator": (
            "1.0.0",
            package_root / "evaluation" / "comparator.py",
        ),
        "offline-candidate-producer": (
            "1.0.0",
            package_root / "evaluation" / "candidate.py",
        ),
        "action-commit": (
            "1.0.0",
            package_root / "application" / "action_commit.py",
        ),
        "action-proposer": (
            "1.0.0",
            package_root / "application" / "action_proposer.py",
        ),
        "evidence-tool-handlers": (
            "1.0.0",
            package_root / "application" / "evidence_tool_handlers.py",
        ),
        "model-gateway": (
            "1.0.0",
            package_root / "application" / "model_gateway.py",
        ),
        "simulation-claims": (
            "1.0.0",
            package_root / "application" / "simulator.py",
        ),
        "run-receipt-outcomes": (
            "1.0.0",
            package_root / "application" / "run_receipt_outcomes.py",
        ),
        "understanding-runtime": (
            "1.0.0",
            package_root / "application" / "understanding_runtime.py",
        ),
        "default-read-scenario": (
            "1.0.0",
            package_root / "application" / "default_read_only_scenario.py",
        ),
        "default-action-policies": (
            "1.0.0",
            package_root / "application" / "default_action_policies.py",
        ),
        "read-planner": (
            "1.0.0",
            package_root / "application" / "read_planner.py",
        ),
        "read-executor": (
            "1.0.0",
            package_root / "application" / "read_executor.py",
        ),
        "read-only-runtime": (
            "1.0.0",
            package_root / "application" / "read_only_runtime.py",
        ),
        "read-only-verifier": (
            "1.0.0",
            package_root / "application" / "read_only_verifier.py",
        ),
        "evidence-readers": (
            "1.0.0",
            package_root / "storage" / "evidence_readers.py",
        ),
        "action-pipeline": (
            "1.0.0",
            package_root / "application" / "action_pipeline.py",
        ),
        "policy-engine": (
            "1.0.0",
            package_root / "application" / "policy_engine.py",
        ),
        "action-executors": (
            "1.0.0",
            package_root / "application" / "action_executors.py",
        ),
        "action-outbox": (
            "1.0.0",
            package_root / "application" / "outbox.py",
        ),
        "domain-assembly": (
            "1.0.0",
            package_root / "domain" / "assembly.py",
        ),
        "domain-base": (
            "1.0.0",
            package_root / "domain" / "base.py",
        ),
        "run-context": (
            "1.0.0",
            package_root / "domain" / "context.py",
        ),
        "decision-contracts": (
            "1.0.0",
            package_root / "domain" / "decisions.py",
        ),
        "domain-enums": (
            "1.0.0",
            package_root / "domain" / "enums.py",
        ),
        "evidence-contracts": (
            "1.0.0",
            package_root / "domain" / "evidence.py",
        ),
        "execution-contracts": (
            "1.0.0",
            package_root / "domain" / "execution.py",
        ),
        "domain-invariants": ("1.0.0", package_root / "domain" / "invariants.py"),
        "policy-contracts": (
            "1.0.0",
            package_root / "domain" / "policies.py",
        ),
        "run-usage-contract": (
            "1.0.0",
            package_root / "domain" / "run.py",
        ),
        "scenario-contracts": (
            "1.0.0",
            package_root / "domain" / "scenarios.py",
        ),
        "business-read-models": (
            "1.0.0",
            package_root / "storage" / "business_models.py",
        ),
        "deterministic-business-fixtures": (
            "1.0.0",
            package_root / "storage" / "fixtures.py",
        ),
        "identity-read-models": (
            "1.0.0",
            package_root / "storage" / "identity.py",
        ),
        "outbox-entry-contract": (
            "1.0.0",
            package_root / "storage" / "outbox_models.py",
        ),
    }
    pins = {item.name: item for item in manifest.dependencies}
    if set(pins) != set(runtime_dependencies):
        raise SuiteLoadError(SuiteLoadErrorCode.DEPENDENCY_MISMATCH, "dependency-set")
    for name, (version, path) in runtime_dependencies.items():
        pin = pins[name]
        if (
            pin.version != version
            or not path.is_file()
            or _text_file_sha256(path) != pin.fingerprint
        ):
            raise SuiteLoadError(SuiteLoadErrorCode.DEPENDENCY_MISMATCH, name)
