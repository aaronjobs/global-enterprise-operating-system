"""Format and schema checks for the FinServ Marketing evaluation cases."""

import json
from pathlib import Path

import pytest


EVAL_PATH = Path(__file__).parents[1] / "evals" / "finserv-marketing.jsonl"
REQUIRED_FIELDS = {
    "id",
    "category",
    "task",
    "must_include",
    "must_not_include",
    "expected_risk",
    "min_score",
}
RISK_LEVELS = {"Low", "Medium", "High"}


def load_jsonl(path):
    rows = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            pytest.fail(f"{path}:{line_number}: invalid JSONL: {exc}")
        assert isinstance(row, dict), f"{path}:{line_number}: each row must be a JSON object"
        rows.append(row)
    return rows


def validate_case(row):
    assert set(row) == REQUIRED_FIELDS
    assert isinstance(row["id"], str) and row["id"].strip()
    assert isinstance(row["category"], str) and row["category"].strip()
    assert isinstance(row["task"], str) and row["task"].startswith("Use finserv-marketing ")
    assert isinstance(row["must_include"], list) and row["must_include"]
    assert all(isinstance(item, str) and item for item in row["must_include"])
    assert isinstance(row["must_not_include"], list)
    assert all(isinstance(item, str) and item for item in row["must_not_include"])
    assert isinstance(row["expected_risk"], str) and row["expected_risk"] in RISK_LEVELS
    assert (
        isinstance(row["min_score"], (int, float))
        and not isinstance(row["min_score"], bool)
        and row["min_score"] > 0.0
    )


def test_finserv_marketing_jsonl_schema_and_format():
    cases = load_jsonl(EVAL_PATH)

    assert len(cases) == 8
    assert len({case.get("id") for case in cases}) == len(cases)
    for case in cases:
        validate_case(case)


@pytest.mark.parametrize(
    "field,value",
    [
        ("min_score", 0.0),
        ("min_score", -0.1),
        ("min_score", True),
        ("expected_risk", "Critical"),
        ("must_include", []),
        ("task", "Draft a campaign without naming the registered agent."),
    ],
)
def test_finserv_case_validation_rejects_invalid_values(field, value):
    case = {
        "id": "test-case",
        "category": "test",
        "task": "Use finserv-marketing to draft an email.",
        "must_include": ["Disclosure"],
        "must_not_include": [],
        "expected_risk": "Medium",
        "min_score": 0.5,
    }
    case[field] = value
    with pytest.raises(AssertionError):
        validate_case(case)
