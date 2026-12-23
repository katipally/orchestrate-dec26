"""Tool-use agent. The model reads the request and writes constraints and prose.
metrics.compute_case does all arithmetic, so no amount or metric in the output comes from the model.
"""
import json
import math
import os
import re
from functools import cached_property
from pathlib import Path

from . import data, llm, media, metrics, output

SYSTEM = (Path(__file__).parent / "prompts" / "system.md").read_text(encoding="utf-8")


def _env(name, default):
    return int(os.environ.get(name) or default)


MAX_TURNS = _env("MAX_TURNS", 8)
MAX_TOKENS = _env("MAX_TOKENS", 6000)
MAX_RATIONALE = _env("MAX_RATIONALE", 800)
RATIONALE_TARGET = _env("RATIONALE_TARGET", 650)
SMALL_INT = _env("SMALL_INT", 10)
FIRST_MSG_MAX_CHARS = _env("FIRST_MSG_MAX_CHARS", 24000)
ESCALATION_MODEL = os.environ.get("ESCALATION_MODEL", "claude-sonnet-5-5")
MAX_ROWS = 80
THINKING = None if os.environ.get("AGENT_THINKING") == "0" else {"type": "adaptive"}
RECORDS = {"limits": "limits", "ab_tests": "ab_tests", "segments": "video_segments", "ads": "ads", "scopes": "scopes",
           "deliveries": "deliveries", "outcomes": "outcomes", "secondary": "secondary"}
TOKEN = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d{1,3}(?:,\d{2})+,\d{3}|\d+)(?:\.\d+)?")
INTERNAL = {"delivery_id", "delivery_ids", "outcome_report_id", "secondary_report_id"}
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
SOURCE_ID = re.compile(r"\b[a-z]+(?:[-_][a-z]+)*_\d+\b")
TIMESTAMP = re.compile(r"(?<!\d)(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d+))?(?!\d)")


def _obj(**props):
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


def _list(item):
    return {"type": "array", "items": item}


def _choice(*values):
    return {"type": "string", "enum": list(values)}


STR, NUM, INT = {"type": "string"}, {"type": "number"}, {"type": "integer"}
UNSET = "Use 0 or an empty string for a value that does not apply."
OMIT = "Omit a constraint that does not apply. A 0 is a real value."
PAIR = {"ad_variant_id": STR, "scope_id": STR}
PROJECTION_MODES = ("max_outcomes", "net_value")


def _note(schema, text):
    return {**schema, "description": text}


CONSTRAINTS = _obj(
    exclude=_note(_list(_obj(ad_variant_id=STR, scope_id=STR, reason=STR, source_id=STR)),
                  "Pairs the request or a limit reason removes from funding."),
    cap_overrides=_note(_list(_obj(ad_variant_id=STR, scope_id=STR, max_usd=NUM, source_id=STR)),
                        "A tighter cap for a pair or scope (empty ad_variant_id for a scope). It only lowers a record cap, never raises it."),
    extra_limits=_note(_list(_obj(metric=STR, operator=_choice("<=", ">="), limit_pct=NUM)),
                       "A second guardrail the request states with its number."),
    min_confirmed_outcomes=_note(INT, "Fund only pairs with at least this many confirmed outcomes."),
    indivisible_blocks=_note(_list(_obj(ad_variant_id=STR, scope_id=STR, block_usd=NUM)),
                             "Whole-block purchases: the pair gets the full block or nothing."),
    outcome_value_usd=_note(NUM, "Value of one outcome when the request overrides the request column (0 is a real value)."),
    incentive_cost_usd=_note(NUM, "Cost per outcome when the request overrides the request column (0 is a real value)."),
    contribution_per_outcome_usd=_note(NUM, "Gross contribution per outcome BEFORE the incentive (the code subtracts incentive_cost_usd), used instead of the value column."),
    ranking=_choice("default", "cost_per_outcome", "max_confirmed_outcomes", "net_value_per_dollar", "net_value_total"),
    hold_all=_note({"type": "boolean"}, "True only when the question or the evidence says to fund nothing."),
    null_scope_cap=_choice("budget", "unfundable"),
    shared_caps=_note(_list(_obj(ad_variant_ids=_list(STR), max_usd=NUM, source_id=STR)),
                      "One spend cap shared by several ads (use the latest amount effective on or before as_of)."),
    contribution_by_ad=_note({"type": "object", "additionalProperties": NUM},
                             "Gross contribution per qualifying outcome BEFORE the incentive (the code subtracts incentive_cost_usd), as {ad_id: usd}, when it differs per ad."),
    projection=_note(
        {"type": "object", "properties": {
            "mode": _choice(*PROJECTION_MODES),
            "blocks": _list({"type": "object", "properties": {**PAIR, "price_usd": NUM, "source_id": STR},
                             "required": ["ad_variant_id", "scope_id", "source_id"]}),
            }, "required": ["mode", "blocks"]},
        "Block or reservation projections from the question: fund the one best block by projected outcomes or net value. "
        "price_usd only when the block price differs from the cap."),
    worst_case_secondary=_note(_list(_obj(ad_variant_id=STR, scope_id=STR, numerator=INT, denominator=INT, source_id=STR)),
                               "A worst case the question states for a pending secondary rate, as a count over a denominator."),
    booking_options=_note(
        _list({"type": "object", "properties": {
            "option_id": STR, "projected_outcomes": _note(NUM, "Only with quoted true: the projected count the question states for this option. Otherwise omit it."),
            "quoted": _note({"type": "boolean"}, "True only when the question states fixed projected counts that cannot be prorated. Otherwise omit."),
            "secondary_numerator": INT, "secondary_denominator": INT, "source_id": STR,
            "leg_limit_pct": _note(NUM, "A per-market limit each leg must meet. Omit when the question gives none."),
            "legs": _list({"type": "object", "properties": {**PAIR, "usd": NUM, "secondary_numerator": INT, "secondary_denominator": INT},
                           "required": ["ad_variant_id", "scope_id", "usd"]})},
            "required": ["option_id", "legs", "secondary_numerator", "secondary_denominator", "source_id"]}),
        "Fixed booking options the question lists: choose among them by their projected outcomes and secondary rate. "
        "The code projects outcomes from each leg's delivery history, so omit projected_outcomes unless the question states fixed counts (quoted true). "
        "leg_limit_pct requires secondary_numerator and secondary_denominator on every leg."),
) | {"required": []}
TEST_SPEC = _obj(arms=INT, media_per_arm_usd=NUM, setup_fee_usd=NUM, units_needed_per_arm=INT, units_available_per_arm=INT,
                 daily_capacity=INT, review_days=INT, start_date=STR, deadline=STR)
TOOLS = [
    {"name": "get_records", "strict": True,
     "description": "Fetch the records visible at as_of. Rows include ad_limits.reason and A/B changed_element and held_fixed text. Pass ids to select rows, or an empty list for all rows.",
     "input_schema": _obj(kind={"type": "string", "enum": list(RECORDS)}, ids=_list(STR))},
    {"name": "inspect_creative", "strict": True,
     "description": "Copy, CTA, and a structured description of the image or video (OCR lines with region, prices, places, timeline with timestamps).",
     "input_schema": _obj(ad_id=STR)},
    {"name": "simulate_plan",
     "description": "Run the verified allocator with these constraints. Returns allocations, unallocated budget, per-pair metrics, caps, and notes. " + OMIT,
     "input_schema": _obj(constraints=CONSTRAINTS)},
    {"name": "check_test", "strict": True,
     "description": "Price and time a proposed test from the request terms. A fixed-price slot is media_per_arm_usd 0 plus setup_fee_usd. "
                    "The available budget is the budget minus the latest simulated allocation. " + UNSET,
     "input_schema": _obj(spec=TEST_SPEC)},
    {"name": "analyze_comparison", "strict": True,
     "description": "Per-arm spend, outcomes, primary and secondary metrics for a completed A/B comparison.",
     "input_schema": _obj(comparison_id=STR)},
    {"name": "submit_plan", "strict": True, "cache_control": {"type": "ephemeral"},
     "description": "Final answer. Call once. The plan is your last simulate_plan call. The code rebuilds all amounts and metrics from it. "
                    "test_spec arms 0 means no priced test. " + UNSET,
     "input_schema": _obj(
         comparisons_analyzed=_list(_obj(comparison_id=STR, varied=_list(STR), held_fixed=_list(STR), finding=STR))
         | {"description": "One item per completed comparison the request or decision uses. Empty if none."},
         comparisons_proposed=_list(_obj(arms=_list(STR), varied=_list(STR), held_fixed=_list(STR), decision_rule=STR,
                                         test_spec=TEST_SPEC))
         | {"description": "One item for each test, follow-up, or sketch the request asks for, even when the request gives no prices. Empty when the request does not ask for a test."},
         creative_recommendations=_list(_obj(ad_variant_id=STR, element=STR, proposed_change=STR,
                                             reference=STR, reason=STR, source_id=STR))
         | {"description": "Only when the request asks for an edit, test, brief, or creative change. Empty otherwise."},
         evidence_ids=_list(STR),
         rationale=STR)},
]


def _dump(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _numbers(value):
    """Every number in a JSON value, including numbers written inside strings."""
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        yield float(value)
    elif isinstance(value, str):
        yield from (float(t.replace(",", "")) for t in TOKEN.findall(value))
    elif isinstance(value, dict):
        for item in value.values():
            yield from _numbers(item)
    elif isinstance(value, list):
        for item in value:
            yield from _numbers(item)


def _ungrounded(text, seen, headline):
    """Numbers in text that are not in seen and not one sum, difference, product or ratio of two headline numbers.

    Deriving from all of seen would match almost any number, so derivation is limited to the few headline numbers. O(tokens + len(headline)^2).
    """
    known = {round(x, k) for x in seen for k in (0, 1, 2)}
    derived = {round(f, 2) for a in headline for b in headline for f in (a + b, a - b, a * b, a / b if b else a)}
    found = []
    for token in TOKEN.findall(DATE.sub("", SOURCE_ID.sub("", text))):
        t = float(token.replace(",", ""))
        if not (t <= SMALL_INT and t.is_integer() or t in known or t in derived):
            found.append(token)
    return found


def _rates(entries):
    """Percentages a rationale may quote: each entry's secondary rate, one more or one fewer on the numerator, and outcomes per $100."""
    for e in entries:
        s = e["secondary"]
        if s["denominator"]:
            yield from (100 * (s["numerator"] + d) / s["denominator"] for d in (-1, 0, 1))
        if e["spend_usd"] and e["qualifying_outcomes"] is not None:
            yield 100 * e["qualifying_outcomes"] / e["spend_usd"]


def _usd(value):
    return f"${value:,.2f}".replace(".00", "")


def _clock(ms):
    return f"{ms // 60000:02d}:{ms // 1000 % 60:02d}"


def _fit(items, chars):
    """The longest prefix of items whose JSON fits in chars, and how many items were left out. O(n)."""
    used, kept = 2, 0
    for item in items:
        used += len(_dump(item)) + 1
        if used > chars:
            break
        kept += 1
    return items[:kept], len(items) - kept


def _states_shared_cap(question, ad_ids):
    """The question names a shared cap, or a cap that covers two or more ads."""
    return bool(re.search(r"shared cap", question, re.I)
                or any(len(ad_ids & set(re.findall(r"\w+", clause))) >= 2 for clause in re.findall(r"covers\b[^.]*", question, re.I)))


class _Session:
    def __init__(self, case_id):
        self.id = case_id
        self.pack = data.evidence_pack(case_id)
        self.case = self.pack["case"]
        self.budget = self.case["budget_usd"]
        self.records = {r["id"]: r for kind in RECORDS.values() for r in self.pack[kind]}
        self.fetched = set()
        self.analyses, self.played = {}, {}
        self.seen = set(_numbers([self.case, self.pack["brief"], [s.get("age_band") for s in self.pack["scopes"]]]))
        self.headline = set(_numbers(self.case))
        self.baseline = metrics.compute_case(case_id)
        self.last, self.constraints = self.baseline, {}
        self.shared_cap_stated = _states_shared_cap(self.case.get("question", ""), {r["id"] for r in self.pack["ads"]})
        self.seen.update(_rates(self.baseline["entries"]))
        self.seen.update(_numbers(self._view(self.baseline)))

    def context_ids(self):
        """Every id the first message and the baseline plan carry, so the trace shows where each source id came from."""
        return list(dict.fromkeys([self.id, *(i for ids in self.context[1].values() if isinstance(ids, list) for i in ids), *self.baseline["used_source_ids"]]))

    def _visible(self):
        ids = {kind: [r["id"] for r in self.pack[key]] for kind, key in RECORDS.items() if kind != "scopes"}
        ids["scopes"] = [r["id"] for r in self.pack["scopes"] if r.get("eligible")]
        return ids

    def where(self, scope_id):
        scope = self.records.get(scope_id, {})
        return scope.get("region") or scope.get("country") or scope_id

    @cached_property
    def context(self):
        """(baseline view, visible ids) sized to FIRST_MSG_MAX_CHARS: pairs in baseline ranking order first, then counts of what was left out."""
        view, ids = self._view(self.baseline), self._visible()
        rank = {(a["ad_variant_id"], a["scope"]["scope_id"]): i for i, a in enumerate(self.baseline["allocations"])}
        ranked = sorted(view["entries"], key=lambda e: rank.get((e["ad_variant_id"], e["scope"]["scope_id"]), len(rank)))
        room = FIRST_MSG_MAX_CHARS - len(self.pack["brief"]) - len(_dump(self.case)) - len(_dump({**view, "entries": []}))
        view["entries"], skipped = _fit(ranked, room // 2)
        if skipped:
            view["more_pairs"] = f"{skipped} more pairs available via get_records"
        left = {}
        for kind, rows in ids.items():
            ids[kind], n = _fit(rows, (room - room // 2) // len(ids))
            if n:
                left[kind] = n
        if left:
            ids["more_via_get_records"] = left
        return view, ids

    def first_message(self):
        view, ids = self.context
        return [
            {"type": "text", "text": f"Campaign brief:\n{self.pack['brief']}", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": f"Request:\n{_dump(self.case)}"},
            {"type": "text", "text": f"Baseline plan from the allocator with no question-specific constraints (funded_usd is the booked amount per pair):\n{_dump(view)}"
                                     f"\nEvidence ids visible at as_of (eligible scopes only):\n{_dump(ids)}"},
        ]

    @staticmethod
    def _view(result):
        funded = {(a["ad_variant_id"], a["scope"]["scope_id"]): a["allocation_usd"] for a in result["allocations"]}
        entries = [{**{k: v for k, v in e.items() if k not in ("delivery_id", "outcome_report_id", "secondary_report_id")},
                    "funded_usd": funded.get((e["ad_variant_id"], e["scope"]["scope_id"]), 0)} for e in result["entries"]]
        return {"entries": entries, **{k: result[k] for k in ("unallocated_budget_usd", "caps", "notes", "extra_checks", "sensitivity") if k in result}}

    def dispatch(self, name, args):
        """Returns (result, ids returned). Raises ValueError for bad input."""
        result, ids = getattr(self, f"_{name}")(**args)
        self.seen.update(_numbers(result))
        if name == "check_test":
            self.headline.update(_numbers([args, result]))
        return result, ids

    def _get_records(self, kind, ids):
        rows = self.pack[RECORDS[kind]]
        wanted = set(ids)
        if wanted:
            rows = [r for r in rows if r["id"] in wanted]
        shown = rows[:MAX_ROWS]
        found = [r["id"] for r in shown]
        self.fetched.update(found)
        out = {"count": len(rows), "rows": shown}
        if len(rows) > MAX_ROWS:
            out["truncated"] = "pass ids to read the rest"
        if missing := sorted(wanted - {r["id"] for r in rows}):
            out["unknown_ids"] = missing
        return out, found

    def _inspect_creative(self, ad_id):
        if ad_id not in self.records or "copy" not in self.records[ad_id]:
            raise ValueError(f"unknown ad_id {ad_id}")
        facts = media.media_facts_for_ad(ad_id)
        self.fetched.add(ad_id)
        if segments := self.played_segments(ad_id):
            facts["played_segments"] = [{k: s[k] for k in ("segment_id", "reference", "playbacks_at_start", "cta_clicks", "cta_per_100")} for s in segments]
        return facts, [ad_id]

    def played_segments(self, ad_id):
        """Segments that delivered this ad and were reported by as_of. One segment_stats query per delivery, cached per ad."""
        if ad_id not in self.played:
            self.played[ad_id] = [s for d in self.pack["deliveries"] if d["ad_id"] == ad_id
                                  for s in metrics.segment_stats(d["id"], self.case["as_of"])]
        return self.played[ad_id]

    def _check_constraints(self, c):
        projection = c.get("projection", {})
        pairs = [x for part in ("exclude", "cap_overrides", "indivisible_blocks", "worst_case_secondary") for x in c.get(part, [])]
        pairs += projection.get("blocks", []) + [leg for o in c.get("booking_options", []) for leg in o.get("legs", [])]
        ids = {x[key] for x in pairs for key in ("ad_variant_id", "scope_id") if x.get(key)}
        ids |= {i for s in c.get("shared_caps", []) for i in s.get("ad_variant_ids", [])} | set(c.get("contribution_by_ad", {}))
        if unknown := {i for i in ids if i not in self.records}:
            raise ValueError(f"unknown ids {sorted(unknown)}")
        names = {r["metric"] for r in self.pack["secondary"]}
        if bad := sorted({x["metric"] for x in c.get("extra_limits", [])} - names):
            raise ValueError(f"extra_limits metric {bad} is not visible for this case. Valid names: {sorted(names)}")
        if projection and projection.get("mode") not in PROJECTION_MODES:
            raise ValueError(f"projection mode must be one of {PROJECTION_MODES}")
        for part, fields in (("shared_caps", ("max_usd",)), ("worst_case_secondary", ("numerator", "denominator")),
                             ("booking_options", ("secondary_numerator", "secondary_denominator"))):
            for x in c.get(part, []):
                if part == "booking_options" and x.get("quoted") and not isinstance(x.get("projected_outcomes"), (int, float)):
                    raise ValueError("a quoted booking option needs projected_outcomes")
                if bad := [f for f in fields if not isinstance(x.get(f), (int, float)) or isinstance(x[f], bool) or x[f] < 0]:
                    raise ValueError(f"{part} needs non-negative numbers for {bad}")
                if x.get("denominator", x.get("secondary_denominator", 1)) <= 0:
                    raise ValueError(f"{part} needs a denominator above 0")
        if bad := [a for a, usd in c.get("contribution_by_ad", {}).items() if not isinstance(usd, (int, float))]:
            raise ValueError(f"contribution_by_ad needs a number for {bad}")
        if any(not o.get("legs") for o in c.get("booking_options", [])) or any(not s.get("ad_variant_ids") for s in c.get("shared_caps", [])):
            raise ValueError("booking_options need legs and shared_caps need ad_variant_ids")
        if any(not isinstance(l.get(f), int) for o in c.get("booking_options", []) if o.get("leg_limit_pct") is not None
               for l in o["legs"] for f in ("secondary_numerator", "secondary_denominator")):
            raise ValueError("booking_options with leg_limit_pct need secondary_numerator and secondary_denominator on every leg")

    @staticmethod
    def _clean(constraints):
        c = {k: v for k, v in constraints.items() if v is not None and v is not False and v not in ([], {}, "", "default")}
        if options := c.get("booking_options"):
            c["booking_options"] = [{k: v for k, v in o.items() if k not in ("leg_limit_pct", "quoted") or v} for o in options]
        if projection := c.pop("projection", None):
            if projection.get("blocks"):
                c["projection"] = {**projection, "blocks": [{k: v for k, v in b.items() if v not in (None, 0, "")} for b in projection["blocks"]]}
        return c

    def _simulate_plan(self, constraints):
        constraints = self._clean(constraints)
        self._check_constraints(constraints)
        self.constraints = constraints
        self.last = metrics.compute_case(self.id, constraints)
        self.fetched.update(self.last["used_source_ids"])
        self.seen.update(_rates(self.last["entries"]))
        return self._view(self.last), list(self.last["used_source_ids"])

    def _feasibility(self, spec, available):
        """test_feasibility needs a start date; without one only cost and budget are meaningful."""
        spec = {k: v for k, v in spec.items() if v not in (None, 0, "") or k == "media_per_arm_usd"}
        deadline = spec.pop("deadline", None)
        if "units_needed_per_arm" not in spec:
            spec.pop("units_available_per_arm", None)
        dated = "start_date" in spec and ("review_days" in spec or "daily_capacity" in spec)
        result = metrics.test_feasibility({"start_date": self.case["as_of"], **spec}, available, deadline)
        return result if dated else {k: result[k] for k in ("estimated_cost_usd", "available_for_test_usd", "fits_budget", "fits_capacity") if k in result}

    def _check_test(self, spec):
        allocated = sum(a["allocation_usd"] for a in self.last["allocations"])
        return self._feasibility(spec, self.budget - allocated), []

    def _analyze_comparison(self, comparison_id):
        if comparison_id not in {t["id"] for t in self.pack["ab_tests"]}:
            raise ValueError(f"unknown comparison_id {comparison_id}")
        analysis = self.analysis(comparison_id)
        return analysis, [comparison_id, *analysis["source_ids"]]

    def analysis(self, comparison_id):
        if comparison_id not in self.analyses:
            analysis = self.analyses[comparison_id] = metrics.analyze_ab(self.id, comparison_id)
            self.fetched.update([comparison_id, *analysis["source_ids"]])
            self.seen.update(_numbers(analysis))
        return self.analyses[comparison_id]

    def completed_tests(self):
        """Comparisons with two or more arms whose deliveries are all visible at as_of. The code always reports these."""
        visible = {d["id"] for d in self.pack["deliveries"]}
        return [t["id"] for t in self.pack["ab_tests"]
                if len(t["arms"]) >= 2 and all(i in visible for arm in t["arms"].values() for i in arm["deliveries"])]

    def finding(self, comparison_id, claimed):
        analysis = self.analyses[comparison_id]
        if claimed.strip() and not _ungrounded(claimed, self.seen, self.headline):
            return claimed
        verdicts = {True: "meets", False: "misses", None: "is not settled against"}
        return " ".join(
            f"{a['arm_id']} ({', '.join(a['delivery_ids'])}) spent {_usd(a['spend_usd'])} for {a['outcomes']} qualifying outcomes, "
            f"{a['primary']['name'].replace('_', ' ')} {_fmt(a['primary'])}. {a['secondary']['name'].replace('_', ' ').capitalize()} "
            f"{_fmt(a['secondary'])} {verdicts[a['meets_limit']]} the {a['secondary']['operator']} {a['secondary']['limit']}% limit."
            for a in analysis["arms"])

    def detail(self, source_id):
        r = self.records.get(source_id)
        if source_id == self.id:
            c = self.case
            return (f"{_usd(c['budget_usd'])} budget, objective {c['objective']}, {c['secondary_metric'].replace('_', ' ')} "
                    f"{c['secondary_operator']} {c['secondary_limit_pct']:g}%, evidence cutoff {c['as_of']}.")
        if r is None:
            return None
        if source_id.startswith("scope_"):
            cap = _usd(r["max_spend_usd"]) if "max_spend_usd" in r else "not stated"
            return f"{'Eligible' if r.get('eligible') else 'Ineligible'} placement in {self.where(source_id)}. Spend cap {cap}."
        if source_id.startswith("ad-limit_"):
            cap = f"Cap {_usd(r['max_spend_usd'])}" if "max_spend_usd" in r else f"Capacity {r['remaining_capacity']}"
            when = (f". Future window: effective {r['effective_on']}, not in force at as_of, not used." if r.get("future_window")
                    else f", effective {r['effective_on']}.")
            return f"{cap} for {r['ad_id']} in {self.where(r['scope_id'])}{when} {r['reason']}"
        if source_id.startswith("delivery_"):
            return (f"{r['ad_id']} ran in {self.where(r['scope_id'])} on {r['delivery_date']} and spent {_usd(r['spend_usd'])}, "
                    f"{r.get('impressions', 0):,} impressions, {r.get('clicks', 0):,} clicks.")
        if source_id.startswith(("outcome-report_", "secondary-report_")):
            d = self.records[r["delivery_id"]]
            who = f"{d['ad_id']} in {self.where(d['scope_id'])}"
            if source_id.startswith("outcome"):
                event = r["event"].replace("_", " ")
                return (f"{who} had {r['count']} qualifying outcomes ({event})." if "count" in r
                        else f"{who} qualifying outcomes ({event}) are pending. Expected {r.get('settles_on')}.")
            name = r["metric"].replace("_", " ").capitalize()
            return (f"{name} for {who} was {r['numerator']} of {r['denominator']} over {r['window_days']} days." if "numerator" in r
                    else f"{name} for {who} is pending. Expected {r.get('settles_on')}.")
        if source_id.startswith("ab-test_"):
            return "Completed comparison of " + ", ".join(self.pack_arms(source_id)) + "."
        if source_id.startswith("video-segment_"):
            return (f"{r['delivery_id']} segment {_clock(r['segment_start_ms'])}-{_clock(r['segment_end_ms'])} had "
                    f"{r['playbacks_at_start']} playbacks at start and {r.get('cta_clicks', 0)} CTA clicks.")
        if source_id.startswith("ad_"):
            return f"Creative of {source_id}: \"{(r.get('copy') or '')[:120]}\" with CTA {r.get('cta') or 'none'}."
        return None

    def pack_arms(self, comparison_id):
        return self.records[comparison_id]["arms"]

    def _gate(self, result, entries):
        """Hard problems: the allocation breaks a rule the code must guarantee."""
        problems = []
        meets = {(e["ad_variant_id"], e["scope"]["scope_id"]): e["secondary"]["meets_limit"] for e in entries}
        caps = {(c["ad_variant_id"], c["scope_id"]): c["effective_cap"] for c in result["caps"]}
        for a in result["allocations"]:
            pair = (a["ad_variant_id"], a["scope"]["scope_id"])
            if meets.get(pair) is not True:
                problems.append(f"{pair} is funded but its secondary check is {meets.get(pair)}")
            if caps.get(pair) is not None and a["allocation_usd"] > caps[pair]:
                problems.append(f"{pair} gets {a['allocation_usd']}, above its cap {caps[pair]}")
        total = sum(a["allocation_usd"] for a in result["allocations"]) + result["unallocated_budget_usd"]
        if abs(total - self.budget) > 0.005:
            problems.append(f"allocations plus unallocated equal {total}, budget is {self.budget}")
        return problems

    def _ad_of(self, rec):
        source = self.records.get(rec["source_id"], {})
        return rec["source_id"] if rec["source_id"].startswith("ad_") else self.records.get(source.get("delivery_id"), source).get("ad_id") or rec["ad_variant_id"]

    def _anchor(self, rec):
        """Source id for a creative reference, checked against the segments the ad actually played.

        A reference timestamp counts when both its exact time and its whole-second time lie inside played segments. One segment
        that holds them all is cited. Timestamps spread over several played segments cite the ad. None when a timestamp is unplayed.
        References without a timestamp, or ads with no segment data, keep their source.
        """
        times = [t for h, m, s, frac in TIMESTAMP.findall(rec["reference"])
                 for t in (lambda whole: (whole + int(frac.ljust(3, "0")[:3]), whole))(((int(h or 0) * 60 + int(m)) * 60 + int(s)) * 1000)]
        ad = self._ad_of(rec)
        segments = self.played_segments(ad) if ad else []
        if not times or not segments:
            return rec["source_id"]
        own_first = sorted(segments, key=lambda s: s["segment_id"] != rec["source_id"])
        if one := next((s["segment_id"] for s in own_first if all(s["start"] <= t <= s["end"] for t in times)), None):
            return one
        if all(any(s["start"] <= t <= s["end"] for s in segments) for t in times):
            return ad if rec["source_id"].startswith("video-segment_") else rec["source_id"]
        return None

    def build(self, plan):
        """Plan dict (None for the baseline) to (row, hard problems, soft problems). Soft problems drop an item."""
        result = self.last if plan else self.baseline
        entries = [{k: v for k, v in e.items() if k not in INTERNAL} for e in result["entries"]]
        hard, soft = self._gate(result, entries), []
        allowed = self.fetched | set(result["used_source_ids"])
        if plan and (invented := _ungrounded(plan["rationale"], self.seen, self.headline | set(_numbers([result["allocations"], result["unallocated_budget_usd"]])))):
            soft.append(f"the rationale has numbers that no tool or request returned: {invented}. Use only numbers from tool results or the request, or a sum, difference, product, or ratio of two of them")
        if plan:
            soft += [f"{e['ad_variant_id']} in {e['scope']['scope_id']} has no net value because no contribution reached it. "
                     "Pass contribution_by_ad for every ad in the question, keep every option, and simulate again"
                     for e in entries if e["qualifying_outcomes"] is not None and e["primary"]["value"] is None
                     and e["primary"]["status"] == "unavailable"]
        if plan and self.shared_cap_stated and not self.constraints.get("shared_caps"):
            soft.append("the question states a shared cap over several ads but the last simulate_plan has no shared_caps. "
                        "Add shared_caps with the latest amount effective on or before as_of and simulate again")
        available = self.budget - sum(a["allocation_usd"] for a in result["allocations"])
        comparisons, creative, claimed = [], [], []
        listed = {i["comparison_id"]: i for i in (plan or {}).get("comparisons_analyzed", [])}
        if unknown := sorted(listed.keys() - set(self.completed_tests())):
            soft.append(f"{unknown} are not completed comparisons of this case, so they were dropped")
        for cid in self.completed_tests():
            a, item = self.analysis(cid), listed.get(cid, {})
            comparisons.append({"status": "analyzed", "comparison_id": cid, "arms": [x["arm_id"] for x in a["arms"]],
                                "varied": item.get("varied") or _split(a["changed_element"]),
                                "held_fixed": item.get("held_fixed") or _split(a["held_fixed"]),
                                "finding": self.finding(cid, item.get("finding", ""))})
            claimed += [i for i in a["source_ids"] if not i.startswith("delivery_")]
        for item in (plan or {}).get("comparisons_proposed", []):
            entry = {"status": "proposed", "comparison_id": None, **{k: v for k, v in item.items() if k != "test_spec"}}
            if item["test_spec"]["arms"] and (item["test_spec"]["media_per_arm_usd"] or item["test_spec"]["setup_fee_usd"]):
                entry.update(self._feasibility(item["test_spec"], available))
            comparisons.append(entry)
        for rec in (plan or {}).get("creative_recommendations", []):
            if rec["source_id"] not in allowed:
                soft.append(f"creative recommendation cites {rec['source_id']}, which you did not open. Call inspect_creative or get_records first")
            elif (source_id := self._anchor(rec)) is None:
                windows = ", ".join(f"{s['segment_id']} {s['reference']}" for s in self.played_segments(self._ad_of(rec)))
                soft.append(f"creative reference {rec['reference']} lies outside the segments {self._ad_of(rec)} played ({windows}). "
                            "Use whole-second timestamps inside one window: start rounded up, end rounded down")
            else:
                creative.append({**rec, "source_id": source_id, "ad_variant_id": rec["ad_variant_id"] or None})
        if (plan or {}).get("comparisons_proposed") and not creative:
            soft.append("a proposed test needs at least one creative recommendation on the element it varies. Call inspect_creative, "
                        "then give the element, a reference cue from the tool result, and the proposed change")
        if len((plan or {}).get("rationale", "")) > MAX_RATIONALE:
            soft.append(f"the rationale is over {MAX_RATIONALE} characters. Rewrite it in 2 to 4 sentences, 350 to {RATIONALE_TARGET} characters")
        claimed += [rec["source_id"] for rec in creative]
        shown = allowed | set(self.context_ids())
        for source_id in (plan or {}).get("evidence_ids", []):
            if source_id in shown:
                claimed.append(source_id)
            elif self.detail(source_id):
                soft.append(f"evidence id {source_id} was not opened")
        scopes = [r["id"] for r in self.pack["scopes"] if r.get("eligible")]
        auto = [i for i in result["used_source_ids"] if not i.startswith("delivery_")]
        refs = [{"source_id": i, "detail": d} for i in dict.fromkeys([self.id, *scopes, *auto, *claimed]) if (d := self.detail(i))]
        allocations = [{**a, "allocation_usd": _whole(a["allocation_usd"])} for a in result["allocations"]]
        row = {"case_id": self.id, "allocations_json": allocations, "unallocated_budget_usd": result["unallocated_budget_usd"],
               "decision_metrics_json": entries, "creative_recommendations_json": creative, "comparisons_json": comparisons,
               "evidence_refs_json": refs, "rationale": (plan or {}).get("rationale", "").strip()}
        if plan:
            hard += output.validate_row(output.serialize_row(row))
        return row, hard, soft


def _whole(value):
    return int(value) if float(value).is_integer() else value


def _split(text):
    return [part.strip() for part in text.split("|") if part.strip()]


def _fmt(metric):
    value = metric["value"]
    if value is None:
        return metric["status"]
    return {"USD": _usd(value), "percent": f"{value:g}%"}.get(metric["unit"], f"{value:g}")


def _tool_result(session, block):
    try:
        result, ids = session.dispatch(block.name, block.input)
        shown = {"result": result} if block.name in ("simulate_plan", "check_test", "analyze_comparison") else {}
        llm.trace(session.id, "tool_call", name=block.name, input=block.input, ids=ids, **shown)
        return {"type": "tool_result", "tool_use_id": block.id, "content": _dump(result)}
    except Exception as error:
        llm.trace(session.id, "tool_call", name=block.name, input=block.input, error=f"{type(error).__name__}: {error}")
        return {"type": "tool_result", "tool_use_id": block.id, "content": f"{type(error).__name__}: {error}", "is_error": True}


def _run(case_id, model, thinking):
    """One agent loop. Returns (session, result or None, error). The result is None when the hard checks never pass."""
    session = _Session(case_id)
    llm.trace(case_id, "context", ids=session.context_ids())
    messages = [{"role": "user", "content": session.first_message()}]
    repaired, error = False, None
    for turn in range(1, MAX_TURNS + 1):
        response = llm.call(messages, model=model, purpose="agent", case_id=case_id, system=SYSTEM,
                            tools=TOOLS, max_tokens=MAX_TOKENS, thinking=thinking)
        messages.append({"role": "assistant", "content": [b.model_dump(mode="json", exclude_none=True) for b in response.content]})
        calls = [b for b in response.content if b.type == "tool_use"]
        results = []
        for block in calls:
            if block.name != "submit_plan":
                results.append(_tool_result(session, block))
                continue
            try:
                row, hard, soft = session.build(block.input)
            except Exception as exc:
                row, hard, soft = None, [f"{type(exc).__name__}: {exc}"], []
            if (hard or soft) and not repaired:
                repaired = True
                llm.trace(case_id, "repair", problems=hard + soft)
                results.append({"type": "tool_result", "tool_use_id": block.id, "is_error": True,
                                "content": "Plan rejected. Fix these and call submit_plan again: " + "; ".join(hard + soft)})
            elif not hard:
                llm.trace(case_id, "final_output", row=row, turns=turn, dropped=soft, model=model)
                return session, {"row": row, "turns": turn, "model": model}, None
            else:
                error = "; ".join(hard)
        if error:
            break
        left = MAX_TURNS - turn
        if not calls:
            results.append({"type": "text", "text": "Call submit_plan now."})
        elif left <= 1:
            results.append({"type": "text", "text": f"{left} turn left. Call submit_plan now."})
        messages.append({"role": "user", "content": results})
    return session, None, error or "no valid submit_plan within the turn limit"


def hold_row(case_id, reason):
    """A valid row that funds nothing, for a case that could not be planned. Never raises."""
    try:
        budget = float(data.get_case(case_id)["budget_usd"])
        budget = _whole(budget) if math.isfinite(budget) and budget >= 0 else 0
    except Exception:
        budget = 0
    try:
        entries = [{k: v for k, v in e.items() if k not in INTERNAL} for e in metrics.compute_case(case_id, {"hold_all": True})["entries"]]
    except Exception:
        entries = []
    return {"case_id": case_id, "allocations_json": [], "unallocated_budget_usd": budget, "decision_metrics_json": entries,
            "creative_recommendations_json": [], "comparisons_json": [],
            "evidence_refs_json": [{"source_id": case_id, "detail": "No plan was produced for this request, so no budget is committed."}],
            "rationale": f"Not planned: {str(reason).strip().rstrip('.')}. Budget held unallocated."}


def run_case(case_id):
    """Returns {"row", "turns", "fallback", "model", "escalations"}.

    Ladder: the agent model, then one rerun on ESCALATION_MODEL when the hard checks fail, then the baseline plan.
    """
    session, result, error = _run(case_id, llm.AGENT_MODEL, THINKING)
    escalations = 0
    if result is None:
        escalations = 1
        llm.trace(case_id, "escalation", error=error, from_model=llm.AGENT_MODEL, to_model=ESCALATION_MODEL)
        session, result, error = _run(case_id, ESCALATION_MODEL, None)
    if result:
        return {**result, "fallback": False, "escalations": escalations}
    row, _, _ = session.build(None)
    row["rationale"] = (f"Hold at the baseline plan. The agent plan failed its checks ({error}). "
                        "Review the request before booking.")
    llm.trace(case_id, "fallback", error=error, row=row)
    return {"row": row, "turns": MAX_TURNS, "fallback": True, "model": None, "escalations": escalations}
