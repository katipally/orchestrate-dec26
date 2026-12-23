"""Deterministic metrics core: per-delivery metrics, caps, allocation, A/B pooling, video segments, test feasibility.

Every number here is computed from data.py rows, so each one is traceable to a source id.
"""
import math
import os
import random
import re
from collections import defaultdict
from itertools import combinations
from datetime import date, timedelta
from fractions import Fraction
from operator import ge, le

from . import data

OPS = {"<=": le, ">=": ge}
# unsigned rolling dashboard rows are never a settled outcome; the default is the one wording the samples verify
DECOY_PATTERN = re.compile(os.environ.get("DECOY_PATTERN", r"^\s*(operational\s+)?dashboard"), re.I)
MAX_BOOKING_OPTIONS = int(os.environ.get("MAX_BOOKING_OPTIONS", 12))
AB_DRAWS = int(os.environ.get("AB_DRAWS", 20000))
INF = float("inf")


def _num(x):
    return int(x) if isinstance(x, float) and x.is_integer() else x


def _q(x):
    """Exact money: the decimal as written, never its binary float."""
    if not math.isfinite(float(x)):
        raise ValueError(f"not a finite number: {x!r}")
    return Fraction(str(x))


def _usd(x):
    """The one place money turns into a float: cents, at the output boundary."""
    return round(float(x), 2)


UNIT = _q(os.environ.get("ALLOCATION_UNIT", "1"))  # greedy allocations are whole multiples of this
if UNIT <= 0:
    raise ValueError("ALLOCATION_UNIT must be positive")


def _natural(s):
    """Sort key that orders ad_9 before ad_10."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


def _latest(rows):
    return max(rows, key=lambda r: (r["reported_on"], _natural(r["id"])), default=None)


def _meets(num, den, op, limit):
    """Integer-exact compare of 100*num/den against limit. None when there is no usable rate."""
    return bool(OPS[op](Fraction(num * 100), Fraction(str(limit)) * den)) if den else None


def _pool_secondary(deliveries, sec_by, metric):
    """-> (status, numerator, denominator, report ids), summed across the deliveries. Any pending or missing part wins."""
    rows = [sec_by.get((d["id"], metric)) for d in deliveries]
    ids = [r["id"] for r in rows if r]
    if not rows or not all(rows):
        return "unavailable", None, None, ids
    if any(r["numerator"] is None for r in rows):
        return "pending", None, None, ids
    num, den = sum(r["numerator"] for r in rows), sum(r["denominator"] for r in rows)
    return ("confirmed" if den else "unavailable"), num, den, ids


def _measure(case, deliveries, out_by, sec_by):
    """One pooled row for deliveries of one (ad, scope) pair or one A/B arm. Pending beats confirmed."""
    outs = [out_by.get(d["id"]) for d in deliveries]
    if not outs or not all(outs):
        n_status, n = "unavailable", None
    elif any(o["count"] is None for o in outs):
        n_status, n = "pending", None
    else:
        n_status, n = "confirmed", sum(o["count"] for o in outs)
    s_status, num, den, sec_ids = _pool_secondary(deliveries, sec_by, case["secondary_metric"])
    return {
        "ad": deliveries[0]["ad_id"] if deliveries else None, "scope": deliveries[0]["scope_id"] if deliveries else None,
        "deliveries": deliveries, "delivery_ids": [d["id"] for d in deliveries], "spend": sum(_q(d["spend_usd"]) for d in deliveries),
        "clicks": sum(d.get("clicks") or 0 for d in deliveries), "n": n, "n_status": n_status,
        "out_ids": [o["id"] for o in outs if o], "num": num, "den": den, "s_status": s_status, "sec_ids": sec_ids,
        "sec_val": round(100 * num / den, 2) if den and num is not None else None,
        "meets": _meets(num, den, case["secondary_operator"], case["secondary_limit_pct"]) if num is not None else None,
    }


def _load(case_id):
    """Case, visible deliveries, the latest outcome per delivery and the latest secondary per (delivery, metric)."""
    case = data.get_case(case_id)
    as_of = case["as_of"]
    deliveries = data.get_deliveries(case_id, as_of)
    ids = [d["id"] for d in deliveries]
    outs = defaultdict(list)
    for o in data.get_outcomes(ids, as_of):
        if (o["stage"] == "outcome" and o["event"] == case["success_event"]
                and not DECOY_PATTERN.search(o.get("measurement_definition") or "")):
            outs[o["delivery_id"]].append(o)
    secs = defaultdict(list)
    for s in data.get_secondary(ids, as_of):
        secs[(s["delivery_id"], s["metric"])].append(s)
    return case, deliveries, {k: _latest(v) for k, v in outs.items()}, {k: _latest(v) for k, v in secs.items()}


def _per_outcome(case, c, ad=None):
    """Exact net contribution per qualifying outcome: the ad's own contribution, else the case-wide one, minus the incentive."""
    base = c.get("contribution_by_ad", {}).get(ad)
    if base is None:
        base = c.get("contribution_per_outcome_usd")
    if base is None:
        base = c.get("outcome_value_usd", case["outcome_value_usd"])
    inc = c.get("incentive_cost_usd", case["incentive_cost_usd"]) or 0
    return None if base is None else _q(base) - _q(inc)


def _edge(den, op, limit):
    """The boundary numerator at this denominator: the most failures a <= limit allows, the fewest a >= limit needs."""
    bound = _q(limit) * den / 100
    return math.floor(bound) if op == "<=" else math.ceil(bound)


def _tight(*vals):
    """A cap override only tightens: the smallest known limit, None when there is none."""
    known = [v for v in vals if v is not None]
    return min(known) if known else None


def _cpa(r):
    """Float division, so a half-cent tie rounds the way the evaluator and the reference outputs round it."""
    return round(float(r["spend"]) / r["n"], 2) if r["n"] else None


def _primary(case, r, per):
    spend, n = r["spend"], r["n"]
    if case["objective"] == "max_confirmed_outcomes":
        name, unit, value = "max_confirmed_outcomes", "count", n
    elif case["objective"] == "net_value":
        name, unit, value = "net_value", "USD", None if n is None or per is None else _usd(n * per - spend)
    else:
        name, unit, value = "cost_per_outcome", "USD", _cpa(r)
    status = r["n_status"] if r["n_status"] != "confirmed" or value is not None else "unavailable"
    return {"name": name, "value": value, "unit": unit, "status": status}


def _secondary(case, r):
    return {"name": case["secondary_metric"], "value": r["sec_val"], "unit": "percent", "status": r["s_status"],
            "numerator": r["num"], "denominator": r["den"], "operator": case["secondary_operator"],
            "limit": _num(case["secondary_limit_pct"]), "meets_limit": r["meets"]}


def _entry(case, r, per):
    return {
        "ad_variant_id": r["ad"], "scope": {"scope_id": r["scope"]}, "spend_usd": _usd(r["spend"]), "qualifying_outcomes": r["n"],
        "primary": _primary(case, r, per), "secondary": _secondary(case, r),
        "delivery_id": r["delivery_ids"][0], "delivery_ids": r["delivery_ids"],
        "outcome_report_id": r["out_ids"][0] if r["out_ids"] else None,
        "secondary_report_id": r["sec_ids"][0] if r["sec_ids"] else None,
    }


def _rank_value(r, ranking, per):
    """Exact, higher is better; None means the row cannot be ranked."""
    n, spend = r["n"], r["spend"]
    net = None if n is None or per is None else n * per - spend
    return {"cost_per_outcome": -spend / n if n else None,
            "max_confirmed_outcomes": n,
            "net_value_per_dollar": net / spend if net is not None and spend else None,
            "net_value_total": net}[ranking]


def _set_projected(e, r, price, per, mode, count=None):
    """Write a block's projected primary on the entry; the count defaults to floor(price * hist_outcomes / hist_spend).

    -> (count, exact worth in the mode's unit; None when the net cannot be priced).
    """
    count = int(price * r["n"] / r["spend"]) if count is None else count
    net = None if per is None else count * per - price
    worth = net if mode == "net_value" else Fraction(count)
    value = None if worth is None else _usd(worth) if mode == "net_value" else count
    e["primary"] = {"name": "net_value" if mode == "net_value" else "max_confirmed_outcomes", "value": value,
                    "unit": "USD" if mode == "net_value" else "count", "status": "projected" if value is not None else "unavailable"}
    return count, worth


def _project(spec, budget, by_pair, per_of, price_of, eligible, room):
    """Price each whole block at floor(price * hist_outcomes / hist_spend), then fund the single best one. O(B) in blocks.

    Best = exact worth, then more outcomes, then lower price, then ad and scope in natural order.
    """
    mode = "net_value" if spec["mode"] == "net_value" else "max_outcomes"
    best = None
    for b in spec["blocks"]:
        r, e = by_pair.get((b["ad_variant_id"], b["scope_id"]), (None, None))
        if r is None or r["n"] is None or not r["spend"]:
            continue
        price = b.get("price_usd")
        price = price_of(b["scope_id"], b["ad_variant_id"]) if price is None else price
        if price is None:
            continue
        price = _q(price)
        count, worth = _set_projected(e, r, price, per_of(r["ad"]), mode)
        if (worth is not None and eligible(r) and price <= min(budget, room(r["ad"], r["scope"])) and (mode != "net_value" or worth > 0)):
            rank = (-worth, -count, price, _natural(r["ad"]), _natural(r["scope"]))
            if best is None or rank < best[0]:
                best = (rank, r, count, price)
    return best


def _book(options, case, objective, budget, fits):
    """Best set of fixed options with disjoint scopes within budget. O(2^k * L) for k options and L legs; k <= MAX_BOOKING_OPTIONS.

    Ranked by the objective (net_value: sum of option net_usd; max_confirmed_outcomes: count; cost_per_outcome: cost / count,
    lower first), then more outcomes, lower cost, and the legs' ads and scopes in natural order.
    """
    op, limit = case["secondary_operator"], case["secondary_limit_pct"]
    usable = [o for o in options if o.get("projected_outcomes") is not None and (o.get("leg_limit_pct") is None
              or all(_meets(l["secondary_numerator"], l["secondary_denominator"], op, o["leg_limit_pct"]) for l in o["legs"]))]
    best = None
    for k in range(1, len(usable) + 1):
        for combo in combinations(usable, k):
            legs = [l for o in combo for l in o["legs"]]
            scopes = [l["scope_id"] for l in legs]
            cost, num, den = sum(_q(l["usd"]) for l in legs), sum(o["secondary_numerator"] for o in combo), sum(o["secondary_denominator"] for o in combo)
            outcomes = sum(o["projected_outcomes"] for o in combo)
            if len(set(scopes)) < len(scopes) or cost > budget or not _meets(num, den, op, limit) or not fits(legs):
                continue
            worth = (sum(o["net_usd"] for o in combo) if objective == "net_value"
                     else (-cost / outcomes if outcomes else None) if objective == "cost_per_outcome" else Fraction(outcomes))
            if worth is None or (objective == "net_value" and worth <= 0):
                continue
            rank = (-worth, -outcomes, cost, sorted((_natural(l["ad_variant_id"]), _natural(l["scope_id"])) for l in legs))
            if best is None or rank < best[0]:
                best = (rank, {"option_ids": [o["option_id"] for o in combo], "legs": legs, "projected_outcomes": outcomes,
                               "cost_usd": _num(_usd(cost)), "secondary_numerator": num, "secondary_denominator": den})
    return best and best[1]


def compute_case(case_id, constraints=None):
    """Metrics, caps and a greedy allocation for one case. O(D log D) in the case's deliveries D, plus the data.py queries.

    Money is exact (Fraction) inside and rounded to cents only in the returned dicts. Greedy amounts are multiples of ALLOCATION_UNIT.
    Ranking ties break on exact value, more outcomes, lower spend, then ad and scope ids in natural order, never on input order.

    constraints keys (all optional): exclude, cap_overrides (tighten only), shared_caps, extra_limits, min_confirmed_outcomes,
    indivisible_blocks, outcome_value_usd, incentive_cost_usd, contribution_per_outcome_usd, contribution_by_ad, ranking,
    hold_all, null_scope_cap, worst_case_secondary, projection (replaces the greedy fill with one projected block),
    booking_options (replaces the greedy fill with the best set of fixed options, ranked by the case objective; legs with history
    get server-computed floor(usd * outcomes / spend) projections that replace any model figure, unless the option is quoted: true
    with a projected_outcomes; at most MAX_BOOKING_OPTIONS options, since the search is O(2^k)).
    hold_all funds nothing but still writes the projected primaries of projection / booking_options.
    contribution_by_ad / contribution_per_outcome_usd are GROSS per outcome, before the incentive; net per outcome = contribution - incentive_cost_usd.
    "sensitivity" lists [{pair, kind, value, detail}] for honest what-would-change text.
    Entries carry delivery_id / outcome_report_id / secondary_report_id (and delivery_ids when pooled); strip them for the CSV.
    """
    c = constraints or {}
    case, deliveries, out_by, sec_by = _load(case_id)
    as_of = case["as_of"]
    scopes = {s["id"]: s for s in data.get_scopes(case_id)}
    pairs = defaultdict(list)
    for d in deliveries:
        if not d["is_peer"] and scopes.get(d["scope_id"], {}).get("eligible"):
            pairs[(d["ad_id"], d["scope_id"])].append(d)
    rows = [_measure(case, ds, out_by, sec_by) for ds in pairs.values()]
    notes, used = [], dict.fromkeys([case_id] + sorted({r["scope"] for r in rows}))
    for r in rows:
        used.update(dict.fromkeys(r["delivery_ids"] + r["out_ids"] + r["sec_ids"]))

    pend = {}
    for r in rows:
        if r["s_status"] == "pending":
            reps = [sec_by[(d["id"], case["secondary_metric"])] for d in r["deliveries"]]
            known = sum(p["numerator"] or 0 for p in reps)
            den = sum(p["denominator"] or 0 for p in reps)
            if den:
                pend[(r["ad"], r["scope"])] = (known, den - sum(p["denominator"] or 0 for p in reps if p["numerator"] is not None), den)
    stated = {}
    for w in c.get("worst_case_secondary", []):
        stated[(w["ad_variant_id"], w["scope_id"])] = (w["numerator"], w["denominator"])
        r = next((r for r in rows if (r["ad"], r["scope"]) == (w["ad_variant_id"], w["scope_id"])), None)
        if r:
            num, den = w["numerator"], w["denominator"]
            r.update(num=num, den=den, s_status="projected", sec_val=round(100 * num / den, 2),
                     meets=_meets(num, den, case["secondary_operator"], case["secondary_limit_pct"]))
            notes.append(f"{r['ad']} in {r['scope']}: worst-case secondary {num}/{den}")
        used[w.get("source_id")] = None

    def per_of(ad):
        return _per_outcome(case, c, ad)

    inc = c.get("incentive_cost_usd", case["incentive_cost_usd"]) or 0
    for who, v in [*c.get("contribution_by_ad", {}).items(), ("all ads", c.get("contribution_per_outcome_usd"))]:
        if v is not None and inc and _q(v) <= _q(inc):
            notes.append(f"contribution {v} for {who} is <= the incentive {inc}; likely already net of the incentive "
                         f"(contribution is gross, the incentive is subtracted again)")

    entries = [_entry(case, r, per_of(r["ad"])) for r in rows]
    by_pair = {(r["ad"], r["scope"]): (r, e) for r, e in zip(rows, entries)}

    limit_rows = defaultdict(list)
    for l in data.get_limits(case_id, as_of):
        if not l["future_window"]:
            limit_rows[(l["scope_id"], l["ad_id"])].append(l)

    scope_override = {o["scope_id"]: o["max_usd"] for o in c.get("cap_overrides", []) if not o.get("ad_variant_id")}
    ad_override = {(o["scope_id"], o["ad_variant_id"]): o["max_usd"] for o in c.get("cap_overrides", []) if o.get("ad_variant_id")}
    for x in (*c.get("cap_overrides", []), *c.get("shared_caps", []), *c.get("projection", {}).get("blocks", []),
              *c.get("booking_options", [])):
        used[x.get("source_id")] = None
    scope_cap = {}
    for sid, s in scopes.items():
        cap = _tight(s["max_spend_usd"], scope_override.get(sid))
        if cap is None and any(r["scope"] == sid for r in rows):
            notes.append(f"{sid} has no cap; " + ("unfundable" if c.get("null_scope_cap") == "unfundable" else "bounded by budget"))
            cap = 0 if c.get("null_scope_cap") == "unfundable" else None
        scope_cap[sid] = cap

    def limit_for(scope, ad):
        """Dollar cap = the latest in-force row that states one; remaining_capacity 0 on the latest row means $0 -> (max usd, [source id])."""
        rows = sorted(limit_rows[(scope, ad)], key=lambda l: (l["effective_on"], l["reported_on"], _natural(l["id"])))
        if rows and rows[-1]["remaining_capacity"] == 0:
            return 0, [rows[-1]["id"]]
        l = next((l for l in reversed(rows) if l["max_spend_usd"] is not None), None)
        return (l["max_spend_usd"], [l["id"]]) if l else (None, [])

    def ad_cap(scope, ad):
        cap, ids = limit_for(scope, ad)
        return _tight(cap, ad_override.get((scope, ad))), ids

    caps = []
    for r in rows:
        cap, ids = ad_cap(r["scope"], r["ad"])
        found = _tight(scope_cap[r["scope"]], cap)
        caps.append({"ad_variant_id": r["ad"], "scope_id": r["scope"], "scope_cap": scope_cap[r["scope"]], "ad_cap": cap,
                     "effective_cap": found, "source_ids": [r["scope"], *ids]})
        used.update(dict.fromkeys(ids))

    excluded = {(x["ad_variant_id"], x["scope_id"]): x for x in c.get("exclude", [])}
    for x in excluded.values():
        used[x.get("source_id")] = None
        notes.append(f"{x['ad_variant_id']} in {x['scope_id']} excluded" + (f": {x['reason']}" if x.get("reason") else ""))

    extra_checks = []

    def passes_extra(r):
        ok = True
        for x in c.get("extra_limits", []):
            status, num, den, ids = _pool_secondary(r["deliveries"], sec_by, x["metric"])
            meets = _meets(num, den, x["operator"], x["limit_pct"]) if num is not None else None
            extra_checks.append({"ad_variant_id": r["ad"], "scope_id": r["scope"], "metric": x["metric"], "status": status,
                                 "value": round(100 * num / den, 2) if den and num is not None else None,
                                 "operator": x["operator"], "limit": x["limit_pct"], "meets_limit": meets, "source_ids": ids})
            used.update(dict.fromkeys(ids))
            ok = ok and meets is True
        return ok

    ranking = c.get("ranking") or {"cost_per_outcome": "cost_per_outcome", "max_confirmed_outcomes": "max_confirmed_outcomes",
                                    "net_value": "net_value_per_dollar"}[case["objective"]]
    min_n = c.get("min_confirmed_outcomes")

    def eligible(r):
        return (r["meets"] is True and (r["ad"], r["scope"]) not in excluded
                and (not min_n or (r["n_status"] == "confirmed" and r["n"] >= min_n)) and passes_extra(r))

    scope_left = {sid: INF if cap is None else _q(cap) for sid, cap in scope_cap.items()}
    pools = [{"ads": set(p["ad_variant_ids"]), "left": _q(p["max_usd"])} for p in c.get("shared_caps", [])]
    blocks = {(b["ad_variant_id"], b["scope_id"]): _q(b["block_usd"]) for b in c.get("indivisible_blocks", [])}
    budget_left, allocations, booking, ranked = _q(case["budget_usd"] or 0), [], None, []

    def room(ad, sid):
        cap, _ids = ad_cap(sid, ad)
        return min(scope_left.get(sid, INF), INF if cap is None else _q(cap), *(p["left"] for p in pools if ad in p["ads"]))

    def allocate(ad, sid, amt):
        nonlocal budget_left
        allocations.append({"ad_variant_id": ad, "scope": {"scope_id": sid}, "allocation_usd": _num(_usd(amt))})
        scope_left[sid] = scope_left.get(sid, INF) - amt
        budget_left -= amt
        for p in pools:
            if ad in p["ads"]:
                p["left"] -= amt

    hold = c.get("hold_all")
    if hold:
        notes.append("hold_all: nothing funded")
    if c.get("booking_options"):
        if len(c["booking_options"]) > MAX_BOOKING_OPTIONS:
            raise ValueError(f"{len(c['booking_options'])} booking options; at most {MAX_BOOKING_OPTIONS} are searched (2^k combinations). "
                             "Drop options that cannot win or merge them.")

        def fits(legs):
            per_scope = defaultdict(int)
            for l in legs:
                per_scope[l["scope_id"]] += _q(l["usd"])
            return (all(_q(l["usd"]) <= room(l["ad_variant_id"], l["scope_id"]) for l in legs)
                    and all(v <= scope_left.get(s, INF) for s, v in per_scope.items()))

        options = []
        for o in c["booking_options"]:
            rs = [by_pair.get((l["ad_variant_id"], l["scope_id"]), (None, None))[0] for l in o["legs"]]
            counts = None
            if o.get("quoted") and o.get("projected_outcomes") is not None:
                notes.append(f"{o['option_id']}: quoted projection kept")
            elif all(r and r["n"] is not None and r["spend"] for r in rs):
                counts = [int(_q(l["usd"]) * r["n"] / r["spend"]) for l, r in zip(o["legs"], rs)]
                if o.get("projected_outcomes") not in (None, sum(counts)):
                    notes.append(f"{o['option_id']}: model projection {o['projected_outcomes']} replaced by {sum(counts)}")
                o = {**o, "projected_outcomes": sum(counts)}
            pers, usd, net = [per_of(l["ad_variant_id"]) for l in o["legs"]], sum(_q(l["usd"]) for l in o["legs"]), None
            if None not in pers:
                if counts is not None:
                    net = sum(n * p for n, p in zip(counts, pers)) - usd
                elif o.get("projected_outcomes") is not None and usd:
                    net = o["projected_outcomes"] * sum(_q(l["usd"]) * p for l, p in zip(o["legs"], pers)) / usd - usd
            options.append({**o, "net_usd": net})
        objective = case["objective"]
        if objective == "net_value" and any(o["net_usd"] is None and o.get("projected_outcomes") is not None for o in options):
            notes.append("an option has no contribution per outcome to price; options ranked by projected outcomes")
            objective = "max_confirmed_outcomes"
        booking = None if hold else _book(options, case, objective, budget_left, fits)
        won = (booking or {}).get("option_ids", [])
        mode = "net_value" if case["objective"] == "net_value" else "max_outcomes"
        for o in sorted(options, key=lambda o: (o["option_id"] in won, o.get("projected_outcomes") or 0, _natural(o["option_id"]))):
            quoted_count = o.get("projected_outcomes") if o.get("quoted") and len(o["legs"]) == 1 else None
            for l in o["legs"]:
                r, e = by_pair.get((l["ad_variant_id"], l["scope_id"]), (None, None))
                if r and (quoted_count is not None or (r["n"] is not None and r["spend"])):
                    _set_projected(e, r, _q(l["usd"]), per_of(r["ad"]), mode, quoted_count)
        if booking:
            for l in booking["legs"]:
                allocate(l["ad_variant_id"], l["scope_id"], _q(l["usd"]))
            notes.append(f"booked {'+'.join(booking['option_ids'])}: {booking['projected_outcomes']} projected outcomes, "
                         f"secondary {booking['secondary_numerator']}/{booking['secondary_denominator']}")
        elif not hold:
            notes.append("no booking option combination is feasible")
    elif c.get("projection"):
        best = _project(c["projection"], budget_left, by_pair, per_of, lambda sid, ad: limit_for(sid, ad)[0], eligible, room)
        if best and not hold:
            _, r, count, price = best
            allocate(r["ad"], r["scope"], price)
            notes.append(f"projection funds {r['ad']} in {r['scope']} at ${float(price):g} for {count} projected outcomes")
        elif not hold:
            notes.append("projection: no block qualifies; nothing funded")
    elif not hold:
        for r, e in zip(rows, entries):
            key = _rank_value(r, ranking, per_of(r["ad"]))
            if (e["primary"]["value"] is not None and key is not None and eligible(r)
                    and (case["objective"] != "net_value" or _rank_value(r, "net_value_total", per_of(r["ad"])) > 0)):
                ranked.append((key, r))
        ranked.sort(key=lambda kr: (-kr[0], -kr[1]["n"], kr[1]["spend"], _natural(kr[1]["ad"]), _natural(kr[1]["scope"])))
        for _, r in ranked:
            sid = r["scope"]
            amt = min(room(r["ad"], sid), budget_left)
            block = blocks.get((r["ad"], sid))
            amt = amt // UNIT * UNIT if block is None else (block if amt >= block else 0)
            if amt > 0:
                allocate(r["ad"], sid, amt)

    op, limit = case["secondary_operator"], case["secondary_limit_pct"]
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocations}
    sensitivity = []

    def sense(r, kind, value, detail):
        sensitivity.append({"pair": {"ad_variant_id": r["ad"], "scope_id": r["scope"]}, "kind": kind, "value": value, "detail": detail})

    for r in rows:
        key = (r["ad"], r["scope"])
        if key in pend and key not in excluded:
            known, unresolved, den = pend[key]
            base, den = stated.get(key, (known, den))
            worst = base if key in stated else known + unresolved
            edge = _edge(den, op, limit)
            sense(r, "pending_secondary", edge - base,
                  f"best {known}/{den}, worst {worst}/{den}; limit {op} {limit:g}% allows numerator {op} {edge}, "
                  f"so {edge - base} more failures beyond {base} are tolerated")
        elif r["meets"] is False and key not in funded:
            n0 = len(extra_checks)
            only_secondary = eligible({**r, "meets": True})
            del extra_checks[n0:]
            if only_secondary:
                edge = _edge(r["den"], op, limit)
                sense(r, "secondary_needed", edge, f"has {r['num']}/{r['den']}; would pass with numerator {op} {edge} at the same denominator")
    if ranking == "cost_per_outcome" and len(ranked) > 1:
        (_, best), (_, runner) = ranked[:2]
        sense(runner, "break_even_cpa", _cpa(best), f"runner-up cost per outcome {_cpa(runner)} would need to fall below {_cpa(best)} to rank first")

    out = {"entries": entries, "allocations": allocations, "unallocated_budget_usd": _num(_usd(budget_left)), "caps": caps,
           "used_source_ids": [i for i in used if i], "notes": notes, "sensitivity": sensitivity}
    if c.get("extra_limits"):
        out["extra_checks"] = extra_checks
    if booking:
        out["booking"] = booking
    return out


def _prob_better(a, b):
    """P(arm b gets more outcomes per dollar than arm a): Beta(1 + n, 1 + clicks - n) posterior on outcome-per-click, scaled by clicks per dollar.

    O(AB_DRAWS). Seeded, so the same data always gives the same probability.
    """
    if any(r["n"] is None or not r["clicks"] or not r["spend"] or r["n"] > r["clicks"] for r in (a, b)):
        return None
    rng = random.Random(0)

    def per_dollar(r):
        return rng.betavariate(1 + r["n"], 1 + r["clicks"] - r["n"]) * r["clicks"] / float(r["spend"])

    return sum(per_dollar(b) > per_dollar(a) for _ in range(AB_DRAWS)) / AB_DRAWS


def analyze_ab(case_id, comparison_id):
    """Per-arm pooled metrics plus P(second arm beats first) for the first two arms in natural sort order. An arm with no visible deliveries is reported empty."""
    case, deliveries, out_by, sec_by = _load(case_id)
    test = next(t for t in data.get_ab_tests(case_id, case["as_of"]) if t["id"] == comparison_id)
    by_id = {d["id"]: d for d in deliveries}
    arms, rows, notes, used = [], {}, [], dict.fromkeys([comparison_id])
    for arm_id in sorted(test["arms"], key=_natural):
        visible = [by_id[i] for i in test["arms"][arm_id]["deliveries"] if i in by_id]
        r = rows[arm_id] = _measure(case, visible, out_by, sec_by)
        if not visible:
            notes.append(f"{arm_id} has no visible deliveries")
        arms.append({"arm_id": arm_id, "delivery_ids": r["delivery_ids"], "spend_usd": _usd(r["spend"]), "outcomes": r["n"],
                     "primary": _primary(case, r, _per_outcome(case, {})), "secondary": _secondary(case, r), "meets_limit": r["meets"]})
        used.update(dict.fromkeys(r["delivery_ids"] + r["out_ids"] + r["sec_ids"]))
    first, second, *_ = [rows[a] for a in rows] + [None, None]
    arm_list = list(test["arms"].values())
    return {"comparison_id": comparison_id, "arms": arms, "notes": notes,
            "prob_arm_better": _prob_better(first, second) if second else None,
            "changed_element": " | ".join(sorted({a["changed_element"] for a in arm_list})),
            "held_fixed": " | ".join(sorted({a["held_fixed"] for a in arm_list})), "source_ids": list(used)}


def _timestamp(ms):
    s, frac = divmod(ms, 1000)
    return f"{s // 60:02d}:{s % 60:02d}" + (f".{frac:03d}".rstrip("0") if frac else "")


def segment_stats(delivery_id, as_of):
    """Segments by CTA clicks per 100 playbacks at segment start, best first; the opening segment (start 0) goes last."""
    # The opening segment's base is every playback, not the viewers who stayed, so its rate is not comparable with later segments.
    latest = {}
    for s in data.get_video_segments([delivery_id], as_of):
        k = s["segment_start_ms"]
        latest[k] = s if k not in latest or s["reported_on"] >= latest[k]["reported_on"] else latest[k]
    rows = [{"segment_id": s["id"], "start": s["segment_start_ms"], "end": s["segment_end_ms"],
             "reference": f"{_timestamp(s['segment_start_ms'])}–{_timestamp(s['segment_end_ms'])}",
             "playbacks_at_start": s["playbacks_at_start"], "cta_clicks": s["cta_clicks"],
             "cta_per_100": round(100 * s["cta_clicks"] / s["playbacks_at_start"], 2) if s["playbacks_at_start"] else None}
            for s in latest.values()]
    return sorted(rows, key=lambda r: (r["start"] == 0, -(r["cta_per_100"] or 0)))


def _iso(label, text):
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be an ISO date YYYY-MM-DD, got {text!r}") from None


def test_feasibility(spec, available_usd, deadline=None):
    """Result date = start + ceil(units / daily_capacity) delivery days + review_days (day zero is the start date).

    arms is a whole number of at least 1; media_per_arm_usd, setup_fee_usd and review_days default to 0. daily_capacity needs units_needed_per_arm.
    Without start_date the date fields are omitted; with units_available_per_arm, fits_capacity says whether the arm can supply the units.
    """
    arms = spec.get("arms")
    if not isinstance(arms, int) or arms < 1:
        raise ValueError(f"arms must be a whole number of at least 1, got {arms!r}")
    cost = arms * _q(spec.get("media_per_arm_usd") or 0) + _q(spec.get("setup_fee_usd") or 0)
    units, capacity = spec.get("units_needed_per_arm"), spec.get("daily_capacity")
    if (capacity or 0) < 0 or (units or 0) < 0:
        raise ValueError("daily_capacity and units_needed_per_arm must be >= 0")
    if capacity and units is None:
        raise ValueError("units_needed_per_arm is required when daily_capacity is given")
    delivery_days = math.ceil(units / capacity) if capacity else 0
    review_days = spec.get("review_days") or 0
    out = {"estimated_cost_usd": _num(_usd(cost)), "available_for_test_usd": _num(_usd(available_usd)),
           "fits_budget": cost <= _q(available_usd), "days": {"delivery": delivery_days, "review": review_days}}
    if spec.get("units_available_per_arm") is not None and units is not None:
        out["fits_capacity"] = units <= spec["units_available_per_arm"]
    if spec.get("start_date"):
        result = _iso("start_date", spec["start_date"]) + timedelta(days=delivery_days + review_days)
        out["result_date"] = result.isoformat()
        if deadline:
            out["fits_deadline"] = result <= _iso("deadline", deadline)
    return out
