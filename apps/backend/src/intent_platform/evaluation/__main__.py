from __future__ import annotations

import argparse
import json
from pathlib import Path

from intent_platform.evaluation.candidate import (
    CandidateProductionError,
    OfflineCandidateProducer,
)
from intent_platform.evaluation.loader import (
    SuiteLoadError,
    load_candidate_observations,
    load_frozen_suite,
)
from intent_platform.evaluation.runner import EvaluationInputError, EvaluationRunner


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the pinned offline P6 trajectory evaluation suite."
    )
    parser.add_argument("--suite-dir", type=Path, required=True)
    parser.add_argument("--candidate-jsonl", type=Path)
    parser.add_argument("--report-json", type=Path)
    args = parser.parse_args()

    try:
        suite = load_frozen_suite(args.suite_dir)
        observations = (
            OfflineCandidateProducer().produce(suite.cases)
            if args.candidate_jsonl is None
            else load_candidate_observations(args.candidate_jsonl)
        )
        report = EvaluationRunner(suite).run(observations)
    except SuiteLoadError as exc:
        print(json.dumps({"accepted": False, "error": exc.code.value, "artifact": exc.artifact}))
        return 2
    except EvaluationInputError as exc:
        print(json.dumps({"accepted": False, "error": exc.code.value}))
        return 2
    except CandidateProductionError as exc:
        print(
            json.dumps(
                {
                    "accepted": False,
                    "error": exc.code.value,
                    "case_id": exc.case_id,
                }
            )
        )
        return 2

    rendered = report.model_dump_json(indent=2)
    if args.report_json is not None:
        args.report_json.write_text(rendered + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "suite": f"{report.suite_id}@{report.suite_version}",
                "cases": report.total_cases,
                "passed": report.passed_cases,
                "critical": report.critical_cases,
                "critical_pass_rate_percent": report.critical_pass_rate_percent,
                "accepted": report.accepted,
            },
            sort_keys=True,
        )
    )
    return 0 if report.accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
