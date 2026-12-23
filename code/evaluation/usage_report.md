# Usage report

Run: `final3`. Provider: Anthropic. Models: `claude-haiku-5-5`, `claude-sonnet-5-5`.

## Overall (agent run plus evaluator judge)

### Totals

| Metric | Value |
| --- | --- |
| Requests (cases) | 500 |
| Live model calls (billed) | 1684 |
| Disk cache hits (reused; $0 here, paid in the run that made them) | 445 |
| Vision (reused from cache; paid in the run that made them) | 245 calls, cost not recorded (the cache keeps no token counts) |
| Input tokens | 280,362 |
| Output tokens | 1,636,744 |
| Cache write tokens | 3,507,243 |
| Cache read tokens | 18,709,776 |
| Total tokens | 24,134,125 |
| Average tokens per request | 48,268 |
| Estimated total cost | $2.1453 |
| Estimated cost per request | $0.0043 |

### Per model

| Model | Calls | Input | Output | Cache write | Cache read | Total tokens | Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `claude-haiku-5-5` | 1644 | 4,290 | 1,621,078 | 3,507,243 | 18,709,776 | 23,842,387 | $1.4365 |
| `claude-sonnet-5-5` | 40 | 276,072 | 15,666 | 0 | 0 | 291,738 | $0.7088 |

## Agent run (purposes agent, vision)

### Totals

| Metric | Value |
| --- | --- |
| Requests (cases) | 500 |
| Live model calls (billed) | 1644 |
| Disk cache hits (reused; $0 here, paid in the run that made them) | 245 |
| Vision (reused from cache; paid in the run that made them) | 245 calls, cost not recorded (the cache keeps no token counts) |
| Input tokens | 4,290 |
| Output tokens | 1,621,078 |
| Cache write tokens | 3,507,243 |
| Cache read tokens | 18,709,776 |
| Total tokens | 23,842,387 |
| Average tokens per request | 47,685 |
| Estimated total cost | $1.4365 |
| Estimated cost per request | $0.0029 |

### Per model

| Model | Calls | Input | Output | Cache write | Cache read | Total tokens | Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `claude-haiku-5-5` | 1644 | 4,290 | 1,621,078 | 3,507,243 | 18,709,776 | 23,842,387 | $1.4365 |

## Evaluator judge (purpose judge)

### Totals

| Metric | Value |
| --- | --- |
| Requests (cases) | 40 |
| Live model calls (billed) | 40 |
| Disk cache hits (reused; $0 here, paid in the run that made them) | 200 |
| Input tokens | 276,072 |
| Output tokens | 15,666 |
| Cache write tokens | 0 |
| Cache read tokens | 0 |
| Total tokens | 291,738 |
| Average tokens per request | 7,293 |
| Estimated total cost | $0.7088 |
| Estimated cost per request | $0.0177 |

### Per model

| Model | Calls | Input | Output | Cache write | Cache read | Total tokens | Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `claude-sonnet-5-5` | 40 | 276,072 | 15,666 | 0 | 0 | 291,738 | $0.7088 |
