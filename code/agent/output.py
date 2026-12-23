import csv
import json
import math
from numbers import Real
from pathlib import Path

OUTPUT_PATH = Path(__file__).resolve().parents[2] / "output.csv"
COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLUMNS = [column for column in COLUMNS if column.endswith("_json")]
METRIC_STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}


def _compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _money(value):
    """Whole dollars print as 55, not 55.0; fractions are rounded to cents so no float noise reaches the CSV."""
    value = round(float(value), 2)
    return int(value) if value.is_integer() else value


def serialize_row(plan):
    plan = {**plan, "unallocated_budget_usd": _money(plan["unallocated_budget_usd"]),
            "allocations_json": [{**a, "allocation_usd": _money(a["allocation_usd"])} for a in plan["allocations_json"]]}
    return {column: _compact(plan[column]) if column in JSON_COLUMNS or column == "unallocated_budget_usd"
            else plan[column] for column in COLUMNS}


def _is_number(value):
    return isinstance(value, Real) and not isinstance(value, bool)


def validate_row(row):
    """Return a list of problems for one serialized row (all cells are strings)."""
    problems = []
    if list(row) != COLUMNS:
        return [f"columns are {list(row)}"]
    parsed = {}
    for column in JSON_COLUMNS:
        try:
            parsed[column] = json.loads(row[column])
        except json.JSONDecodeError:
            problems.append(f"{column} is not JSON")
            continue
        if not isinstance(parsed[column], list):
            problems.append(f"{column} is not an array")
        elif _compact(parsed[column]) != row[column]:
            problems.append(f"{column} is not compact single-line JSON")
    try:
        unallocated = float(row["unallocated_budget_usd"])
        if not math.isfinite(unallocated) or unallocated < 0:
            problems.append("unallocated_budget_usd is not a finite amount >= 0")
    except ValueError:
        problems.append("unallocated_budget_usd is not numeric")
    if not row["rationale"].strip():
        problems.append("rationale is empty")
    for allocation in parsed.get("allocations_json", []):
        scope = allocation.get("scope") if isinstance(allocation, dict) else None
        if not (isinstance(allocation, dict) and allocation.get("ad_variant_id")
                and isinstance(scope, dict) and scope.get("scope_id")
                and _is_number(allocation.get("allocation_usd")) and math.isfinite(allocation["allocation_usd"]) and allocation["allocation_usd"] >= 0):
            problems.append(f"bad allocation {allocation}")
    for metric in parsed.get("decision_metrics_json", []):
        if not isinstance(metric, dict):
            problems.append(f"bad decision metric {metric}")
            continue
        for side in ("primary", "secondary"):
            if side in metric and (not isinstance(metric[side], dict) or metric[side].get("status") not in METRIC_STATUSES):
                problems.append(f"{side} status invalid for {metric.get('ad_variant_id')}")
        secondary = metric.get("secondary")
        if isinstance(secondary, dict) and "meets_limit" in secondary and secondary["meets_limit"] not in (True, False, None):
            problems.append(f"meets_limit invalid for {metric.get('ad_variant_id')}")
    return problems


def write_output(plans, expected_case_ids, path=OUTPUT_PATH):
    rows = [serialize_row(plan) for plan in plans]
    ids = [row["case_id"] for row in rows]
    expected = list(expected_case_ids)
    assert len(set(ids)) == len(ids), f"duplicate case_ids: {sorted({i for i in ids if ids.count(i) > 1})}"
    assert set(ids) == set(expected), f"missing {sorted(set(expected) - set(ids))}, unexpected {sorted(set(ids) - set(expected))}"
    problems = {row["case_id"]: found for row in rows if (found := validate_row(row))}
    assert not problems, f"invalid rows: {problems}"
    order = {case_id: position for position, case_id in enumerate(expected)}
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(sorted(rows, key=lambda row: order[row["case_id"]]))
