import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import warnings
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import anthropic
from dotenv import load_dotenv

CODE_DIR = Path(__file__).resolve().parents[1]
load_dotenv(CODE_DIR.parent / ".env")

AGENT_MODEL = os.environ.get("AGENT_MODEL", "claude-haiku-5-5")
VISION_MODEL = os.environ.get("VISION_MODEL", "claude-sonnet-5-5")
JUDGE_MODEL = os.environ.get("JUDGE_MODEL", "claude-sonnet-5-5")


def _prices():
    """USD per million tokens, matched by substring of the model id. PRICES_JSON is a file path or inline JSON."""
    raw = (os.environ.get("PRICES_JSON") or "").strip()
    if not raw:
        return {
            "haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
            "sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10},
        }
    return json.loads(raw if raw.startswith("{") else Path(raw).read_text(encoding="utf-8"))


PRICES = _prices()
# Thinking config by model family (substring of the model id); other models get DEFAULT_THINKING.
THINKING = json.loads(os.environ.get("THINKING_JSON") or '{"haiku": {"type": "disabled"}}')
DEFAULT_THINKING = {"type": "between_tools"}
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
API_TIMEOUT_S = float(os.environ.get("API_TIMEOUT_S") or 120)
MAX_ATTEMPTS = int(os.environ.get("MAX_ATTEMPTS") or 5)
MAX_BACKOFF_S = float(os.environ.get("MAX_BACKOFF_S") or 60)
BREAKER_N = int(os.environ.get("BREAKER_N") or 8)
RETRY_STATUS = {408, 409, 429}

RUN_ID = os.environ.get("RUN_ID") or datetime.now().strftime("%Y%m%d-%H%M%S")
RUNS_DIR = Path(os.environ.get("RUNS_DIR") or CODE_DIR / "runs")
RUN_DIR = RUNS_DIR / RUN_ID
CACHE_DIR = Path(os.environ.get("CACHE_DIR") or CODE_DIR / "cache")

client = anthropic.Anthropic(max_retries=0, timeout=anthropic.Timeout(API_TIMEOUT_S, connect=5))
_write_lock = threading.Lock()
_state = threading.Lock()
_failures = 0
ABORT = None  # reason string once the run cannot continue: bad credentials or an open circuit breaker


class RunAborted(RuntimeError):
    pass


def _abort(reason):
    global ABORT
    with _state:
        first = ABORT is None
        if first:
            ABORT = reason
    if first:
        print(f"aborting run: {reason}", file=sys.stderr, flush=True)


def _track(connection_failed):
    """Circuit breaker over consecutive connection or timeout failures across all threads."""
    global _failures
    with _state:
        _failures = _failures + 1 if connection_failed else 0
        tripped = _failures >= BREAKER_N
    if tripped:
        _abort(f"circuit open after {BREAKER_N} consecutive connection failures")


def _delay(attempt, error):
    """Retry-After when the server sent a number of seconds, else exponential backoff with jitter; capped."""
    try:
        wait = float(error.response.headers["retry-after"])
    except (AttributeError, KeyError, ValueError):
        wait = 2 ** attempt + random.random()
    return min(wait, MAX_BACKOFF_S)


_key_locks, _key_guard = {}, threading.Lock()


def write_atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def disk_cached(path, produce, *, model, purpose, case_id):
    """Text stored at path, or produce()d and saved. One producer per path across threads."""
    with _key_guard:
        lock = _key_locks.setdefault(path, threading.Lock())
    with lock:
        if path.exists():
            _record_usage(model, purpose, case_id, {}, kind="cache_hit")
            return path.read_text(encoding="utf-8")
        text = produce()
        write_atomic(path, text)
        return text


def _append_jsonl(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with _write_lock, path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def trace_path(case_id):
    return RUN_DIR / "traces" / (re.sub(r"[^\w.-]", "_", case_id) + ".jsonl")


def trace(case_id, event, **data):
    """Append one event (model_call, tool_call, final_output, ...) to the case trace."""
    _append_jsonl(trace_path(case_id), {"ts": time.time(), "event": event, **data})


def _cost_usd(model, usage):
    """None (with a one-time warning) when the model has no price."""
    price = next((price for key, price in PRICES.items() if key in model), None)
    if price is None:
        warnings.warn(f"no price for model {model}; cost_usd is null (set PRICES_JSON)")
        return None
    return sum(usage[field] * price[rate] for field, rate in zip(
        TOKEN_FIELDS, ("input", "output", "cache_write", "cache_read"))) / 1e6


def _record_usage(model, purpose, case_id, usage, kind="call"):
    usage = {field: usage.get(field) or 0 for field in TOKEN_FIELDS}
    _append_jsonl(RUN_DIR / "usage.jsonl", {
        "kind": kind, "model": model, "purpose": purpose, "case_id": case_id,
        **usage, "cost_usd": _cost_usd(model, usage)})


def _thinking_for(model):
    return next((config for family, config in THINKING.items() if family in model), DEFAULT_THINKING)


def call(messages, *, model, purpose, case_id, system=None, tools=None, max_tokens,
         thinking=None, output_config=None, cache=True):
    params = {"model": model, "messages": messages, "max_tokens": max_tokens,
              "thinking": thinking or _thinking_for(model)}
    if cache:
        params["cache_control"] = {"type": "ephemeral"}
    for name, value in (("system", system), ("tools", tools), ("output_config", output_config)):
        if value is not None:
            params[name] = value
    for attempt in range(MAX_ATTEMPTS):
        if ABORT:
            raise RunAborted(ABORT)
        try:
            response = client.messages.create(**params)
            _track(False)
            break
        except (anthropic.APIConnectionError, anthropic.APIStatusError) as error:
            status = getattr(error, "status_code", None)  # None: no HTTP response (connection or timeout)
            _track(status is None)
            if status in (401, 403):
                _abort(f"{type(error).__name__}: check the API key")
                raise
            if (status is not None and status < 500 and status not in RETRY_STATUS) or attempt == MAX_ATTEMPTS - 1 or ABORT:
                raise
            time.sleep(_delay(attempt, error))
    usage = response.usage.model_dump()
    _record_usage(model, purpose, case_id, usage)
    if case_id:
        trace(case_id, "model_call", model=model, purpose=purpose, stop_reason=response.stop_reason,
              usage={field: usage.get(field) for field in TOKEN_FIELDS},
              content=[block.model_dump(mode="json") for block in response.content])
    return response


def response_text(response):
    return "".join(block.text for block in response.content if block.type == "text")


def cached_text_call(messages, *, model, purpose, case_id, **kwargs):
    """Deterministic calls (vision, judge): returns response text, served from disk when seen before."""
    payload = json.dumps([model, messages, kwargs], sort_keys=True, ensure_ascii=False, default=str)
    return disk_cached(
        CACHE_DIR / f"{hashlib.sha256(payload.encode()).hexdigest()}.txt",
        lambda: response_text(call(messages, model=model, purpose=purpose, case_id=case_id, **kwargs)),
        model=model, purpose=purpose, case_id=case_id)


def _usage_section(rows, requests, level):
    calls = [row for row in rows if row["kind"] == "call"]
    per_model = defaultdict(lambda: defaultdict(float))
    for row in calls:
        for field in ("calls", *TOKEN_FIELDS, "cost_usd"):
            per_model[row["model"]][field] += 1 if field == "calls" else row[field] or 0
    def total(field):
        return sum(stats[field] for stats in per_model.values())
    def all_tokens(stats):
        return sum(stats[field] for field in TOKEN_FIELDS)
    grand_tokens, grand_cost = sum(all_tokens(s) for s in per_model.values()), total("cost_usd")
    vision = [row for row in rows if row["kind"] != "call" and row["purpose"] == "vision"]
    counted = [row for row in vision if any(row[field] for field in TOKEN_FIELDS)]
    reused = f"${sum(_cost_usd(row['model'], row) or 0 for row in counted):.4f} at current prices" if counted else "cost not recorded (the cache keeps no token counts)"
    lines = [
        f"{level} Totals", "",
        "| Metric | Value |", "| --- | --- |",
        f"| Requests (cases) | {requests} |",
        f"| Live model calls (billed) | {len(calls)} |",
        f"| Disk cache hits (reused; $0 here, paid in the run that made them) | {len(rows) - len(calls)} |",
        *([f"| Vision (reused from cache; paid in the run that made them) | {len(vision)} calls, {reused} |"] if vision else []),
        f"| Input tokens | {total('input_tokens'):,.0f} |",
        f"| Output tokens | {total('output_tokens'):,.0f} |",
        f"| Cache write tokens | {total('cache_creation_input_tokens'):,.0f} |",
        f"| Cache read tokens | {total('cache_read_input_tokens'):,.0f} |",
        f"| Total tokens | {grand_tokens:,.0f} |",
        f"| Average tokens per request | {grand_tokens / requests:,.0f} |",
        f"| Estimated total cost | ${grand_cost:.4f} |",
        f"| Estimated cost per request | ${grand_cost / requests:.4f} |", "",
        f"{level} Per model", "",
        "| Model | Calls | Input | Output | Cache write | Cache read | Total tokens | Cost |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    lines += [
        f"| `{model}` | {s['calls']:.0f} | {s['input_tokens']:,.0f} | {s['output_tokens']:,.0f} | "
        f"{s['cache_creation_input_tokens']:,.0f} | {s['cache_read_input_tokens']:,.0f} | {all_tokens(s):,.0f} | ${s['cost_usd']:.4f} |"
        for model, s in sorted(per_model.items())]
    return lines, sorted(per_model)


def write_usage_report(path, run_id=RUN_ID, request_count=None):
    """Rebuild the usage report from runs/<run_id>/usage.jsonl. Judge rows get their own section, and an Overall section sums both.
    request_count is the number of cases the agent run covered; it defaults to distinct case_ids of the non-judge rows."""
    usage = RUNS_DIR / run_id / "usage.jsonl"
    rows = [json.loads(line) for line in usage.read_text(encoding="utf-8").splitlines()] if usage.exists() else []
    judge = [row for row in rows if row["purpose"] == "judge"]
    agent = [row for row in rows if row["purpose"] != "judge"]
    requests = request_count or len({row["case_id"] for row in agent if row["case_id"]}) or 1
    models = sorted({row["model"] for row in rows if row["kind"] == "call"})
    lines = ["# Usage report", "", f"Run: `{run_id}`. Provider: Anthropic. Models: {', '.join(f'`{m}`' for m in models)}.", ""]
    if not judge:
        lines += _usage_section(agent, requests, "##")[0]
    else:
        lines += ["## Overall (agent run plus evaluator judge)", "", *_usage_section(rows, requests, "###")[0], "",
                  "## Agent run (purposes agent, vision)", "", *_usage_section(agent, requests, "###")[0], "",
                  "## Evaluator judge (purpose judge)", "",
                  *_usage_section(judge, len({row["case_id"] for row in judge}), "###")[0]]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
