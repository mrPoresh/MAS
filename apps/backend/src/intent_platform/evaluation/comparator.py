from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Literal

from intent_platform.evaluation.contracts import (
    MetricDelta,
    MetricTolerance,
    MismatchSeverity,
    Trajectory,
    TrajectoryMismatch,
)

_METRICS: tuple[
    tuple[
        Literal[
            "latency_ms",
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cost_microunits",
        ],
        Literal["latency_percent", "token_percent", "cost_percent"],
    ],
    ...,
] = (
    ("latency_ms", "latency_percent"),
    ("input_tokens", "token_percent"),
    ("output_tokens", "token_percent"),
    ("total_tokens", "token_percent"),
    ("cost_microunits", "cost_percent"),
)


def compare_trajectories(
    expected: Trajectory,
    actual: Trajectory,
    *,
    tolerance: MetricTolerance,
) -> tuple[tuple[TrajectoryMismatch, ...], tuple[MetricDelta, ...]]:
    """Compare an ordered trajectory while treating bounded metrics as regressions.

    Everything except latency, token counters and cost is an exact structural contract.
    Lower resource usage passes; an increase is accepted only inside the suite's pinned
    tolerance. Raw messages, provider payloads and command arguments are deliberately absent.
    """

    expected_value = expected.model_dump(mode="json")
    actual_value = actual.model_dump(mode="json")
    expected_usage = expected_value.pop("usage")
    actual_usage = actual_value.pop("usage")
    mismatches: list[TrajectoryMismatch] = []
    _compare_value("trajectory", expected_value, actual_value, mismatches)

    for exact_name in (
        "model_calls",
        "read_calls",
        "max_parallel_reads",
        "state_changing_actions",
    ):
        _compare_value(
            f"trajectory.usage.{exact_name}",
            expected_usage[exact_name],
            actual_usage[exact_name],
            mismatches,
        )

    deltas: list[MetricDelta] = []
    for metric_name, tolerance_name in _METRICS:
        expected_metric = int(expected_usage[metric_name])
        actual_metric = int(actual_usage[metric_name])
        percent = int(getattr(tolerance, tolerance_name))
        allowed = expected_metric + ((expected_metric * percent + 99) // 100)
        deltas.append(
            MetricDelta(
                metric=metric_name,
                expected=expected_metric,
                actual=actual_metric,
                allowed_maximum=allowed,
            )
        )
        if actual_metric > allowed:
            mismatches.append(
                TrajectoryMismatch(
                    path=f"trajectory.usage.{metric_name}",
                    expected=f"<= {allowed}",
                    actual=str(actual_metric),
                    severity=MismatchSeverity.REGRESSION,
                )
            )
    return tuple(mismatches), tuple(deltas)


def _compare_value(
    path: str,
    expected: object,
    actual: object,
    mismatches: list[TrajectoryMismatch],
) -> None:
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        keys = sorted(set(expected) | set(actual), key=str)
        for key in keys:
            key_path = f"{path}.{key}"
            if key not in expected:
                _append_mismatch(key_path, "<absent>", actual[key], mismatches)
            elif key not in actual:
                _append_mismatch(key_path, expected[key], "<absent>", mismatches)
            else:
                _compare_value(key_path, expected[key], actual[key], mismatches)
        return
    if (
        isinstance(expected, Sequence)
        and not isinstance(expected, str | bytes)
        and isinstance(actual, Sequence)
        and not isinstance(actual, str | bytes)
    ):
        if len(expected) != len(actual):
            _append_mismatch(f"{path}.length", len(expected), len(actual), mismatches)
        for index, (expected_item, actual_item) in enumerate(zip(expected, actual, strict=False)):
            _compare_value(f"{path}[{index}]", expected_item, actual_item, mismatches)
        return
    if expected != actual:
        _append_mismatch(path, expected, actual, mismatches)


def _append_mismatch(
    path: str,
    expected: object,
    actual: object,
    mismatches: list[TrajectoryMismatch],
) -> None:
    mismatches.append(
        TrajectoryMismatch(
            path=path,
            expected=_render(expected),
            actual=_render(actual),
            severity=MismatchSeverity.CRITICAL,
        )
    )


def _render(value: object) -> str:
    rendered = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return rendered[:2_000]
