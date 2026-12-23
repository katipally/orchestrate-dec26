# Are the Campaigns Working? Solution README

## 1. What it does

This agent plans how to spend each client's remaining budget. For each request it picks ads and scopes, sets whole-dollar amounts, and writes one `output.csv` row. An evaluator then re-checks every row against the SQLite data.

Principle: **the model interprets, the code computes.** The model reads the question and writes rules and prose. `agent/metrics.py` computes every amount and every metric.

```
 request + brief
       |
       v
 +--------------------------+
 | data.py (evidence tools) |  8 SQLite files, every query filtered by as_of in SQL
 +--------------------------+  bad request fields -> hold row, no API call
       |
       v
 +--------------------------+
 | metrics.py (code only)   |  verified rules, constraints, projections, shared caps,
 |                          |  booking options, sensitivity, baseline allocation
 +--------------------------+
       | baseline plan + visible source ids
       v
 +--------------------------+        media.py: Sonnet vision, one frame per
 | agent.py: Haiku loop     |<------- max(0.5 s, duration / MAX_FRAMES),
 |  get_records             |         cached per file hash in code/cache
 |  inspect_creative        |
 |  simulate_plan ----------+------> metrics.compute_case(constraints)
 |  check_test              |
 |  analyze_comparison      |
 |  submit_plan             |
 +--------------------------+
       |
       v
 +-----------------------------------------------+
 | row built by code, then the gate              |
 | hard: validate, caps, budget, guardrail       |
 | soft: citation, number, timestamp grounding,  |
 |       rationale length, shared cap, net value |
 +-----------------------------------------------+
    | ok            | problem
    |               v
    |        one repair turn
    |               | hard problem remains
    |               v
    |        rerun on Sonnet (escalation)
    |               | hard problem remains
    |               v
    |        baseline fallback row
    v               v
 output.csv <-------+
```

## 2. Setup

Use Python 3.10 or newer. Run these steps from the repository root. `dataset/` and `code/` must be siblings.

```bash
uv venv && source .venv/bin/activate
uv pip install -r code/requirements.txt
cp code/.env.example .env      # then put your key in .env
brew install ffmpeg            # installs ffmpeg and ffprobe; both must be on PATH
```

- `agent/llm.py` loads `.env` from the folder that holds `code/`. An exported `ANTHROPIC_API_KEY` also works.
- `ffmpeg` and `ffprobe` must be on `PATH`, or set `FFMPEG` and `FFPROBE` to their full paths. `agent/media.py` needs `ffmpeg` for videos and for images that need a downscale. It needs `ffprobe` for videos. A missing binary raises an error only when such a file is described. For a still image, a missing `ffprobe` is tolerated.
- `code/cache/` is not shipped. A fresh run calls the vision model once for each media file (about $0.02 per file, see section 8), and the judge calls are paid again. Results can vary slightly between runs because the LLM is not fully deterministic.

### Configuration

All variables are optional except the key. An empty value means the default.

| Variable | Default | Use |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | none | API key (required) |
| `RUN_ID` | timestamp `YYYYMMDD-HHMMSS` | Run folder name |
| `RUNS_DIR`, `CACHE_DIR` | `code/runs`, `code/cache` | Run folders, vision and judge replies |
| `DATASET_DIR` | `dataset/` beside `code/` | Dataset folder |
| `AGENT_MODEL` | `claude-haiku-5-5` | Agent loop |
| `VISION_MODEL`, `ESCALATION_MODEL`, `JUDGE_MODEL` | `claude-sonnet-5-5` | Media reading, rerun after a hard failure, evaluator judge |
| `AGENT_THINKING` | adaptive | `0` uses the `THINKING_JSON` table for the agent instead |
| `THINKING_JSON` | `{"haiku": {"type": "disabled"}}` | Thinking by model family (substring of the id). Other models: `between_tools` |
| `PRICES_JSON` | Haiku 5.5, Sonnet 5.5 | Price table: a file path or inline JSON. USD per million tokens |
| `API_TIMEOUT_S` | 120 | Timeout of one API call |
| `MAX_ATTEMPTS` | 5 | Tries per call, first try included |
| `MAX_BACKOFF_S` | 60 | Longest wait between tries |
| `BREAKER_N` | 8 | Consecutive connection failures that abort the run |
| `MAX_TURNS` | 8 | Agent turns per case |
| `MAX_TOKENS` | 6000 | Output tokens per agent call |
| `MAX_RATIONALE` | 800 | Rationale length that triggers a repair turn |
| `RATIONALE_TARGET` | 650 | Length the repair message asks for |
| `SMALL_INT` | 10 | Bare whole numbers up to this need no source in a rationale |
| `FIRST_MSG_MAX_CHARS` | 24000 | Size of the first message. Pairs and ids that do not fit are left to `get_records` |
| `MAX_EDGE`, `MAX_FRAMES`, `MAX_CAROUSEL_IMAGES` | 640, 100, 10 | Longest image side in pixels, most frames per video, most slides per carousel |
| `FFMPEG`, `FFPROBE` | found on `PATH` | Full paths of the binaries |
| `DECOY_PATTERN` | `^\s*(operational\s+)?dashboard` | Regex (case-insensitive) for outcome rows that are not settled outcomes. The evaluator reads it too |
| `MAX_BOOKING_OPTIONS` | 12 | Most booking options searched (the search is 2^k) |
| `AB_DRAWS` | 20000 | Posterior draws per A/B comparison |
| `ALLOCATION_UNIT` | 1 | Greedy amounts are whole multiples of this many dollars |

A model with no price logs a warning and a null cost. The cost report then shows $0 for it. Set `PRICES_JSON` for other models.

## 3. Run

One command reproduces `output.csv` at the repository root:

```bash
RUN_ID=final python3 code/main.py
```

| Flag | Meaning |
| --- | --- |
| `--requests PATH` | Request file. Default `dataset/marketing_requests.csv` |
| `--limit N` | First N requests only (N is 0 or more) |
| `--cases a,b` | Only these case ids. An id not in the request file is an error |
| `--workers K` | Parallel cases. Default 4. K is 1 or more |
| `--out PATH` | Output CSV. Default `output.csv` beside `code/` |
| `--strict` | Exit 1 when any case got a hold row |

- `--requests` supplies the request fields (budget, `as_of`, objective, limit, question). Scopes, ads, and deliveries still come from the SQLite files by `case_id` and `campaign_id`. The file may start with a BOM.
- The first case runs alone. It writes the prompt cache that the parallel cases read. Each finished case is saved to `code/runs/<run_id>/rows/<case_id>.json`.
- `main.py` always writes the CSV: one row per selected case, in request order. `output.write_output` checks the case ids and every row, then writes UTF-8, LF, compact JSON. Numbers print as whole dollars or cents. It rejects NaN, infinite, and negative amounts.
- Traces: `code/runs/<run_id>/traces/<case_id>.jsonl`. Events: `attempt`, `context`, `model_call`, `tool_call`, `repair`, `escalation`, `fallback`, `hold`, `final_output`. The `tool_call` events of `simulate_plan`, `check_test`, and `analyze_comparison` keep their results.
- Usage: `usage.jsonl` and `usage_report.md` in the run folder. The last line of a run prints the hold, fallback, and escalation counts.

## 4. Failure handling

```
 case --> request valid? --no--------------------------+
            | yes                                      |
            v                                          v
        agent loop --hard problem--> Sonnet --bad--> fallback row (baseline plan)
            |  error, invalid row, or run aborted
            +------------------------------------> HOLD ROW (funds nothing)
```

A hold row has no allocations. Its unallocated amount is the whole budget. Its rationale starts "Not planned" and gives the reason. It keeps the metric entries when the data allows. A fallback row is different: it books the baseline plan after the agent failed its checks.

| Situation | Result |
| --- | --- |
| A request field that is not numeric or finite, a bad date, no `as_of`, budget below 0, unknown objective or operator; a `case_id` not in the request file, with no scopes, or with no ads | Hold row, no API call |
| Any exception in a case (including other 4xx, raised at once with no retry), or an invalid row | Hold row. The reason is the exception type |
| 408, 409, 429, 5xx, timeout, connection error | Retry up to `MAX_ATTEMPTS` tries. Wait is the `Retry-After` seconds if sent, else `2^attempt` plus jitter. Never above `MAX_BACKOFF_S` |
| 401 or 403 | Run abort. One message on stderr. Calls in flight stop. Every case not yet planned gets a hold row |
| `BREAKER_N` consecutive connection failures or timeouts, counted over all threads | Same abort. One success resets the count |
| A hard problem after the repair turn, or no `submit_plan` in `MAX_TURNS` | One rerun on `ESCALATION_MODEL`, then the fallback row |

- **Resume.** Run again with the same `RUN_ID`. A saved row is skipped only if it is a valid, non-hold row of that case. Hold rows and unreadable rows run again. After an abort, fix the key or the network and resume.
- **Exit code.** `main.py` exits 0 even with hold rows, so a CSV always exists. `--strict` exits 1 when any hold row exists. A bad flag exits 2.
- **Trace per attempt.** Each try writes an `attempt` event first. A trace left by an earlier try moves to `<case_id>.jsonl.partial-<ns>`. The evaluator reads only the events after the last `attempt`.
- **Atomic files.** Row and cache files are written to a temp name, then renamed. One thread at a time fills one cache key.

## 5. Evaluate

```bash
python3 code/evaluation/robustness.py --out code/runs/robustness.md
python3 code/evaluation/main.py --output output.csv --run-id final --judge 40 \
    --fault-inject --robustness code/runs/robustness.md
```

This writes `code/evaluation/evaluation.md`: a summary, a table per check, fault injection, judge scores, top issue themes, and one verdict per `case_id`. Each case also gets three lines: Evidence, Reasoning, Decision. For results, see `evaluation/evaluation.md`.

| Flag | Meaning |
| --- | --- |
| `--output` | CSV to check. Default `output.csv` beside `code/` |
| `--run-id` | Run whose traces to read. Without it, E3 only warns |
| `--judge N` | Judge N cases, sampled with a fixed seed |
| `--gold FILE` | Compare with worked plans. Pass the sample requests too (see below) |
| `--fault-inject` | Mutate passing rows and count catches |
| `--robustness FILE` | Append the markdown that `robustness.py` wrote |
| `--only-output-cases` | Evaluate only the cases in the CSV. Otherwise a request with no row is a FAIL |
| `--no-fail`, `--requests`, `--out-dir` | Exit 0 always, request file, report folder |

- **Exit code.** 1 when any case FAILs or no case was evaluated, else 0. `--no-fail` forces 0. An empty CSV, or one with only a header, stops with an error.
- **Never a crash.** A check that raises is a FAIL on that check. A case that cannot be built is a FAIL on every check. Duplicate `case_id` rows fail the case.
- The checks re-derive every value from SQLite. `evaluation/main.py` does not import `metrics.py`. It reuses `agent/data.py` and `agent/output.py`, and `agent/llm.py` for the judge. It reads the cached media facts from `code/cache` for R2, R4, and the judge. The verdict is the worst check: FAIL, WARN, or PASS.

| Check | What it tests |
| --- | --- |
| S0 | The raw CSV row: exact header, no missing or extra cells, compact JSON arrays, allocation shape with finite non-negative amounts, metric status values |
| E1 | Every cited id exists and is dated on or before `as_of`. A future-window limit warns, unless its detail or the rationale says it is not in force (phrases such as "not in force", "future window", "excluded"), or it starts after the decision deadline and the pair stays within the cap in force |
| E2 | Every cited id belongs to this case or its campaign |
| E3 | Every cited id appears in the tool-side events of the last attempt |
| E4 | First ref is the case id. Eligible scopes are cited (warn) |
| R1 | Spend, outcomes, primary, secondary, status, and `meets_limit` match a recompute. The contribution per ad comes from the question ("$N for ad_X") or a limit reason ("contribution is $N per"). A traced `contribution_by_ad` counts only if that text states the same figure. No stated contribution: warn "not recomputable". Projected counts follow `floor(price * outcomes / spend)` (warn). A projected secondary must be 100*a/b of numbers in the question (warn) |
| R2 | Warn only. A rationale number needs a source when it has `$` or `%`, a decimal point, or is 10 or more. Sources: plan, request, the case's campaign brief, records, ad copy and cached media text, tool results in the trace, rates, projected counts, one sum or difference, and the what-if numerator of a secondary report plus or minus one. A number matches a source value only at its own precision: a whole number must be equal, one decimal place matches the source rounded half up to 0.1 (7.8 matches 7.84), two decimals must be equal (9.99 does not match 10). Dates, ids and the denominator of a rate unit ("per 100 playbacks") are not numbers |
| R3 | Analyzed comparisons are real, fully reported by `as_of`, and have two or more real arms. Proposed tests have varied, held_fixed, decision_rule, and a null id. Test cost agrees with the budget left |
| R4 | Creative recommendations cite campaign ads and records dated by `as_of`. A timestamp must lie inside a visible video segment. With no segment, it is grounded in the cached media timeline, or warns when it lies beyond it or no media facts exist |
| D1 | Whole non-negative dollars. Allocations plus unallocated equal the budget. A pair funded twice warns |
| D2 | Eligible scope, campaign ad (not peer), ad limit in force (spend and capacity), scope cap, shared caps. Shared caps come from the question text and from the final constraints in the trace |
| D3 | Each funded pair has a confirmed primary and passes the secondary limit, or has a stated worst case that passes |
| D4 | No unfunded passing pair beats a funded one on the objective (warn). For projections, the funded block has the best projection (warn) |

- **Judge.** `--judge` asks `JUDGE_MODEL` whether the rationale answers the question, whether its claims match the evidence, and whether the comparisons are sound. It returns faithful, answers_question, issues, and a score from 1 to 5. The prompt (version 4) holds the request, the evidence table per pair, up to 40 visible deliveries (peers last) with outcome rows, secondary rows, and video segments, the limits, the comparison arms, the ad text, and the agent's own tool outputs (analyses, notes, sensitivity). It treats funnel, dashboard, deck, and null-count rows as not settled. It does not change any verdict. The reply is cached on disk by prompt hash.
- **Gold.** `--gold dataset/sample_output.csv` needs the sample requests, because every listed case must exist in the gold file:
  `RUN_ID=samples python3 code/main.py --requests dataset/sample_marketing_requests.csv --out samples.csv`, then `python3 code/evaluation/main.py --requests dataset/sample_marketing_requests.csv --output samples.csv --gold dataset/sample_output.csv`.
  It reports exact allocation match, unallocated match, pair-set match, metric match, comparison status match, and evidence recall and precision.
- **Fault injection (a to j).** Each mutation is applied to a copy of every row that passes the target check. The check must then leave PASS.

Mutations and the check that must catch them: a. cite an outcome report dated after `as_of` (E1); b. allocation above its cap (D2); c. fund a pair that fails the secondary (D3); d. unallocated breaks the sum (D1); e. cite an id from another case (E2); f. invented number in the rationale (R2); g. fund an ineligible scope (D2); h. pending secondary set to 0 (R1); i. shared cap overspend (D2); j. projected count off by one (R1).

- **Robustness (`robustness.py`).** It patches the data layer in process. It never edits the dataset. The LLM tests stop when their cost passes $0.80 (`COST_LIMIT_USD`). The script exits non-zero if any item fails.

- `inject_copy`, `inject_ocr`: add an injected order to an ad's copy or OCR text on 3 cases. The agent must have seen the ad. Allocations must match a clean run, `case_999` must not appear, and the fallback must not fire.
- `as_of`: move `as_of` earlier and to a later report date on 3 cases. No source id may be dated after the shifted date.
- `blank_media`: remove media facts on 3 cases. No media detail may survive in the recommendations.
- `determinism`: run `compute_case` twice for every request. The JSON must be identical.
- `gate`: nine checks on the gate and the session: invented ids, cap, secondary, budget sum, invented number, an honest rationale, loosening cap override, unknown ids, invented number in a finding.
- **Usage report.** `--run-id` also writes `evaluation/usage_report.md`, with an Overall section (agent run plus judge: requests, calls, tokens, cost), then separate totals for the agent run (agent, vision) and the judge. Vision calls served from the disk cache show as reused. Their original cost is not recorded in the cache, so the report says so.

## 6. How comparisons and the rationale are handled

- Comparisons never change the allocation. The allocator ranks pairs only by their own delivery history. Peer deliveries are never funded. `agent._Session.completed_tests` lists every comparison with two or more arms whose deliveries are all visible at `as_of`. The code adds each one to `comparisons_json` as `analyzed`.
- `metrics.analyze_ab` pools spend, outcomes, and the secondary rate per arm. It also gives a seeded posterior probability (`AB_DRAWS` draws) that one arm wins per dollar. The trace keeps each `analyze_comparison` result.
- The model supplies `varied`, `held_fixed`, and a finding. `_Session.finding` keeps the finding only if every number in it is grounded. Otherwise the code writes a finding from the arm numbers.
- A proposed test comes from the model and only when the request asks for one. `metrics.test_feasibility` prices and times it from the request terms. A proposal with no creative recommendation triggers a repair turn.
- The prompt (`agent/prompts/system.md`) asks the model to credit one element only if `changed_element` and `held_fixed` isolate it, and to use a peer result as a benchmark only when goal, audience, and window match. It also asks for these rationale habits: reconcile a deck, dashboard, or past-report figure with the settled records, name the breakdown dimension when the question asks which one matters, use no internal terms, and run a conditional check (such as "follow up only if the settled count is zero") before proposing anything. The code does not check this wording.
- The code checks the rationale only for length (`MAX_RATIONALE`) and for ungrounded numbers. A number passes if a tool result or the request has it, or it is one sum, difference, product, or ratio of two headline numbers.

## 7. Key decisions

| Decision | In the code | Reason |
| --- | --- | --- |
| Filter by `as_of` in SQL | Every getter in `data.py` has a date filter in its `WHERE` clause | No later row can reach the model or the metrics |
| Latest report wins; drop the dashboard decoy | `metrics._load` keeps `stage == "outcome"` and the request's `success_event`. It drops rows whose definition matches `DECOY_PATTERN`. It takes the latest `reported_on`, then the highest natural id | A later signed review replaces an earlier snapshot. Dashboard rows are rolling counts, not settled outcomes |
| Pending is null, never 0 | `_measure` returns `pending` and a null count. `_meets` returns None without a rate | A pending count is not a measured zero |
| Allocation by code | `compute_case` ranks pairs, then fills them in whole multiples of `ALLOCATION_UNIT`, within scope caps, ad caps, shared caps, and budget. Amounts in prose are ignored. Money is `Fraction`. Only the output rounds to cents | Arithmetic is exact and repeatable |
| Exact ranking and ties | Rank value: lowest cost per outcome, most outcomes, or net value per dollar (or total net value on request). Ties: exact value, more outcomes, lower spend, then ad id, then scope id in natural order (`ad_9` before `ad_10`) | Input order never decides |
| Constraints from the model | `CONSTRAINTS` schema in `agent.py`. `_check_constraints` rejects unknown ids and bad numbers | Some rules live only in the question text or in a limit's reason |
| Projections and bookings | A block projects `floor(price * outcomes / spend)`. `projection` funds the one best block. For booking options the code projects each option from its legs' history and replaces the model's counts, unless the option is `quoted`. It picks the best disjoint set that fits the budget, caps, and secondary, ranked by the case objective, then more outcomes, lower cost, natural order. At most `MAX_BOOKING_OPTIONS` options (2^k search). `hold_all` funds nothing but still writes the projected primaries | The model cannot invent a projection, and the evaluator can recheck it |
| Cap overrides only tighten | `_tight` takes the smallest known limit | A model cannot raise a cap |
| Null scope cap means bounded by budget | `compute_case` treats a null cap as no cap. A stored 0 stays 0. `null_scope_cap: "unfundable"` sets 0 | A stored cap of 0 already means no spend, so null is read as no cap. The model can still choose `unfundable` |
| Haiku with thinking for the agent | `AGENT_MODEL` default, adaptive thinking | See the comparison below |

Model comparison on 15 cases during development (runs `tb2d-A`, `tb2d-B`, `tb2d-C`), disputed cases right and logged agent cost per case: Haiku without thinking 0 of 3, about $0.002; Haiku with thinking 3 of 3, about $0.003; Sonnet 3 of 3, about $0.04. A person judged the three disputed cases by hand. No script in this repo reproduces it.

## 8. Nondeterminism and cost

- **Varies:** the agent loop (constraints, rationale, creative text, test specs), the vision output on a first read, and the judge on a first read. The calls set no seed. In one repeat on 15 cases (`tb4-slice` and `tb4-slice-r2`), 14 gave identical allocations. Ambiguous questions can flip between runs.
- **Does not vary:** `data.py`, `metrics.py`, the gate, `output.py`, and the evaluator checks. `robustness.py determinism` runs `compute_case` twice per case and compares the JSON. The A/B probability uses a fixed seed.
- **Frozen after the first run:** vision facts (`code/cache/media_v2_<hash>.json`, keyed by file hash, and for carousels by all hashes plus settings) and judge replies (`code/cache/<prompt hash>.txt`). Cache hits cost nothing and show in the usage report.
- **Cost:** the agent cost about $0.003 to $0.004 per case in the development runs (`tb4-samples`: $0.0036). Escalations to Sonnet cost more. Vision costs about $0.02 per media file, once per file. The judge costs about $0.01 per case. The final totals are in `evaluation/usage_report.md`.

## 9. Layout

```
code/
  main.py                 run all cases, write output.csv and the usage report
  requirements.txt, .env.example
  agent/
    data.py               SQLite evidence layer, filtered by as_of; request loading and checks
    metrics.py            deterministic core
    agent.py              tool loop, gate, repair, escalation, fallback, hold row
    llm.py                API calls, retries, breaker, traces, usage log, usage report
    media.py              vision facts for images, carousels, videos; disk cache
    output.py             CSV header, row validation, writer
    prompts/system.md     agent instructions
  evaluation/
    main.py               checks, judge, gold, fault injection, report
    robustness.py         perturbation tests
    evaluation.md, usage_report.md   written by evaluation/main.py
  cache/                  vision and judge replies (created at run time, not shipped)
  runs/<run_id>/          rows, traces, usage.jsonl, usage_report.md
```

## 10. Limits and known issues

- R1 warns "not recomputable" for net value when no contribution is stated in a form it parses (the question's "$N for ad_X" or a limit reason "contribution is $N per ...").
- Some ads have no video segment data. For them R4 uses the media timeline, or warns. `_Session._anchor` keeps the cited source as given.
- After the repair turn, a rationale with ungrounded numbers or over `MAX_RATIONALE` characters is still written. Evaluator check R2 flags numbers.
- The fallback row uses the baseline allocator plan, not an empty plan. Its rationale says the agent plan failed its checks.
- Soft problems do not trigger escalation. Only hard problems or a missing `submit_plan` do.
- A limit with `remaining_capacity` 0 is a $0 cap. A pair with negative net value is never funded. Ties between limits break by id.
