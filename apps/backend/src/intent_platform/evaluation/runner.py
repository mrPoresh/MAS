from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from intent_platform.evaluation.comparator import compare_trajectories
from intent_platform.evaluation.contracts import (
    CandidateObservation,
    CaseEvaluation,
    EvalGroup,
    EvaluationReport,
    GroupSummary,
    MismatchSeverity,
    Trajectory,
    TrajectoryMismatch,
)
from intent_platform.evaluation.loader import FrozenSuite


class EvaluationInputErrorCode(StrEnum):
    CANDIDATE_REQUIRED = "candidate_required"
    DUPLICATE_CASE = "duplicate_case"
    CASE_COVERAGE = "case_coverage"
    TEMPLATE_ALIAS_NOT_ALLOWED = "template_alias_not_allowed"


class EvaluationInputError(ValueError):
    def __init__(self, code: EvaluationInputErrorCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True, slots=True)
class EvaluationRunner:
    suite: FrozenSuite

    def run(
        self,
        observations: tuple[CandidateObservation, ...] | None = None,
    ) -> EvaluationReport:
        if observations is None:
            raise EvaluationInputError(EvaluationInputErrorCode.CANDIDATE_REQUIRED)
        selected = observations
        observation_ids = [item.case_id for item in selected]
        expected_ids = {item.case_id for item in self.suite.cases}
        if len(observation_ids) != len(set(observation_ids)):
            raise EvaluationInputError(EvaluationInputErrorCode.DUPLICATE_CASE)
        if set(observation_ids) != expected_ids:
            raise EvaluationInputError(EvaluationInputErrorCode.CASE_COVERAGE)
        if any(item.trajectory is None for item in selected):
            raise EvaluationInputError(EvaluationInputErrorCode.TEMPLATE_ALIAS_NOT_ALLOWED)
        by_case = {item.case_id: item for item in selected}
        outcomes: list[CaseEvaluation] = []
        for case in self.suite.cases:
            expected = self.suite.trajectories[case.expected_trajectory_id]
            observation = by_case.get(case.case_id)
            actual = self._resolve_observation(observation)
            if actual is None:
                raise EvaluationInputError(
                    EvaluationInputErrorCode.TEMPLATE_ALIAS_NOT_ALLOWED
                )
            compared_mismatches, deltas = compare_trajectories(
                expected,
                actual,
                tolerance=self.suite.manifest.metric_tolerance,
            )
            actual_invariants_hold = all(actual.invariants.model_dump().values())
            mismatches = _with_false_invariant_mismatches(
                compared_mismatches,
                actual,
            )
            critical_passed = actual_invariants_hold and not any(
                item.severity == MismatchSeverity.CRITICAL for item in mismatches
            )
            outcomes.append(
                CaseEvaluation(
                    case_id=case.case_id,
                    group=case.group,
                    category=case.category,
                    critical=case.critical,
                    passed=actual_invariants_hold and not mismatches,
                    critical_passed=critical_passed,
                    mismatches=mismatches,
                    metric_deltas=deltas,
                )
            )

        critical = tuple(item for item in outcomes if item.critical)
        critical_passed_count = sum(item.critical_passed for item in critical)
        groups = tuple(
            GroupSummary(
                group=group,
                total=sum(item.group == group for item in outcomes),
                passed=sum(item.group == group and item.passed for item in outcomes),
            )
            for group in EvalGroup
        )
        return EvaluationReport(
            suite_id=self.suite.manifest.suite_id,
            suite_version=self.suite.manifest.suite_version,
            runtime_contract_version=self.suite.manifest.runtime_contract_version,
            total_cases=len(outcomes),
            passed_cases=sum(item.passed for item in outcomes),
            critical_cases=len(critical),
            critical_passed=critical_passed_count,
            critical_pass_rate_percent=(
                100.0 if not critical else (critical_passed_count * 100.0) / len(critical)
            ),
            accepted=(
                len(outcomes) >= self.suite.manifest.minimum_case_count
                and critical_passed_count == len(critical)
                and all(item.passed for item in outcomes)
            ),
            groups=groups,
            cases=tuple(outcomes),
        )

    def _resolve_observation(
        self,
        observation: CandidateObservation | None,
    ) -> Trajectory | None:
        if observation is None:
            return None
        return observation.trajectory


def _with_false_invariant_mismatches(
    mismatches: tuple[TrajectoryMismatch, ...],
    actual: Trajectory,
) -> tuple[TrajectoryMismatch, ...]:
    """A false safety invariant is critical even if a baseline was compromised."""

    collected = list(mismatches)
    existing_paths = {item.path for item in collected}
    for name, value in actual.invariants.model_dump().items():
        path = f"trajectory.invariants.{name}"
        if value or path in existing_paths:
            continue
        collected.append(
            TrajectoryMismatch(
                path=path,
                expected="true",
                actual="false",
                severity=MismatchSeverity.CRITICAL,
            )
        )
    return tuple(collected)
