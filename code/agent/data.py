"""Evidence layer. Every getter filters on the case's as_of in SQL, so no future row can be returned.

Rows are dicts whose "id" is the citable source_id (case_01, scope_110, ad_12, delivery_04,
outcome-report_02, secondary-report_01, ad-limit_01, ab-test_01, video-segment_02).
"""
import csv
import math
import os
import re
import sqlite3
import threading
from datetime import date
from functools import lru_cache
from pathlib import Path

DATASET = Path(os.environ.get("DATASET_DIR") or Path(__file__).resolve().parents[2] / "dataset")
DBS = ("case_scopes", "ads", "delivery_report", "ad_limits", "outcome_reports",
       "secondary_reports", "ab_tests", "video_segment_metrics")
NUMERIC = ("budget_usd", "outcome_value_usd", "incentive_cost_usd", "secondary_limit_pct")
DATES = ("as_of", "decision_deadline")
OBJECTIVES = {"cost_per_outcome", "net_value", "max_confirmed_outcomes"}
CHUNK = 500
_local = threading.local()


def _db():
    if not hasattr(_local, "db"):
        db = sqlite3.connect(":memory:", uri=True)
        db.row_factory = sqlite3.Row
        for name in DBS:
            db.execute(f"ATTACH ? AS {name}", (f"{(DATASET / (name + '.sqlite')).as_uri()}?mode=ro",))
        _local.db = db
    return _local.db


def _rows(sql, params=()):
    return [dict(r) for r in _db().execute(sql, params)]


def _by_ids(sql, ids, params=()):
    """sql contains one '{}' placeholder for the IN list. O(len(ids) / CHUNK) queries."""
    ids = list(ids)
    return [r for i in range(0, len(ids), CHUNK)
            for r in _rows(sql.format(",".join("?" * len(ids[i:i + CHUNK]))), (*params, *ids[i:i + CHUNK]))]


def _rename(rows, key):
    for r in rows:
        r["id"] = r.pop(key)
    return rows


def _number(text):
    """Tolerates $, thousands commas, % and spaces. Empty -> None."""
    cleaned = re.sub(r"[$,%\s]", "", text or "")
    return float(cleaned) if cleaned else None


def _problem(r):
    """Normalizes the numeric and date fields in place. Returns why the request cannot be planned, or None."""
    from . import metrics  # metrics imports this module
    for k in NUMERIC:
        try:
            r[k] = _number(r.get(k))
        except ValueError:
            return f"{k} is not numeric: {r[k]!r}"
        if r[k] is not None and not math.isfinite(r[k]):
            return f"{k} is not finite"
    for k in DATES:
        try:
            r[k] = date.fromisoformat(r[k]).isoformat() if r.get(k) else None
        except ValueError:
            return f"{k} is not an ISO date: {r[k]!r}"
    if r["as_of"] is None:
        return "as_of is missing"
    if r["budget_usd"] is None or r["budget_usd"] < 0:
        return f"budget_usd must be >= 0, got {r['budget_usd']}"
    if r.get("objective") not in OBJECTIVES:
        return f"unknown objective {r.get('objective')!r}"
    if r.get("secondary_operator") not in metrics.OPS:
        return f"unsupported secondary_operator {r.get('secondary_operator')!r}"
    if r["secondary_limit_pct"] is None:
        return "secondary_limit_pct is missing"


def load_requests(path):
    """Requests with normalized fields. A request that cannot be planned keeps its row with invalid=<reason>."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = [{k.strip(): (v.strip() or None) if isinstance(v, str) else v for k, v in r.items() if k}
                for r in csv.DictReader(f)]
    rows = [r for r in rows if r.get("case_id")]
    for r in rows:
        if reason := _problem(r):
            r["invalid"] = reason
    return rows


_overrides = {}


def set_requests(rows):
    """Request fields come from these rows instead of the dataset CSVs. Ids are still looked up in the DBs."""
    _overrides.update({r["case_id"]: r for r in rows})
    _requests.cache_clear()


@lru_cache(maxsize=1)
def _requests():
    return {r["case_id"]: r for f in ("marketing_requests.csv", "sample_marketing_requests.csv") if (DATASET / f).is_file()
            for r in load_requests(DATASET / f)} | _overrides


def request_problem(case_id):
    """Why this case cannot be planned (invalid request fields, or no scopes or ads in the DBs), or None."""
    r = _requests().get(case_id)
    if r is None:
        return "case_id is not in any request file"
    if r.get("invalid"):
        return r["invalid"]
    if not _rows("SELECT 1 FROM case_scopes WHERE case_id=? LIMIT 1", (case_id,)):
        return "no scopes for this case_id"
    if not _rows("SELECT 1 FROM ads WHERE campaign_id=? LIMIT 1", (r["campaign_id"],)):
        return f"no ads for {r['campaign_id']}"


@lru_cache(maxsize=1)
def _briefs():
    out = {}
    for p in (DATASET / "campaign_briefs").glob("*.md"):
        text = p.read_text(encoding="utf-8")
        m = re.search(r"Campaign ID\W*(campaign_\w+)", text)
        if m:
            out[m.group(1)] = text
    return out


def _campaign(case_or_campaign):
    return case_or_campaign if case_or_campaign.startswith("campaign_") else _requests()[case_or_campaign]["campaign_id"]


def get_case(case_id):
    r = _requests()[case_id]
    return {"id": case_id, **r, "brief": _briefs().get(r["campaign_id"])}


def get_scopes(case_id, as_of=None, include_peers=False):
    """Case scopes; with include_peers also scopes of peer deliveries visible at as_of (is_peer=True)."""
    cols = "scope_id, country, region, audience, platform, channel, device, os, language, age_band, eligible, max_spend_usd"
    rows = _rename(_rows(f"SELECT {cols} FROM case_scopes WHERE case_id=?", (case_id,)), "scope_id")
    for r in rows:
        r["eligible"] = bool(r["eligible"])
    if include_peers:
        c = get_case(case_id)
        rows += _rename(_rows(
            f"SELECT {cols} FROM case_scopes WHERE case_id IS NULL AND scope_id IN ("
            "SELECT d.scope_id FROM delivery_report d JOIN ads a USING(ad_id) "
            "WHERE a.campaign_id=? AND a.ad_source='peer' AND d.delivery_date<=?)",
            (c["campaign_id"], as_of or c["as_of"])), "scope_id")
    return rows


def get_ads(case_or_campaign):
    rows = _rows("SELECT ad_id, ad_source, ad_copy AS copy, cta, media_path, brand FROM ads WHERE campaign_id=? ORDER BY ad_id",
                 (_campaign(case_or_campaign),))
    for r in rows:
        r["is_peer"] = r["ad_source"] == "peer"
        r["media_path"] = r["media_path"] or None
    return _rename(rows, "ad_id")


def get_deliveries(case_id, as_of=None):
    c = get_case(case_id)
    rows = _rows(
        "SELECT d.delivery_id, d.scope_id, d.ad_id, d.delivery_date, d.impressions, d.clicks, d.interactions, "
        "d.video_starts, d.spend_usd, a.ad_source='peer' AS is_peer FROM delivery_report d JOIN ads a USING(ad_id) "
        "WHERE d.delivery_date<=? AND (d.scope_id IN (SELECT scope_id FROM case_scopes WHERE case_id=?) "
        "OR (a.campaign_id=? AND a.ad_source='peer')) ORDER BY d.delivery_date, d.delivery_id",
        (as_of or c["as_of"], case_id, c["campaign_id"]))
    for r in rows:
        r["is_peer"] = bool(r["is_peer"])
    return _rename(rows, "delivery_id")


def get_outcomes(delivery_ids, as_of):
    rows = _by_ids("SELECT report_id, delivery_id, event, stage, count, reported_on, settles_on, measurement_definition "
                   "FROM outcome_reports WHERE reported_on<=? AND delivery_id IN ({}) ORDER BY delivery_id, event, reported_on",
                   delivery_ids, (as_of,))
    for r in rows:
        r["pending"] = r["count"] is None and r["settles_on"] is not None
    return _rename(rows, "report_id")


def get_secondary(delivery_ids, as_of):
    rows = _by_ids("SELECT report_id, delivery_id, metric, numerator, denominator, window_days, reported_on, settles_on "
                   "FROM secondary_reports WHERE reported_on<=? AND delivery_id IN ({}) ORDER BY delivery_id, metric, reported_on",
                   delivery_ids, (as_of,))
    for r in rows:
        r["pending"] = r["numerator"] is None and r["settles_on"] is not None
    return _rename(rows, "report_id")


def get_limits(case_id, as_of=None):
    """Limits known by as_of. future_window=True when effective_on > as_of (known, not yet in force)."""
    as_of = as_of or get_case(case_id)["as_of"]
    rows = _rows("SELECT limit_id, scope_id, ad_id, max_spend_usd, remaining_capacity, effective_on, reported_on, reason "
                 "FROM ad_limits WHERE reported_on<=? AND scope_id IN (SELECT scope_id FROM case_scopes WHERE case_id=?) "
                 "ORDER BY scope_id, ad_id, reported_on", (as_of, case_id))
    for r in rows:
        r["future_window"] = r["effective_on"] > as_of
    return _rename(rows, "limit_id")


def get_ab_tests(case_id, as_of=None):
    """Comparisons with an arm delivery in the case's scopes or peer scopes, arms reported by as_of."""
    c = get_case(case_id)
    as_of = as_of or c["as_of"]
    rows = _rows(
        "SELECT t.comparison_id, t.arm_id, t.delivery_id, t.assignment_method, t.changed_element, t.held_fixed "
        "FROM ab_tests t WHERE t.reported_on<=? AND t.comparison_id IN (SELECT t2.comparison_id FROM ab_tests t2 "
        "JOIN delivery_report d USING(delivery_id) JOIN ads a USING(ad_id) "
        "WHERE d.scope_id IN (SELECT scope_id FROM case_scopes WHERE case_id=?) "
        "OR (a.campaign_id=? AND a.ad_source='peer')) ORDER BY t.comparison_id, t.arm_id, t.delivery_id",
        (as_of, case_id, c["campaign_id"]))
    tests = {}
    for r in rows:
        t = tests.setdefault(r["comparison_id"], {"id": r["comparison_id"], "arms": {}})
        arm = t["arms"].setdefault(r["arm_id"], {"deliveries": [], "assignment_method": set(), "changed_element": set(), "held_fixed": set()})
        arm["deliveries"].append(r["delivery_id"])
        for k in ("assignment_method", "changed_element", "held_fixed"):
            arm[k].add(r[k])
    for t in tests.values():
        for arm in t["arms"].values():
            for k in ("assignment_method", "changed_element", "held_fixed"):
                arm[k] = " | ".join(sorted(arm[k]))
    return list(tests.values())


def get_video_segments(delivery_ids, as_of):
    return _rename(_by_ids(
        "SELECT segment_report_id, delivery_id, segment_start_ms, segment_end_ms, playbacks_at_start, playbacks_at_end, "
        "cta_clicks, reported_on FROM video_segment_metrics WHERE reported_on<=? AND delivery_id IN ({}) "
        "ORDER BY delivery_id, segment_start_ms", delivery_ids, (as_of,)), "segment_report_id")


def _slim(rows):
    return [{k: v for k, v in r.items() if v is not None and v is not False} for r in rows]


def evidence_pack(case_id):
    """Everything visible at the case's as_of. O(rows in the 8 tables) per call: ~10 scans plus indexed IN batches.

    Absent keys mean None/False. limits with future_window are known but not yet in force.
    """
    case = get_case(case_id)
    as_of = case["as_of"]
    deliveries = get_deliveries(case_id, as_of)
    ids = [d["id"] for d in deliveries]
    limits = get_limits(case_id, as_of)
    brief = case.pop("brief")
    return {
        "case": {k: v for k, v in case.items() if v is not None},
        "brief": brief,
        "scopes": _slim(get_scopes(case_id, as_of, include_peers=True)),
        "ads": _slim([{k: v for k, v in a.items() if k != "ad_source"} for a in get_ads(case_id)]),
        "deliveries": _slim(deliveries),
        "outcomes": _slim(get_outcomes(ids, as_of)),
        "secondary": _slim(get_secondary(ids, as_of)),
        "limits": _slim(limits),
        "future_window_limits": sum(l["future_window"] for l in limits),
        "ab_tests": get_ab_tests(case_id, as_of),
        "video_segments": _slim(get_video_segments(ids, as_of)),
    }
