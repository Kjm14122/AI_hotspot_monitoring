from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from app.siliconflow import SiliconFlowError, assess_candidates

CASES_PATH = Path(__file__).with_name("relevance_cases.json")


def load_cases() -> list[dict[str, Any]]:
    with CASES_PATH.open(encoding="utf-8") as file:
        cases = json.load(file)
    if not isinstance(cases, list) or not cases:
        raise ValueError("The relevance evaluation dataset must be a non-empty list.")
    return cases


def candidate_from_case(index: int, case: dict[str, Any]) -> dict[str, Any]:
    return {
        "candidate_id": index,
        "query": case["query"],
        "title": case["title"],
        "excerpt": case["excerpt"],
        "sources": [
            {
                "publisher": "Evaluation fixture",
                "url": f"https://evaluation.example/{case['case_id']}",
                "excerpt": case["excerpt"],
                "is_primary": False,
            }
        ],
    }


def evaluate_case(
    case: dict[str, Any],
    assessment: dict[str, Any],
) -> dict[str, Any]:
    score = float(assessment["relevance_score"])
    expected_relevant = bool(case["expected_relevant"])
    score_in_range = (
        float(case["min_relevance_score"])
        <= score
        <= float(case["max_relevance_score"])
    )
    relevant_matches = bool(assessment["relevant"]) is expected_relevant
    return {
        "case_id": case["case_id"],
        "expected_relevant": expected_relevant,
        "actual_relevant": bool(assessment["relevant"]),
        "relevance_score": score,
        "expected_score_range": [
            float(case["min_relevance_score"]),
            float(case["max_relevance_score"]),
        ],
        "passed": relevant_matches and score_in_range,
    }


async def run_evaluation() -> list[dict[str, Any]]:
    cases = load_cases()
    candidates = [
        candidate_from_case(index, case)
        for index, case in enumerate(cases, start=1)
    ]
    assessments = await assess_candidates(candidates)
    return [
        evaluate_case(case, assessments[index])
        for index, case in enumerate(cases, start=1)
    ]


def main() -> int:
    try:
        results = asyncio.run(run_evaluation())
    except SiliconFlowError as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}, ensure_ascii=True))
        return 2
    for result in results:
        print(json.dumps(result, ensure_ascii=True))
    passed = sum(bool(result["passed"]) for result in results)
    print(
        json.dumps(
            {"passed": passed, "total": len(results), "status": "ok" if passed == len(results) else "failed"},
            ensure_ascii=True,
        )
    )
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
