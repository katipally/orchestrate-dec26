"""Usage: python3 code/main.py [--requests PATH] [--limit N] [--cases id,id] [--workers K] [--out PATH] [--strict]

Reuse RUN_ID to resume: cases with a valid saved row under runs/<run_id>/rows are skipped. Hold rows are retried.
Every id gets a row: a case that errors, is invalid, or cannot reach the API gets a hold row that funds nothing.
Exit code is nonzero on hold rows only with --strict.
"""
import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent import data, llm, output
from agent.agent import hold_row, run_case


def _problems(row):
    try:
        return output.validate_row(output.serialize_row(row))
    except Exception as error:
        return [f"{type(error).__name__}: {error}"]


def _hold(case_id, reason):
    llm.trace(case_id, "hold", reason=reason)
    return {"row": hold_row(case_id, reason), "turns": 0, "fallback": True, "model": None, "escalations": 0, "hold": reason}


def _saved(path, case_id):
    """The saved result when it is a valid, non-hold row for this case; otherwise None so the case is recomputed."""
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
        return result if not result.get("hold") and result["row"]["case_id"] == case_id and not _problems(result["row"]) else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _begin_attempt(case_id):
    """Keeps only the last attempt in the live trace: an older partial trace is renamed aside."""
    trace = llm.trace_path(case_id)
    if trace.exists():
        trace.replace(trace.with_name(f"{trace.name}.partial-{time.time_ns()}"))
    llm.trace(case_id, "attempt", n=1 + len(list(trace.parent.glob(f"{trace.name}.partial-*"))))


def solve(case_id):
    path = llm.RUN_DIR / "rows" / f"{case_id}.json"
    if result := _saved(path, case_id):
        return result
    _begin_attempt(case_id)
    if reason := llm.ABORT or data.request_problem(case_id):
        result = _hold(case_id, reason)
    else:
        try:
            result = run_case(case_id)
            if problems := _problems(result["row"]):
                raise ValueError(f"invalid row: {problems}")
        except Exception as error:
            print(f"{case_id} ERROR {type(error).__name__}: {error}", flush=True)
            result = _hold(case_id, type(error).__name__)
    llm.write_atomic(path, json.dumps(result, ensure_ascii=False))
    status = f"HOLD {result['hold']}" if result.get("hold") else f"turns={result['turns']} fallback={result['fallback']} escalations={result.get('escalations', 0)} model={result.get('model')}"
    print(f"{case_id} {status}", flush=True)
    return result


def _at_least(minimum):
    def parse(text):
        value = int(text)
        if value < minimum:
            raise argparse.ArgumentTypeError(f"must be >= {minimum}")
        return value
    return parse


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", default=str(data.DATASET / "marketing_requests.csv"))
    parser.add_argument("--limit", type=_at_least(0))
    parser.add_argument("--cases")
    parser.add_argument("--workers", type=_at_least(1), default=4)
    parser.add_argument("--out", default=str(output.OUTPUT_PATH))
    parser.add_argument("--strict", action="store_true", help="exit nonzero when any case got a hold row")
    args = parser.parse_args()

    try:
        rows = data.load_requests(args.requests)
    except OSError as error:
        parser.error(f"cannot read --requests: {error}")
    data.set_requests(rows)
    ids = list(dict.fromkeys(r["case_id"] for r in rows))
    if args.cases:
        wanted = list(dict.fromkeys(c.strip() for c in args.cases.split(",") if c.strip()))
        if unknown := [c for c in wanted if c not in ids]:
            parser.error(f"cases not in {args.requests}: {unknown}")
        ids = wanted
    ids = ids[:args.limit]
    if not ids:
        parser.error(f"no case ids to run (requests file has {len(rows)} rows, --cases={args.cases}, --limit={args.limit})")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)

    results = {}

    def attempt(case_id):
        results[case_id] = solve(case_id)

    # The first case alone writes the prompt cache that the parallel cases then read.
    attempt(ids[0])
    with ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(attempt, ids[1:]))

    output.write_output([results[i]["row"] for i in ids], ids, args.out)
    llm.write_usage_report(llm.RUN_DIR / "usage_report.md", request_count=len(ids))
    holds = sum(bool(r.get("hold")) for r in results.values())
    print(f"wrote {args.out}; holds={holds}/{len(ids)}; fallbacks={sum(r['fallback'] for r in results.values())}/{len(ids)}; escalations={sum(r.get('escalations', 0) for r in results.values())}/{len(ids)}; run {llm.RUN_ID}")
    if holds and args.strict:
        sys.exit(1)


if __name__ == "__main__":
    main()
