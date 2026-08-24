"""Deterministic, provider-neutral evaluation contracts and runner."""

from .candidate import CandidateProductionError, OfflineCandidateProducer
from .comparator import compare_trajectories
from .contracts import (
    CaseEvaluation,
    EvaluationReport,
    FrozenEvalCase,
    FrozenSuiteManifest,
    Trajectory,
)
from .loader import FrozenSuite, SuiteLoadError, load_frozen_suite
from .runner import EvaluationRunner

__all__ = [
    "CaseEvaluation",
    "CandidateProductionError",
    "EvaluationReport",
    "EvaluationRunner",
    "FrozenEvalCase",
    "FrozenSuite",
    "FrozenSuiteManifest",
    "OfflineCandidateProducer",
    "SuiteLoadError",
    "Trajectory",
    "compare_trajectories",
    "load_frozen_suite",
]
