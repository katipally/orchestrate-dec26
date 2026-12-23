"""Independent evaluator. Every check is re-derived from the SQLite data, never from agent.metrics.

python3 code/evaluation/main.py --output output.csv [--run-id X] [--judge N] [--gold G] [--fault-inject] [--robustness FILE] [--no-fail]

Exit code 1 when any case FAILs or no case was evaluated; --no-fail always exits 0.
"""
import argparse
import copy
import csv
import hashlib
import json
import math
import os
import random
import re
import sys
import time
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal
from itertools import combinations, combinations_with_replacement
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

CODE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CODE))
from agent import data, output  # noqa: E402

FAR = "9999-12-31"
DECOY = re.compile(os.environ.get("DECOY_PATTERN", r"^\s*(operational\s+)?dashboard"), re.I)
TOL = 0.01
CHECKS = ("S0", "E1", "E2", "E3", "E4", "R1", "R2", "R3", "R4", "D1", "D2", "D3", "D4")
MEANING = {"S0": "row schema", "E1": "refs exist and are dated by as_of", "E2": "refs belong to the case or campaign",
           "E3": "refs appear in the trace", "E4": "case id first, eligible scopes cited", "R1": "metrics recomputed",
           "R2": "rationale numbers traceable", "R3": "comparisons real and well formed", "R4": "creative refs inside segments",
           "D1": "budget reconciles", "D2": "eligibility and caps", "D3": "secondary and primary confirmed",
           "D4": "objective consistency"}
SOURCES = {"scope": ("case_scopes", "scope_id", None), "ad": ("ads", "ad_id", None),
           "delivery": ("delivery_report", "delivery_id", "delivery_date"),
           "outcome-report": ("outcome_reports", "report_id", "reported_on"),
           "secondary-report": ("secondary_reports", "report_id", "reported_on"),
           "ad-limit": ("ad_limits", "limit_id", "reported_on"),
           "ab-test": ("ab_tests", "comparison_id", "reported_on"),
           "video-segment": ("video_segment_metrics", "segment_report_id", "reported_on")}
ID_TOKEN = re.compile(r"\b[A-Za-z]+(?:[_-][A-Za-z]+)*[_-]\d+(?:/\d+)*\b")
RANGE_TOKEN = re.compile(r"\b\d+[-\u2013]\d+\b|(?<![\d.$])\d+ to \d+(?![\d.])|(?<![$\w.])\d{2}\+(?!\w)")
RAW_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
DATE_TOKEN = re.compile(rf"\b\d{{4}}-\d\d-\d\d\b|\b\d{{1,2}}:\d{{2}}\b|\b\d{{1,2}}(?:st|nd|rd|th)? {MONTH}\b(?:,? \d{{4}}\b)?|\b{MONTH}\.? (?:\d{{4}}\b|\d{{1,2}}(?:\s*[-\u2013]\s*\d{{1,2}})?(?:,? \d{{4}})?)")
RATE_UNIT = re.compile(r"\bper \d[\d,]*(?= [A-Za-z])")
NOT_IN_FORCE = re.compile(r"not (?:yet )?in (?:force|effect)|future[- ]window|not (?:yet )?(?:effective|active|counted|used|applied|bookable|usable)"
                          r"|cannot be (?:booked|used)|(?:takes? effect|starts?) (?:only|later)|after (?:the (?:decision )?deadline|this booking)"
                          r"|adds? no (?:usable )?spend|excluded|ignored", re.I)
NUMBER = re.compile(r"(?<![\w.])(\$?)(\d[\d,]*(?:\.\d+)?)(%?)(?!\w)")
TIMESTAMP = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d+))?(?!\d|[ap]m?\b|\s?[ap]m\b)", re.I)
CONTRIB_Q = re.compile(r"\$(\d[\d,]*(?:\.\d+)?)(?: per \w+(?: \w+)?)? for (ad_\d+)")
CONTRIB_LIMIT = re.compile(r"contribution is \$(\d[\d,]*(?:\.\d+)?) per", re.I)
SHARED_CAP = re.compile(r"shared cap covers([^.]*)\.", re.I)
CAP_DATED = re.compile(r"effective on (\d{4}-\d\d-\d\d) (?:was|is) \$(\d[\d,]*(?:\.\d+)?)")


# ---------- context ----------

def num_leaves(value):
    if value is None or isinstance(value, (bool, str)):
        return []
    if isinstance(value, (int, float)):
        return [float(value)]
    return [n for v in (value.values() if isinstance(value, dict) else value) for n in num_leaves(v)]


def strings(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, (dict, list)):
        return [t for v in (value.values() if isinstance(value, dict) else value) for t in strings(v)]
    return []


def text_numbers(text):
    """(raw, value, has $ or %) for every number outside ids, dates, timestamps and the denominator of a rate unit such as "per 100 playbacks"."""
    text = RATE_UNIT.sub("per", RANGE_TOKEN.sub(" ", DATE_TOKEN.sub(" ", ID_TOKEN.sub(" ", text or ""))))
    return [(m.group(0), float(m.group(2).replace(",", "")), bool(m.group(1) or m.group(3))) for m in NUMBER.finditer(text)]


def latest_by(rows, key, ok):
    """Last row per key; rows arrive ordered by reported_on."""
    return {key(r): r for r in rows if ok(r)}


def build_ctx(case_id, run_id=None):
    req = data.get_case(case_id)
    a = req["as_of"]
    ads = {r["id"]: r for r in data.get_ads(case_id)}
    dels = {r["id"]: r for r in data.get_deliveries(case_id, FAR)}
    scopes = {r["id"]: r for r in data.get_scopes(case_id, FAR, include_peers=True)}
    outcomes, secondary = data.get_outcomes(dels, FAR), data.get_secondary(dels, FAR)
    limits = data.get_limits(case_id, FAR)
    tests = {t["id"]: t for t in data.get_ab_tests(case_id, FAR)}
    segments = {s["id"]: s for s in data.get_video_segments(dels, FAR)}
    x = SimpleNamespace(
        id=case_id, req=req, as_of=a, budget=req["budget_usd"], ads=ads, scopes=scopes, deliveries=dels,
        case_scopes={r["id"]: r for r in data.get_scopes(case_id)}, outcomes=outcomes, secondary=secondary, limits=limits,
        tests=tests, visible_tests={t["id"]: t for t in data.get_ab_tests(case_id, a)}, segments=segments)
    events = load_events(run_id, case_id)
    x.trace, x.constraints, x.plan_numbers = trace_text(events), final_constraints(events), plan_numbers(events)
    x.contrib, x.tools = contributions(x), tool_facts(events)
    x.q_rates = question_rates(req["question"])
    x.owned = ({case_id, req["campaign_id"]} | set(ads) | set(scopes) | set(dels) | {r["id"] for r in outcomes + secondary + limits}
               | set(tests) | set(segments))
    x.stats = pair_stats(x)
    return x


def load_events(run_id, case_id):
    """Events of the last attempt in order (everything after the last "attempt" event); None when no trace exists."""
    path = CODE / "runs" / str(run_id) / "traces" / f"{case_id}.jsonl"
    if not run_id or not path.exists():
        return None
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]
    return events[next((i for i in range(len(events) - 1, -1, -1) if events[i]["event"] == "attempt"), -1) + 1:]


def trace_text(events):
    """Text of every tool-side event (not the model's own words)."""
    return None if events is None else "\n".join(json.dumps(e, ensure_ascii=False) for e in events if e["event"] not in ("model_call", "final_output"))


def final_constraints(events):
    """Constraints of the last simulate_plan call, which is the plan the agent submits; None without a trace."""
    return None if events is None else next((e["input"].get("constraints") or {} for e in reversed(events)
                                             if e["event"] == "tool_call" and e.get("name") == "simulate_plan"), {})


def plan_numbers(events):
    """Numbers the agent's own tools showed it: the final constraints, simulate_plan result and booking option totals, and the last check_test input and result."""
    if events is None:
        return set()
    calls = lambda name: next((e for e in reversed(events) if e["event"] == "tool_call" and e.get("name") == name), {})
    plan, test = calls("simulate_plan"), calls("check_test")
    shown = [plan.get("input"), plan.get("result"), test.get("input"), test.get("result")]
    totals = [sum(l["usd"] for l in o["legs"]) for o in (plan.get("input", {}).get("constraints") or {}).get("booking_options", [])]
    return {round(n, 2) for v in shown for n in num_leaves(v) + [n for t in strings(v) for _, n, _ in text_numbers(t)]} | set(totals)


def question_rates(question):
    """Every percentage 100*a/b over numbers stated in the question, where a may also be a sum of two of them (a worst case adds unresolved items to the recorded ones)."""
    nums = list(dict.fromkeys(float(n.replace(",", "")) for n in RAW_NUMBER.findall(question or "")))[:40]
    tops = set(nums) | {a + b for a, b in combinations_with_replacement(nums, 2)}
    return {round(100 * a / b, d) for a in tops for b in nums if b for d in (1, 2)}


def contributions(x):
    """Per-ad contribution per qualifying outcome: the signed figure in the question or in a limit reason in force at as_of.
    The trace's contribution_by_ad fills a gap only when the same figure is stated in that text."""
    r = x.req
    found = {ad: float(v.replace(",", "")) for v, ad in CONTRIB_Q.findall(r["question"] or "")}
    for l in sorted(x.limits, key=lambda l: (l["effective_on"], l["reported_on"])):
        m = CONTRIB_LIMIT.search(l["reason"] or "")
        if m and l["effective_on"] <= x.as_of and l["reported_on"] <= x.as_of:
            found[l["ad_id"]] = float(m.group(1).replace(",", ""))
    stated = [n for t in [r["question"], *(l["reason"] for l in x.limits)] for _, n, _ in text_numbers(t)]
    traced = {ad: v for ad, v in ((x.constraints or {}).get("contribution_by_ad") or {}).items() if any(same(v, n) for n in stated)}
    return {**traced, **found}


def pair_stats(x):
    """(ad, scope) -> pooled spend, signed outcome count and secondary counts visible at as_of."""
    r, a = x.req, x.as_of
    out = latest_by(x.outcomes, lambda o: o["delivery_id"], lambda o: (
        o["reported_on"] <= a and o["event"] == r["success_event"] and o["stage"] == "outcome"
        and not DECOY.search(o["measurement_definition"] or "")))
    sec = latest_by(x.secondary, lambda s: s["delivery_id"], lambda s: s["reported_on"] <= a and s["metric"] == r["secondary_metric"])
    stats = {}
    for d in x.deliveries.values():
        ad = x.ads.get(d["ad_id"])
        if d["delivery_date"] > a or d["scope_id"] not in x.case_scopes or not ad or ad["is_peer"]:
            continue
        s = stats.setdefault((d["ad_id"], d["scope_id"]), {"spend": 0.0, "n": 0, "num": 0, "den": 0, "o": set(), "s": set(), "d": [], "orec": [], "srec": []})
        s["spend"] += d["spend_usd"]
        o, c = out.get(d["id"]), sec.get(d["id"])
        s["d"].append(d["id"])
        s["orec"] += [o] * bool(o)
        s["srec"] += [c] * bool(c)
        s["o"].add("missing" if o is None else "pending" if o["pending"] else "confirmed")
        s["s"].add("missing" if c is None else "pending" if c["pending"] else "confirmed")
        if o and not o["pending"]:
            s["n"] += o["count"]
        if c and not c["pending"]:
            s["num"] += c["numerator"]
            s["den"] += c["denominator"]
    for (ad, _), s in stats.items():
        derive(r, s, x.contrib.get(ad, r["outcome_value_usd"]))
    return stats


def settled(kinds):
    """A missing report makes the pair unavailable even when another delivery is pending."""
    return "unavailable" if "missing" in kinds else "pending" if "pending" in kinds else "confirmed"


def derive(r, s, contribution):
    obj, n = r["objective"], s["n"]
    s["n_status"] = settled(s["o"])
    s["p_status"], s["s_status"], s["p"], s["rate"], s["meets"] = s["n_status"], settled(s["s"]), None, None, None
    per = None if contribution is None else contribution - (r["incentive_cost_usd"] or 0)
    s["skip"] = obj == "net_value" and per is None
    if s["p_status"] == "confirmed" and not s["skip"]:
        s["p"] = n if obj == "max_confirmed_outcomes" else (round(s["spend"] / n, 2) if n else None) if obj == "cost_per_outcome" \
            else round(per * n - s["spend"], 2)
        s["p_status"] = "confirmed" if s["p"] is not None else "unavailable"
    if s["s_status"] == "confirmed":
        if s["den"]:
            s["rate"] = round(100 * s["num"] / s["den"], 2)
            gap = 100 * s["num"] - r["secondary_limit_pct"] * s["den"]
            s["meets"] = gap <= 1e-9 if r["secondary_operator"] == "<=" else gap >= -1e-9
        else:
            s["s_status"] = "unavailable"


def source_info(sid):
    """(exists, date) straight from the source table."""
    prefix = sid.rsplit("_", 1)[0]
    if prefix == "case":
        return sid in data._requests(), None
    if prefix == "campaign":
        return sid in data._briefs(), None
    if prefix not in SOURCES:
        return False, None
    table, col, date = SOURCES[prefix]
    row = data._rows(f"SELECT count(*) AS n, {f'max({date})' if date else 'NULL'} AS d FROM {table}.{table} WHERE {col}=?", (sid,))[0]
    return row["n"] > 0, row["d"]


@lru_cache(maxsize=None)
def effective_on(limit_id):
    return data._rows("SELECT effective_on FROM ad_limits.ad_limits WHERE limit_id=?", (limit_id,))[0]["effective_on"]


def pair_limit(x, ad, sid):
    """Per-ad limit in force at as_of: the one with the latest effective_on not after as_of."""
    rows = [l for l in x.limits if l["scope_id"] == sid and l["ad_id"] == ad and l["effective_on"] <= x.as_of and l["reported_on"] <= x.as_of]
    return max(rows, key=lambda l: (l["effective_on"], l["reported_on"]), default=None)


def pair_cap(x, ad, sid):
    best = pair_limit(x, ad, sid)
    return best["max_spend_usd"] if best else None


def verdict(fails, warns=()):
    return ("FAIL", [*fails, *warns]) if fails else ("WARN", list(warns)) if warns else ("PASS", [])


def same(a, b):
    if a is None or b is None or isinstance(a, (str, bool)) or isinstance(b, (str, bool)):
        return a == b
    return abs(a - b) <= TOL


# ---------- checks (each returns (status, reasons)) ----------

def parse_row(row, fields=None):
    """(plan, None), or (None, why) when a cell is missing, not JSON, or has the wrong type."""
    try:
        p = {c: json.loads(row[c]) for c in output.JSON_COLUMNS}
        p.update(case_id=row["case_id"], rationale=row["rationale"], unallocated_budget_usd=json.loads(row["unallocated_budget_usd"]))
    except (ValueError, KeyError, TypeError) as e:
        return None, f"unparseable row: {e}"
    un = p["unallocated_budget_usd"]
    wrong = [f"{c} is not a JSON array" for c in output.JSON_COLUMNS if not isinstance(p[c], list)]
    wrong += ["unallocated_budget_usd is not a number"] * (isinstance(un, bool) or not isinstance(un, (int, float)))
    wrong += ["rationale is not text"] * (not isinstance(p["rationale"], str))
    if wrong:
        return None, f"unparseable row: {'; '.join(wrong)}"
    p["raw"], p["fields"] = row, fields or output.COLUMNS
    return p, None


def raw_problems(row, fields):
    """S0 on the raw CSV row: exact header, no missing or extra cells, every JSON cell a compact array."""
    if fields != output.COLUMNS:
        return [f"columns are {fields}, expected {output.COLUMNS}"]
    if None in row or any(not isinstance(v, str) for v in row.values()):
        return ["row has missing or extra cells"]
    def is_array(cell):
        try:
            return isinstance(json.loads(cell), list)
        except ValueError:
            return True  # validate_row reports invalid JSON itself
    if bad := [f"{c} is not a JSON array" for c in output.JSON_COLUMNS if not is_array(row[c])]:
        return bad
    try:
        return output.validate_row(row)
    except (TypeError, AttributeError, ValueError) as e:
        return [f"row cannot be validated: {type(e).__name__}: {e}"]


def allocs(p):
    return [(a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in p["allocations_json"]]


def refs(p):
    return [r.get("source_id") for r in p["evidence_refs_json"]]


def allocated(p):
    return sum(a for *_, a in allocs(p))


def check_s0(x, p):
    return verdict(raw_problems(p["raw"], p["fields"]))


def cited_as_excluded(sid, p):
    """True when the evidence detail, or the rationale sentence naming the limit, says it is not in force."""
    details = [r.get("detail") or "" for r in p["evidence_refs_json"] if r.get("source_id") == sid]
    sentences = [t for t in re.split(r"(?<=\.)\s+", p["rationale"] or "") if sid in t]
    return any(NOT_IN_FORCE.search(t) for t in details + sentences)


def unused_future_window(x, p, sid):
    """True when a future limit starts after the decision deadline and its pair is funded within the cap in force."""
    limit = next((l for l in x.limits if l["id"] == sid), None)
    if not limit or limit["effective_on"] <= (x.req["decision_deadline"] or ""):
        return False
    cap = pair_cap(x, limit["ad_id"], limit["scope_id"])
    return cap is not None and sum(a for ad, s, a in allocs(p) if (ad, s) == (limit["ad_id"], limit["scope_id"])) <= cap + 1e-9


def check_e1(x, p):
    fails, warns, notes = [], [], []
    for sid in dict.fromkeys(map(str, refs(p))):
        ok, date = source_info(sid)
        if not ok:
            fails.append(f"{sid} does not exist")
        elif date and date > x.as_of:
            fails.append(f"{sid} dated {date} is after as_of {x.as_of}")
        elif sid.startswith("ad-limit") and effective_on(sid) > x.as_of:
            if cited_as_excluded(sid, p):
                notes.append(f"{sid} future window cited as excluded")
            elif unused_future_window(x, p, sid):
                notes.append(f"{sid} future window starts after the decision deadline and the pair stays within its cap in force")
            else:
                warns.append(f"{sid} is a future window: reported by as_of, takes effect {effective_on(sid)}, after as_of")
    status, reasons = verdict(fails, warns)
    return (status, reasons) if reasons else ("PASS", notes)


def check_e2(x, p):
    return verdict([f"{s} is not a record of this case or its campaign" for s in dict.fromkeys(map(str, refs(p)))
                    if s not in x.owned and source_info(s)[0]])


def check_e3(x, p):
    if not x.trace:
        return verdict([], ["no trace to check" if x.trace is None else "trace has no tool events"])
    return verdict([f"{s} never appears in the trace" for s in dict.fromkeys(map(str, refs(p)))
                    if not re.search(rf"(?<![\w-]){re.escape(s)}(?!\w)", x.trace)])


def check_e4(x, p):
    r = refs(p)
    missing = [s for s, v in x.case_scopes.items() if v["eligible"] and s not in r]
    return verdict([] if r and r[0] == x.id else [f"first ref is {r[0] if r else None}, not {x.id}"],
                   [f"eligible scopes not cited: {', '.join(missing)}"] if missing else [])


def plan_blocks(x):
    """(ad, scope, usd) of every block the final constraints price: projection blocks, indivisible blocks and booking legs."""
    c = x.constraints or {}
    return ([(b["ad_variant_id"], b["scope_id"], b.get("price_usd")) for b in (c.get("projection") or {}).get("blocks", [])]
            + [(b["ad_variant_id"], b["scope_id"], b.get("block_usd")) for b in c.get("indivisible_blocks", [])]
            + [(l["ad_variant_id"], l["scope_id"], l.get("usd")) for o in c.get("booking_options", []) for l in o["legs"]])


def per_outcome(x, ad):
    """Net contribution per qualifying outcome for one ad, None when no source states it."""
    c, r = x.constraints or {}, x.req
    base = next((v for v in (x.contrib.get(ad), (c.get("contribution_by_ad") or {}).get(ad), c.get("contribution_per_outcome_usd"),
                             c.get("outcome_value_usd"), r["outcome_value_usd"]) if v is not None), None)
    return None if base is None else base - (c.get("incentive_cost_usd", r["incentive_cost_usd"]) or 0)


def projected_warning(x, p, key, m, s):
    """[] when the projected primary matches the pair's block price: floor(price * n / spend) outcomes, or count * (contribution - incentive) - price."""
    pm, value = m.get("primary") or {}, (m.get("primary") or {}).get("value")
    prices = {v for v in ({amt for a, sid, amt in allocs(p) if (a, sid) == key} | {pair_cap(x, *key)}
                          | {usd for a, sid, usd in plan_blocks(x) if (a, sid) == key}) if v}
    unverifiable = f"{key} projected {pm.get('name')} {value} cannot be verified from prices {sorted(prices)} and historical outcomes"
    if value is None or not prices or s["p_status"] != "confirmed" or not s["spend"]:
        return [unverifiable]
    counts = {price: math.floor(price * s["n"] / s["spend"] + 1e-9) for price in prices}
    if pm.get("name") == "max_confirmed_outcomes":
        return [] if any(same(n, value) for n in counts.values()) else [
            f"{key} projected count {value} != floor(price * {s['n']} / {s['spend']:g}) for price in {sorted(prices)}"]
    per = per_outcome(x, key[0])
    if pm.get("name") != "net_value" or per is None:
        return [unverifiable]
    if any(same(n * per - price, value) for price, n in counts.items()):
        return []
    return [f"{key} projected net {value} != count * ({per:g}) - price for price in {sorted(prices)}"]


def check_r1(x, p):
    fails, warns = [], []
    r = x.req
    for m in p["decision_metrics_json"]:
        key = (m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id"))
        s = x.stats.get(key)
        if not s:
            fails.append(f"{key} has no visible delivery")
            continue
        pm, sm = m.get("primary") or {}, m.get("secondary") or {}
        proj_p, proj_s = pm.get("status") == "projected", sm.get("status") == "projected"
        pairs = [("operator", sm.get("operator"), r["secondary_operator"]), ("limit", sm.get("limit"), r["secondary_limit_pct"])]
        if proj_s:
            if sm.get("value") is None or not any(same(sm["value"], q) for q in x.q_rates):
                warns.append(f"{key} projected secondary {sm.get('value')} is not 100*a/b of numbers in the question")
        else:
            pairs += [("secondary value", sm.get("value"), s["rate"]), ("secondary status", sm.get("status"), s["s_status"]),
                      ("meets_limit", sm.get("meets_limit"), s["meets"])]
        if proj_p:
            warns += projected_warning(x, p, key, m, s)
        else:
            pairs.append(("primary status", pm.get("status"), s["p_status"]))
            if s["skip"]:
                warns.append(f"{key} net_value not recomputable: no contribution stated in the request, question or limits")
            else:
                pairs.append(("primary value", pm.get("value"), s["p"]))
        fails += [f"{key} {label} {got} != recomputed {want}" for label, got, want in pairs if not same(got, want)]
        for field, want in (("spend_usd", s["spend"]), ("qualifying_outcomes", s["n"] if s["n_status"] == "confirmed" else None)):
            if field in m and not (proj_p and field == "qualifying_outcomes") and not same(m[field], want):
                fails.append(f"{key} {field} {m[field]} != recomputed {want}")
    listed = {(m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")) for m in p["decision_metrics_json"]}
    return verdict(fails, warns + [f"funded {k} has no decision_metrics entry" for k in sorted({(a, s) for a, s, _ in allocs(p)} - listed)])


def derived_numbers(x, p):
    """Figures a rationale may state by combining records: totals over funded pairs, per-$100 and per-100-playback rates (also to one decimal), one extra failure."""
    funded = [x.stats[a, s] for a, s, amt in allocs(p) if amt > 0 and (a, s) in x.stats]
    out = [sum(s[k] for s in funded) for k in ("spend", "n", "num", "den")]
    per100 = lambda a, b: 100 * a / b if b else 0
    rates = [per100(s["n"], s["spend"]) for s in x.stats.values()] + [per100(g["cta_clicks"], g[k]) for g in x.segments.values()
                                                                    for k in ("playbacks_at_start", "playbacks_at_end")]
    for s in list(x.stats.values()):
        out += [per100(s["num"] + 1, s["den"]), (s["p"] or 0) / s["spend"] if s["spend"] else 0]
    return out + rates + [round(r, 1) for r in rates] + projected_numbers(x)


def projected_numbers(x):
    """Projected count and net value of every priced block, funded or not: floor(price * n / spend), count * per - price."""
    out = []
    for ad, sid, price in plan_blocks(x):
        s, per = x.stats.get((ad, sid)), per_outcome(x, ad)
        if price and s and s["n_status"] == "confirmed" and s["spend"]:
            count = math.floor(price * s["n"] / s["spend"] + 1e-9)
            out += [count, count * per - price] if per is not None else [count]
    return out


@lru_cache(maxsize=None)
def media_cache(media_path):
    """What the vision step cached for the media files of one ad (a carousel lists several paths); read from disk, no API client."""
    files = [data.DATASET / m for m in media_path.split("\n") if (data.DATASET / m).is_file()]
    digests = [hashlib.sha256(f.read_bytes()).hexdigest() for f in files]
    return tuple(json.loads(f.read_text(encoding="utf-8")) for d in digests for f in (CODE / "cache").glob(f"media_*_{d}.json"))


def media_text(media_path):
    return " ".join(t for c in media_cache(media_path) for t in strings(c))


def clock_seconds(t):
    """Seconds in an mm:ss.ss (or hh:mm:ss) stamp; None when it is not one."""
    try:
        return sum(float(part) * 60 ** i for i, part in enumerate(reversed(str(t).split(":"))))
    except ValueError:
        return None


def media_span(media_path):
    """Seconds a cached video covers: the latest of its duration, timeline ends and OCR first-seen times; None for stills."""
    marks = [v for c in media_cache(media_path) if c.get("kind") == "video"
             for v in [c.get("duration_s"), *(clock_seconds(b.get(k)) for b in c.get("timeline") or [] for k in ("t_start", "t_end")),
                       *(clock_seconds(o.get("first_seen_t")) for o in c.get("ocr_lines") or [])]]
    return max((v for v in marks if v is not None), default=None)


def media_numbers(x):
    """Numeric facts in the cached media of the case's ads; a duration also counts rounded to whole seconds."""
    caches = [c for a in x.ads.values() if a["media_path"] for c in media_cache(a["media_path"])]
    return [n for c in caches for n in num_leaves(c)] + [round(c["duration_s"]) for c in caches if c.get("duration_s")]


def ad_numbers(x):
    """Numbers printed in the case's ad copy, CTA and media text."""
    texts = [t for a in x.ads.values() for t in (a["copy"], a["cta"], a["media_path"] and media_text(a["media_path"])) if t]
    return [float(n.replace(",", "")) for t in texts for n in RAW_NUMBER.findall(t)]


def sums_and_gaps(pool):
    """Every a+b and |a-b| over the plan numbers: O(n^2) in the pool size."""
    pool = sorted({round(v, 2) for v in pool})
    return [a + b for a, b in combinations_with_replacement(pool, 2)] + [b - a for a, b in combinations(pool, 2)]


def known_numbers(x, p):
    r = x.req
    out = [0, r["budget_usd"], r["outcome_value_usd"], r["incentive_cost_usd"], r["secondary_limit_pct"], p["unallocated_budget_usd"], allocated(p)]
    out += [float(n.replace(",", "")) for n in RAW_NUMBER.findall(r["question"] or "")]
    out += [v for col in ("allocations_json", "decision_metrics_json", "comparisons_json") for v in num_leaves(p[col])]
    out += ad_numbers(x) + sums_and_gaps([v for v in out + list(x.plan_numbers) if isinstance(v, (int, float))])
    out += [n for c in p["comparisons_json"] for t in c.values() if isinstance(t, str) for _, n, _ in text_numbers(t)]
    out += [n for l in x.limits for _, n, _ in text_numbers(l["reason"])]
    out += [s["max_spend_usd"] for s in x.case_scopes.values()] + [l[k] for l in x.limits for k in ("max_spend_usd", "remaining_capacity")]
    out += [d[k] for d in x.deliveries.values() for k in ("spend_usd", "impressions", "clicks", "interactions", "video_starts")]
    out += [o["count"] for o in x.outcomes] + [s[k] for s in x.secondary for k in ("numerator", "denominator", "window_days")]
    out += [s["numerator"] + d for s in x.secondary if s["numerator"] is not None and s["denominator"] for d in (-1, 1)]
    out += [s[k] for s in x.segments.values() for k in ("playbacks_at_start", "playbacks_at_end", "cta_clicks")]
    out += [v for s in x.stats.values() for v in (s["spend"], s["n"], s["num"], s["den"], s["p"], s["rate"])]
    out += derived_numbers(x, p) + list(x.plan_numbers) + media_numbers(x) + [n for _, n, _ in text_numbers(r["brief"])]
    return {round(v, 2) for v in out if isinstance(v, (int, float))}


def known_rates(x):
    """Percentages a rationale may quote: 100*num/den of any secondary report or pooled pair, or of numbers in the question."""
    pairs = [(s["numerator"], s["denominator"]) for s in x.secondary] + [(s["num"], s["den"]) for s in x.stats.values()]
    return x.q_rates | {round(100 * a / b, d) for a, b in pairs if a is not None and b for d in (1, 2)}


def check_r2(x, p):
    known, rates = known_numbers(x, p), known_rates(x)
    suffixes = {float(m.group()) for i in x.owned if (m := re.search(r"\d+$", i))}
    places = lambda raw: min(len(m[1]) if (m := re.search(r"\.(\d+)", raw)) else 0, 2)
    tenths = lambda pool: {float(Decimal(str(k)).quantize(Decimal("0.1"), ROUND_HALF_UP)) for k in pool if abs(k) < 1e15}
    by_places = lambda pool: (pool, tenths(pool), pool)
    known, rates = by_places(known), by_places(rates)
    close = lambda raw, v, pools: v in pools[places(raw)]
    return verdict([], [f"rationale number {raw} not traceable to the plan or records" for raw, v, marked in text_numbers(p["rationale"])
                        if (marked or v >= 10 or "." in raw) and not close(raw, v, known) and not (raw.endswith("%") and close(raw, v, rates))
                        and not (not marked and v in suffixes)])


def check_r3(x, p):
    fails = []
    left = x.budget - allocated(p)
    for c in p["comparisons_json"]:
        label = c.get("comparison_id") or "proposed test"
        if c.get("status") == "analyzed":
            real, seen = x.tests.get(c.get("comparison_id")), x.visible_tests.get(c.get("comparison_id"))
            arms = c.get("arms") or []
            if not real:
                fails.append(f"{label} is not a comparison of this case")
            elif not seen or set(seen["arms"]) != set(real["arms"]):
                fails.append(f"{label} was not fully reported by as_of")
            elif len(arms) < 2 or not set(arms) <= set(real["arms"]):
                fails.append(f"{label} arms {arms} are not real arms {sorted(real['arms'])}")
            fails += [f"{label} lacks {k}" for k in ("varied", "held_fixed", "finding") if not c.get(k)]
        elif c.get("status") == "proposed":
            fails += [f"proposed test lacks {k}" for k in ("varied", "held_fixed", "decision_rule") if not c.get(k)]
            fails += ["proposed test must have a null comparison_id"] * (c.get("comparison_id") is not None)
        else:
            fails.append(f"{label} has status {c.get('status')}")
        if "estimated_cost_usd" in c:
            avail, cost = c.get("available_for_test_usd"), sum(num_leaves(c["estimated_cost_usd"]))
            if avail is not None and abs(avail - left) > TOL:
                fails.append(f"available_for_test_usd {avail} != budget minus allocations {left:g}")
            if "fits_budget" in c and c["fits_budget"] != (left >= cost - 1e-9):
                fails.append(f"fits_budget {c['fits_budget']} contradicts cost {cost:g} against {left:g} available")
    return verdict(fails)


def segment_ranges(x, src, ad):
    """Visible segment ranges (ms) for a segment, delivery or ad source."""
    if src in x.segments:
        ids = [src]
    else:
        target = {d for d, v in x.deliveries.items() if v["ad_id"] == (src if src in x.ads else ad)} if src not in x.deliveries else {src}
        ids = [i for i, s in x.segments.items() if s["delivery_id"] in target]
    return [(x.segments[i]["segment_start_ms"], x.segments[i]["segment_end_ms"]) for i in ids if x.segments[i]["reported_on"] <= x.as_of]


def ad_of(x, src, ad):
    """The ad a creative recommendation points at: its source when that is an ad, delivery or segment, else the ad_variant_id."""
    if src in x.segments:
        src = x.segments[src]["delivery_id"]
    return src if src in x.ads else x.deliveries[src]["ad_id"] if src in x.deliveries else ad


def check_r4(x, p):
    fails, warns, notes = [], [], []
    for rec in p["creative_recommendations_json"]:
        src, ad = rec.get("source_id"), rec.get("ad_variant_id")
        if ad is not None and ad not in x.ads:
            fails.append(f"creative ad {ad} is not an ad of this campaign")
        if src is not None and src not in x.owned:
            fails.append(f"creative source {src} is not a record of this case")
        elif src is not None and (source_info(src)[1] or "") > x.as_of:
            fails.append(f"creative source {src} is dated after as_of")
        times = [((int(h or 0) * 60 + int(m)) * 60 + int(s)) * 1000 + round(float(f"0.{frac or 0}") * 1000)
                 for h, m, s, frac in TIMESTAMP.findall(rec.get("reference") or "")]
        if not times:
            continue
        ranges = segment_ranges(x, src, ad)
        target = x.ads.get(ad_of(x, src, ad)) or {}
        span = media_span(target["media_path"]) if target.get("media_path") else None
        if ranges:
            if not all(any(a <= t <= b for a, b in ranges) for t in times):
                fails.append(f"timestamp {rec.get('reference')} lies outside segment range(s) {ranges} ms")
        elif span is None:
            warns.append(f"timestamp {rec.get('reference')} has no visible video segment on {src or ad}")
        elif max(times) / 1000 > span + TOL:
            warns.append(f"timestamp {rec.get('reference')} lies beyond the {span:g}s the media timeline covers on {src or ad}")
        else:
            notes.append(f"timestamp {rec.get('reference')} grounded in media timeline")
    status, reasons = verdict(fails, warns)
    return (status, reasons) if reasons else ("PASS", notes)


def check_d1(x, p):
    fails, un = [], p["unallocated_budget_usd"]
    if any(not isinstance(a, (int, float)) or a < 0 or float(a) != int(a) for *_, a in allocs(p)):
        fails.append("an allocation is negative or not a whole dollar")
    if not isinstance(un, (int, float)) or un < 0:
        fails.append("unallocated is negative or not numeric")
    elif abs(allocated(p) + un - x.budget) > 1e-6:
        fails.append(f"allocations {allocated(p):g} + unallocated {un:g} != budget {x.budget:g}")
    dupes = [k for k, n in Counter((a, s) for a, s, _ in allocs(p)).items() if n > 1]
    return verdict(fails, [f"{a}@{s} is allocated more than once" for a, s in dupes])


def scope_totals(p):
    totals = Counter()
    for _, s, a in allocs(p):
        totals[s] += a
    return totals


def question_shared_caps(x):
    """[{ads, max_usd}] from the question: the ads the shared cap covers and its latest dated amount on or before as_of."""
    q = x.req["question"] or ""
    ads = [a for t in SHARED_CAP.findall(q) for a in re.findall(r"ad_\d+", t)]
    dated = [(d, float(v.replace(",", ""))) for d, v in CAP_DATED.findall(q) if d <= x.as_of]
    return [{"ads": ads, "max_usd": max(dated)[1]}] if ads and dated else []


def check_d2(x, p):
    fails = []
    for ad, sid, amt in allocs(p):
        sc = x.case_scopes.get(sid)
        if not sc or not sc["eligible"]:
            fails.append(f"{sid} is {'not eligible' if sc else 'not a scope of this case'}")
        if ad not in x.ads or x.ads[ad]["is_peer"]:
            fails.append(f"{ad} is not a campaign ad")
        limit = pair_limit(x, ad, sid)
        if limit and limit["max_spend_usd"] is not None and amt > limit["max_spend_usd"] + 1e-9:
            fails.append(f"{ad}@{sid} ${amt:g} exceeds its ${limit['max_spend_usd']:g} ad limit")
        if limit and limit["remaining_capacity"] == 0 and amt > 0:
            fails.append(f"{ad}@{sid} is funded ${amt:g} but {limit['id']} has remaining_capacity 0")
    for sid, total in scope_totals(p).items():
        cap = x.case_scopes.get(sid, {}).get("max_spend_usd")
        if cap is not None and total > cap + 1e-9:
            fails.append(f"{sid} total ${total:g} exceeds its ${cap:g} scope cap")
    caps, stated = question_shared_caps(x), [{"ads": sc.get("ads") or sc.get("ad_variant_ids") or sc.get("ad_ids") or [], "max_usd": sc.get("max_usd")}
                                             for sc in (x.constraints or {}).get("shared_caps") or []]
    for sc in caps + stated:
        ads = set(sc["ads"])
        total = sum(a for ad, _, a in allocs(p) if ad in ads)
        if sc["max_usd"] is not None and total > sc["max_usd"] + 1e-9:
            fails.append(f"shared cap on {sorted(ads)}: ${total:g} allocated exceeds ${sc['max_usd']:g}")
    return verdict(fails, ["question mentions a shared cap that could not be read"] if not caps and "shared cap" in x.req["question"].lower() else [])


def worst_case_holds(x, ad, sid, p):
    """A funded pair with a pending secondary passes only when the final constraints state a worst case that meets the limit and the entry reports that same count."""
    r = x.req
    w = next((w for w in (x.constraints or {}).get("worst_case_secondary", []) if (w["ad_variant_id"], w["scope_id"]) == (ad, sid)), None)
    m = next((m for m in p["decision_metrics_json"] if (m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")) == (ad, sid)), None)
    sm = (m or {}).get("secondary") or {}
    if not w or not w["denominator"] or x.stats[ad, sid]["s_status"] != "pending":
        return False
    gap = 100 * w["numerator"] - r["secondary_limit_pct"] * w["denominator"]
    return (sm.get("status") == "projected" and sm.get("meets_limit") is True and (sm.get("numerator"), sm.get("denominator")) == (w["numerator"], w["denominator"])
            and (gap <= 1e-9 if r["secondary_operator"] == "<=" else gap >= -1e-9))


def check_d3(x, p):
    fails = []
    for ad, sid, amt in allocs(p):
        s = x.stats.get((ad, sid))
        if amt <= 0:
            continue
        if not s:
            fails.append(f"{ad}@{sid} has no visible delivery")
        elif not s["meets"] and not worst_case_holds(x, ad, sid, p):
            fails.append(f"{ad}@{sid} secondary is {s['s_status'] if s['s_status'] != 'confirmed' else s['rate']}, "
                         f"limit {x.req['secondary_operator']} {x.req['secondary_limit_pct']:g}")
        elif s["p_status"] != "confirmed":
            fails.append(f"{ad}@{sid} primary is {s['p_status']}")
    return verdict(fails)


def rank_key(x, s):
    """Tuple where every element larger means better; None when the pair cannot be ranked."""
    if s["p"] is None:
        return None
    obj = x.req["objective"]
    return (-s["p"],) if obj == "cost_per_outcome" else (s["p"],) if obj == "max_confirmed_outcomes" \
        else (s["p"], s["p"] / s["spend"] if s["spend"] else 0)


def projected_choice(x, p, funded):
    """Warnings when no funded pair holds the best projected primary value among the projected metrics."""
    sign = -1 if x.req["objective"] == "cost_per_outcome" else 1
    vals = {(m["ad_variant_id"], m["scope"]["scope_id"]): sign * m["primary"]["value"] for m in p["decision_metrics_json"]
            if (m.get("primary") or {}).get("status") == "projected" and m["primary"].get("value") is not None}
    best = max(vals.values(), default=None)
    held = funded & vals.keys()
    if held and all(vals[k] < best for k in held):
        top = next(k for k, v in vals.items() if v == best)
        return [f"funded {sorted(held)} is not the best projected block; {top[0]}@{top[1]} projects {sign * best:g}"]
    return []


def check_d4(x, p):
    funded = {(a, s) for a, s, amt in allocs(p) if amt > 0}
    planned = x.constraints or {}
    if planned.get("projection") or planned.get("booking_options") or any(
            (m.get("primary") or {}).get("status") == "projected" for m in p["decision_metrics_json"]):
        return verdict([], projected_choice(x, p, funded))
    totals = scope_totals(p)
    passing = {k: rank_key(x, s) for k, s in x.stats.items()
               if x.case_scopes[k[1]]["eligible"] and s["meets"] and s["p_status"] == "confirmed" and rank_key(x, s)}
    warns = []
    for u, ku in passing.items():
        cap, scope_cap = pair_cap(x, *u), x.case_scopes[u[1]]["max_spend_usd"]
        if u in funded or cap is not None and cap <= 0 or scope_cap is not None and scope_cap - totals[u[1]] <= 0:
            continue
        worse = next((f for f in funded if f in passing and all(a > b for a, b in zip(ku, passing[f]))), None)
        if worse:
            warns.append(f"unfunded passing {u[0]}@{u[1]} beats funded {worse[0]}@{worse[1]} on {x.req['objective']}")
    return verdict([], warns)


FUNCS = {c: globals()[f"check_{c.lower()}"] for c in CHECKS}


def run_check(name, check, x, p):
    try:
        return check(x, p)
    except Exception as e:  # a malformed row is a FAIL on that check, never a crash
        return "FAIL", [f"{name} could not be evaluated: {type(e).__name__}: {e}"]


def evaluate(x, p):
    return {c: run_check(c, f, x, p) for c, f in FUNCS.items()}


def overall(results):
    states = {s for s, _ in results.values()}
    return "FAIL" if "FAIL" in states else "WARN" if "WARN" in states else "PASS"


# ---------- LLM judge ----------

JUDGE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["faithful", "answers_question", "issues", "score_1_to_5"],
                "properties": {"faithful": {"type": "boolean"}, "answers_question": {"type": "boolean"},
                               "issues": {"type": "array", "items": {"type": "string"}}, "score_1_to_5": {"type": "integer"}}}
JUDGE_SYSTEM = ("You audit a marketing budget plan. Decide whether the rationale answers the client's question, whether its claims "
                "are supported by the evidence table, and whether the comparisons are sound (arms, what varied, what held fixed, "
                "decision rule). Allocations are future spend and may differ from historical spend; caps bound them. Judge only against the data given: every visible delivery with its outcome rows, secondary rows and video segments, scopes, limits, comparison arms and the agent's tool outputs; a fact present anywhere in it, or a direct sum, difference or rate of figures in it, is supported. An outcome row with stage funnel, a dashboard or planning-deck definition, or a null count is not a settled result of the success event. Empty comparisons or creative recommendations are correct when the question does not ask for a test or creative change. List concrete issues. A score of 5 means fully faithful and responsive.")
JUDGE_PROMPT_VERSION = 4
JUDGE_REASON_CHARS = 3000
JUDGE_DELIVERIES = 40


def clip(text, n):
    text = text or ""
    return text if len(text) <= n else text[:n] + "..."


def tool_facts(events):
    """What the agent's own tools reported that a rationale may cite: each comparison analysis, and the last plan's notes and sensitivity."""
    calls = [e for e in events or [] if e["event"] == "tool_call" and e.get("result") is not None]
    plan = next((e["result"] for e in reversed(calls) if e["name"] == "simulate_plan"), {})
    analyses = {(e.get("input") or {}).get("comparison_id"): e["result"] for e in calls if e["name"] == "analyze_comparison"}
    return {"comparison_analyses": analyses, "plan_notes": plan.get("notes") or [], "plan_sensitivity": plan.get("sensitivity") or []}


def judge_prompt(x, p):
    where = lambda sc: {k: sc[k] for k in ("country", "region", "audience", "platform", "channel", "device", "os", "language", "age_band") if sc.get(k)}
    visible = lambda r: r["reported_on"] <= x.as_of
    reason = JUDGE_REASON_CHARS // max(1, len(x.limits))
    limit_line = lambda l: (f"{l['id']} max ${l['max_spend_usd']} remaining {l['remaining_capacity']} effective {l['effective_on']} "
                            f"reported {l['reported_on']}" + (" (future window)" if l["effective_on"] > x.as_of else "") + f": {clip(l['reason'], reason)}")
    outcome_rows, secondary_rows, segment_rows = {}, {}, {}
    for o in filter(visible, x.outcomes):
        outcome_rows.setdefault(o["delivery_id"], []).append({"id": o["id"], "event": o["event"], "stage": o["stage"], "count": o["count"],
                                                              "reported": o["reported_on"], "settles": o["settles_on"], "definition": clip(o["measurement_definition"], 220)})
    for c in filter(visible, x.secondary):
        secondary_rows.setdefault(c["delivery_id"], []).append({"id": c["id"], "metric": c["metric"], "numerator": c["numerator"], "denominator": c["denominator"],
                                                                "window_days": c["window_days"], "reported": c["reported_on"], "settles": c["settles_on"]})
    for g in filter(visible, x.segments.values()):
        segment_rows.setdefault(g["delivery_id"], []).append({"id": g["id"], "ms": [g["segment_start_ms"], g["segment_end_ms"]],
                                                              "playbacks": [g["playbacks_at_start"], g["playbacks_at_end"]], "cta_clicks": g["cta_clicks"]})
    seen = [d for d in x.deliveries.values() if d["delivery_date"] <= x.as_of]
    seen.sort(key=lambda d: (d["is_peer"], d["delivery_date"], d["id"]))
    deliveries = [{"id": d["id"], "ad": d["ad_id"], "scope": d["scope_id"], "peer": d["is_peer"], "date": d["delivery_date"], "spend": d["spend_usd"],
                   **{k: d[k] for k in ("impressions", "clicks", "interactions", "video_starts") if d.get(k) is not None},
                   "outcome_rows": outcome_rows.get(d["id"], []), "secondary_rows": secondary_rows.get(d["id"], []), "video_segments": segment_rows.get(d["id"], [])}
                  for d in seen[:JUDGE_DELIVERIES]]
    scopes = {i: {**where(sc), "eligible": sc["eligible"], "cap": sc["max_spend_usd"]} for i, sc in x.scopes.items()}
    table = [{"pair": f"{a}@{s}", "eligible": x.case_scopes[s]["eligible"], "scope_cap": x.case_scopes[s]["max_spend_usd"], "ad_cap": pair_cap(x, a, s),
              "historical_spend": round(v["spend"], 2), "outcomes": v["n"] if v["n_status"] == "confirmed" else None, "primary": v["p"], "secondary": v["rate"],
              "secondary_counts": f"{v['num']}/{v['den']}", "secondary_status": v["s_status"], "meets_limit": v["meets"], "deliveries": v["d"],
              "ad_limits": [limit_line(l) for l in x.limits if (l["ad_id"], l["scope_id"]) == (a, s) and l["reported_on"] <= x.as_of]}
             for (a, s), v in x.stats.items()]
    tests = [{"id": t["id"], "arms": {a: {k: v[k] for k in ("deliveries", "assignment_method", "changed_element", "held_fixed")} for a, v in t["arms"].items()}}
             for t in x.visible_tests.values()]
    ads = [{"id": i, "peer": a["is_peer"], "copy": clip(a["copy"], 300), "cta": a["cta"], "media_text": clip(media_text(a["media_path"]), 500) if a["media_path"] else ""}
           for i, a in x.ads.items()]
    plan = {k: p[k] for k in ("allocations_json", "unallocated_budget_usd", "comparisons_json", "creative_recommendations_json", "rationale")}
    return json.dumps({"prompt_version": JUDGE_PROMPT_VERSION, "as_of": x.as_of, "decision_deadline": x.req["decision_deadline"], "question": x.req["question"],
                       "objective": x.req["objective"], "success_event": x.req["success_event"], "budget": x.budget,
                       "outcome_value_usd": x.req["outcome_value_usd"], "incentive_cost_usd": x.req["incentive_cost_usd"],
                       "secondary_metric": x.req["secondary_metric"], "secondary_operator": x.req["secondary_operator"],
                       "secondary_limit_pct": x.req["secondary_limit_pct"], "signed_contribution_by_ad": x.contrib,
                       "ads": ads, "scopes": scopes, "evidence_table": table, "deliveries": deliveries, "omitted_deliveries": max(0, len(seen) - JUDGE_DELIVERIES),
                       "completed_comparisons_visible_at_cutoff": tests, "tool_outputs": x.tools, "plan": plan}, ensure_ascii=False)


def judge(cases):
    from agent import llm
    return {cid: json.loads(llm.cached_text_call(
        [{"role": "user", "content": judge_prompt(x, p)}], model=llm.JUDGE_MODEL, purpose="judge", case_id=cid, system=JUDGE_SYSTEM,
        max_tokens=4000, cache=False, output_config={"format": {"type": "json_schema", "schema": JUDGE_SCHEMA}})) for cid, (x, p) in cases.items()}


# ---------- agreement with worked samples ----------

def agreement(rows, gold_rows, ids):
    acc, recall, precision = Counter(), [], []
    for cid in ids:
        a, g = parse_row(rows[cid])[0] if cid in rows else None, parse_row(gold_rows[cid])[0]
        if not a or not g:
            continue
        acc["n"] += 1
        acc["alloc"] += sorted(allocs(a)) == sorted(allocs(g))
        acc["unalloc"] += same(a["unallocated_budget_usd"], g["unallocated_budget_usd"])
        pa = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in a["decision_metrics_json"]}
        pg = {(m["ad_variant_id"], m["scope"]["scope_id"]): m for m in g["decision_metrics_json"]}
        acc["pairs"] += set(pa) == set(pg)
        for k, gm in pg.items():
            am = pa.get(k)
            acc["m_total"] += 1
            acc["m_match"] += bool(am) and all(same((am.get(side) or {}).get(f), gm[side].get(f)) for side in ("primary", "secondary")
                                               for f in ("value", "status") + ("meets_limit",) * (side == "secondary"))
        acc["cmp"] += Counter(c.get("status") for c in a["comparisons_json"]) == Counter(c.get("status") for c in g["comparisons_json"])
        ra, rg = set(refs(a)), set(refs(g))
        recall.append(len(ra & rg) / len(rg) if rg else 1.0)
        precision.append(len(ra & rg) / len(ra) if ra else 1.0)
    n = acc["n"] or 1
    return [("allocation exact match", acc["alloc"] / n), ("unallocated match", acc["unalloc"] / n),
            ("decision_metrics pair set match", acc["pairs"] / n), ("decision_metrics value match (per gold entry)", acc["m_match"] / (acc["m_total"] or 1)),
            ("comparison status match", acc["cmp"] / n), ("evidence ref recall (mean)", sum(recall) / max(len(recall), 1)),
            ("evidence ref precision (mean)", sum(precision) / max(len(precision), 1))]


# ---------- fault injection ----------

def rebalance(p, x):
    p["unallocated_budget_usd"] = x.budget - allocated(p)
    return p


def fund(p, x, ad, sid, amount=1):
    p["allocations_json"].append({"ad_variant_id": ad, "scope": {"scope_id": sid}, "allocation_usd": amount})
    return rebalance(p, x)


def m_future_report(p, x):
    row = data._rows("SELECT report_id FROM outcome_reports.outcome_reports WHERE reported_on>? ORDER BY reported_on LIMIT 1", (x.as_of,))
    if row:
        p["evidence_refs_json"].append({"source_id": row[0]["report_id"], "detail": "late report"})
        return p


def m_over_cap(p, x):
    for i, (ad, sid, _) in enumerate(allocs(p)):
        cap = pair_cap(x, ad, sid)
        cap = x.case_scopes[sid]["max_spend_usd"] if cap is None else cap
        if cap is not None:
            p["allocations_json"][i]["allocation_usd"] = int(cap) + 1
            return rebalance(p, x)


def m_fails_secondary(p, x):
    funded = {(a, s) for a, s, _ in allocs(p)}
    bad = next((k for k, s in x.stats.items() if s["meets"] is False and k not in funded and x.case_scopes[k[1]]["eligible"]), None)
    if bad:
        return fund(p, x, *bad)


def m_broken_sum(p, x):
    p["unallocated_budget_usd"] += 1
    return p


def m_other_case(p, x):
    row = data._rows("SELECT scope_id FROM case_scopes.case_scopes WHERE case_id IS NOT NULL AND case_id!=? LIMIT 1", (x.id,))
    p["evidence_refs_json"].append({"source_id": row[0]["scope_id"], "detail": "foreign scope"})
    return p


def m_wrong_number(p, x):
    """Both numbers exceed twice the largest known number, so no single sum or difference of known numbers can reach them."""
    big = 2 * max(known_numbers(x, p)) + 1000.37
    p["rationale"] += f" Expected return is ${big:,.2f} across {int(big) + 17:,} orders."
    return p


def m_ineligible(p, x):
    bad = next((s for s, v in x.case_scopes.items() if not v["eligible"]), None)
    ad = next((a for a, v in x.ads.items() if not v["is_peer"]), None)
    if bad and ad:
        return fund(p, x, ad, bad)


def m_pending_to_zero(p, x):
    for m in p["decision_metrics_json"]:
        if m["secondary"].get("status") == "pending":
            m["secondary"].update(value=0, status="confirmed", meets_limit=x.req["secondary_operator"] == "<=")
            return p


def m_shared_cap(p, x):
    funded = [(a, amt) for a, _, amt in allocs(p) if amt > 0]
    if funded:
        x.constraints = {"shared_caps": [{"ad_variant_ids": sorted({a for a, _ in funded}), "max_usd": sum(amt for _, amt in funded) - 1}]}
        return p


def m_projected_off_by_one(p, x):
    """Re-states a funded confirmed pair as projected one outcome too high: the count for max_confirmed_outcomes, one more (contribution - incentive) of net value."""
    for m in p["decision_metrics_json"]:
        key = (m["ad_variant_id"], m["scope"]["scope_id"])
        s, amt, per = x.stats.get(key), next((a for ad, sid, a in allocs(p) if (ad, sid) == key and a > 0), None), per_outcome(x, key[0])
        if amt and s and s["p_status"] == "confirmed" and s["spend"]:
            count = math.floor(amt * s["n"] / s["spend"] + 1e-9)
            if x.req["objective"] == "max_confirmed_outcomes":
                value = count + 1
            elif x.req["objective"] == "net_value" and per is not None:
                value = round(count * per - amt + per, 2)
            else:
                continue
            m["primary"].update(status="projected", value=value)
            return p


MUTATIONS = (("a. cite outcome report after as_of", m_future_report, "E1"), ("b. allocation above its cap", m_over_cap, "D2"),
             ("c. fund pair that fails the secondary", m_fails_secondary, "D3"), ("d. unallocated breaks the sum", m_broken_sum, "D1"),
             ("e. cite an id from another case", m_other_case, "E2"), ("f. wrong number in rationale", m_wrong_number, "R2"),
             ("g. fund an ineligible scope", m_ineligible, "D2"), ("h. pending secondary set to 0", m_pending_to_zero, "R1"),
             ("i. shared cap overspend", m_shared_cap, "D2"), ("j. projected count off by one", m_projected_off_by_one, "R1"))


def fault_inject(parsed, ctxs):
    """Per mutation: (label, check, cases where it applied, cases where the check left PASS). Cases already failing are skipped."""
    table = []
    for label, mutate, check in MUTATIONS:
        applied = caught = 0
        for cid, p in parsed.items():
            x = copy.copy(ctxs[cid])
            if x.baseline[check][0] != "PASS":
                continue
            if (q := mutate(copy.deepcopy(p), x)) is not None:
                applied += 1
                caught += FUNCS[check](x, q)[0] != "PASS"
        table.append((label, check, applied, caught))
    return table


# ---------- report ----------

def case_steps(x, p):
    kinds = Counter(str(s).rsplit("_", 1)[0] for s in refs(p))
    shown = {(m.get("ad_variant_id"), (m.get("scope") or {}).get("scope_id")): m for m in p["decision_metrics_json"]}
    funded = "; ".join(f"{a}@{s} ${amt:g}" + (f" (primary {shown[a, s]['primary']['value']}, secondary {shown[a, s]['secondary']['value']})" if (a, s) in shown else "")
                       for a, s, amt in allocs(p) if amt > 0) or "nothing funded"
    comps = dict(Counter(c.get("status") for c in p["comparisons_json"]))
    return [f"Evidence: {len(refs(p))} refs ({', '.join(f'{n} {k}' for k, n in kinds.items())}) against as_of {x.as_of}; trace {'checked' if x.trace else 'absent'}.",
            f"Reasoning: {len(p['decision_metrics_json'])} metric pairs recomputed; comparisons {comps or 'none'}; {len(p['creative_recommendations_json'])} creative recommendations.",
            f"Decision: {funded}; unallocated ${p['unallocated_budget_usd']:g} of ${x.budget:g}."]


def themes(results, top=5):
    """Most common WARN/FAIL reasons, clustered by check and the first words once ids, tuples and numbers are masked: [(label, cases, example)]."""
    mask = lambda t: " ".join([w for w in re.sub(r"\([^)]*\)|\$?\d[\d,.]*%?", " ", DATE_TOKEN.sub(" ", ID_TOKEN.sub(" ", t))).split() if re.search("[A-Za-z]", w)][:5])
    groups = {}
    for cid, r in results.items():
        for c, (state, reasons) in r.items():
            for m in reasons if state != "PASS" else []:
                groups.setdefault((c, state, mask(m)), {}).setdefault(cid, m)
    ranked = sorted(groups.items(), key=lambda kv: -len(kv[1]))[:top]
    return [(f"{c} {state}: {words}", len(cases), next(iter(cases.values()))) for (c, state, words), cases in ranked]


def write_report(path, results, steps, judged, fault, gold, elapsed, source, robustness=None):
    tally = Counter(overall(r) for r in results.values())
    lines = ["# Evaluation report", "", f"Source: `{source}`. Cases: {len(results)}. Runtime: {elapsed:.1f}s.", "",
             "Each case is checked on Evidence (S0, E1 to E4), Reasoning (R1 to R4) and Decision (D1 to D4). Checks are code-first and "
             "re-derived from the SQLite records, independent of the agent's own metrics module. FAIL means a hard violation, WARN means "
             "something to review.", "", "## Summary for the reader", "", "Verdicts", "", "| Verdict | Cases |", "| --- | --- |"]
    lines += [f"| {v} | {tally[v]} |" for v in ("PASS", "WARN", "FAIL")]
    lines += ["", "Failures by check", "", "| Check | Meaning | PASS | WARN | FAIL |", "| --- | --- | --- | --- | --- |"]
    for c in CHECKS:
        n = Counter(r[c][0] for r in results.values())
        lines.append(f"| {c} | {MEANING[c]} | {n['PASS']} | {n['WARN']} | {n['FAIL']} |")
    if fault:
        lines += ["", "Fault injection (a mutated copy of each passing case must leave PASS on the expected check)", "",
                  "| Mutation | Expected check | Applied | Caught | Rate |", "| --- | --- | --- | --- | --- |"]
        lines += [f"| {l} | {c} | {a} | {k} | {k / a:.0%} |" if a else f"| {l} | {c} | 0 | 0 | n/a |" for l, c, a, k in fault]
    if judged:
        scores = [j["score_1_to_5"] for j in judged.values()]
        lines += ["", f"LLM judge: sampled {len(judged)} cases. Mean score {sum(scores) / len(scores):.2f}. "
                  f"Faithful {sum(j['faithful'] for j in judged.values())}/{len(judged)}; answers the question "
                  f"{sum(j['answers_question'] for j in judged.values())}/{len(judged)}."]
    top = themes(results)
    lines += ["", "Top issue themes", ""] + [f"{i}. {label} ({n} case{'s' * (n != 1)}). Example: {example}" for i, (label, n, example) in enumerate(top, 1)] \
        if top else ["", "Top issue themes: none, every check passed."]
    if gold:
        lines += ["", "## Agreement with worked samples", "", "| Measure | Value |", "| --- | --- |"] + [f"| {k} | {v:.1%} |" for k, v in gold]
    if robustness:
        body = Path(robustness).read_text(encoding="utf-8").strip().splitlines()
        lines += ["", "## Robustness tests", ""] + (body[1:] if body and body[0].startswith("## ") else body)
    lines += ["", "## Cases", ""]
    for cid, r in results.items():
        lines += [f"### {cid}: {overall(r)}", ""]
        lines += [f"- {c} {s}: {m}" for c, (s, ms) in r.items() if s != "PASS" for m in ms] or ["- All checks passed."]
        lines += [f"- {c} note: {m}" for c, (s, ms) in r.items() if s == "PASS" for m in ms]
        lines += [f"- {line}" for line in steps[cid]]
        if cid in judged:
            lines.append(f"- Judge: score {judged[cid]['score_1_to_5']}; {'; '.join(judged[cid]['issues']) or 'no issues'}")
        lines.append("")
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def load_rows(path):
    """(rows by case_id, header, {case_id: row count} for ids that appear more than once)."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows, fields = list(reader), reader.fieldnames
    if fields is None:
        sys.exit(f"error: {path} is empty, expected a header and one row per case")
    if not rows:
        sys.exit(f"error: {path} has a header and no data rows")
    counts = Counter(r.get("case_id") for r in rows)
    return {r["case_id"]: r for r in rows if r.get("case_id")}, fields, {c: n for c, n in counts.items() if c and n > 1}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", default=str(CODE.parent / "output.csv"))
    ap.add_argument("--requests", default=str(data.DATASET / "marketing_requests.csv"))
    ap.add_argument("--run-id")
    ap.add_argument("--judge", type=int, default=0)
    ap.add_argument("--gold")
    ap.add_argument("--fault-inject", action="store_true")
    ap.add_argument("--robustness", help="markdown file written by robustness.py, appended to evaluation.md")
    ap.add_argument("--out-dir", default=str(Path(__file__).parent))
    ap.add_argument("--only-output-cases", action="store_true", help="evaluate only the cases present in --output (subset runs)")
    ap.add_argument("--no-fail", action="store_true", help="exit 0 even when a case FAILs or none was evaluated")
    args = ap.parse_args()
    if args.run_id:
        os.environ["RUN_ID"] = args.run_id
    start = time.time()
    ids = [r["case_id"] for r in data.load_requests(args.requests)]
    rows, fields, dupes = load_rows(args.output)
    missing = [c for c in ids if c not in rows]
    if unknown := sorted(set(rows) - set(ids)):
        print(f"notice: {len(unknown)} output row(s) match no request: {', '.join(unknown[:5])}")
    if args.only_output_cases:
        ids = [c for c in ids if c in rows]
    if missing:
        print(f"notice: {len(missing)} request(s) have no output row; " + ("skipped by --only-output-cases" if args.only_output_cases
              else "reported as FAIL (use --only-output-cases for a subset run)"))
    results, steps, parsed, ctxs = {}, {}, {}, {}
    for cid in ids:
        p, err = (None, f"{dupes[cid]} output rows share this case_id") if cid in dupes else parse_row(rows[cid], fields) if cid in rows \
            else (None, "no output row for this case")
        if p:
            try:
                x = ctxs[cid] = build_ctx(cid, args.run_id)
                results[cid] = x.baseline = evaluate(x, p)
                steps[cid], parsed[cid] = case_steps(x, p), p
                continue
            except Exception as e:  # a case that cannot be evaluated is a FAIL, never a crash
                ctxs.pop(cid, None)
                err = f"{type(e).__name__}: {e}"
        results[cid], steps[cid] = {c: ("FAIL", [err]) for c in CHECKS}, [err]
        if cid in rows:
            results[cid]["S0"] = ("FAIL", raw_problems(rows[cid], fields) or [err])
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    sample = random.Random(0).sample(sorted(parsed), min(args.judge, len(parsed)))
    judged = judge({c: (ctxs[c], parsed[c]) for c in sample}) if sample else {}
    gold = agreement(rows, load_rows(args.gold)[0], ids) if args.gold else None
    fault = fault_inject(parsed, ctxs) if args.fault_inject else None
    write_report(out / "evaluation.md", results, steps, judged, fault, gold, time.time() - start, args.output, args.robustness)
    if args.run_id:
        from agent import llm
        llm.write_usage_report(out / "usage_report.md", args.run_id, request_count=len(ids))
    tally = Counter(overall(r) for r in results.values())
    print(f"cases={len(ids)} PASS={tally['PASS']} WARN={tally['WARN']} FAIL={tally['FAIL']} runtime={time.time() - start:.1f}s")
    for c in CHECKS:
        n = Counter(r[c][0] for r in results.values())
        print(f"  {c}: PASS={n['PASS']} WARN={n['WARN']} FAIL={n['FAIL']}")
    for k, v in gold or []:
        print(f"  {k}: {v:.1%}")
    for l, c, a, k in fault or []:
        print(f"  {l} [{c}]: {k}/{a}")
    sys.exit(0 if args.no_fail else int(bool(tally["FAIL"]) or not ids))


if __name__ == "__main__":
    main()
