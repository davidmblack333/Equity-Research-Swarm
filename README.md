# Equity-research swarm

16 specialist agents running concurrently, coordinating by message, producing a
sourced research memo. Built on the Claude API (`claude-opus-5`) with a
reserve-then-commit USD spending ceiling — a breach-proof `strict` mode or a
higher-utilization `calibrated` mode (see [Cost control](#cost-control)).

**This produces research, not investment advice.** No agent will tell you what to
buy, and a compliance-reviewer agent exists specifically to strike advice-like
language from the output. Every figure is meant to carry a citation; verify them
before acting on anything. Consult a licensed professional for actual decisions.

## Quick start

```bash
pip install anthropic
```

### Browser dashboard (recommended)

```bash
python web.py
```

Opens `http://127.0.0.1:8765`. You configure and launch runs from the page, then
watch all 16 agents live — each card shows whether that agent is calling the
model, running a tool, queued for an API slot, idle, capped, blocked by the
budget, or done, plus its turns, tool calls, message counts and spend. Click any
artifact to read it. Standard library only; nothing is installed and nothing
listens beyond localhost.

No API key? Tick **Mock mode** — the dashboard auto-selects it when no key is
found — and the whole thing runs for $0 with realistic pacing.

### Command line

```bash
python swarm.py --tickers NVDA,COST --mock --mock-delay 1
set ANTHROPIC_API_KEY=sk-ant-...
python swarm.py --tickers NVDA,COST,ASML --budget 5
```

### Credentials: two things, not one

The program accepts either an `ANTHROPIC_API_KEY` or an `ant auth login` profile,
and reports which one it found. But **authentication and billing are separate**:

> `ant auth login` proves who you are. It does not pay for tokens. API usage is
> billed separately from a Claude subscription — without credit on the account,
> every run aborts with *"Your credit balance is too low to access the Anthropic
> API."*

Add credit under **Plans & Billing** at
[console.anthropic.com](https://console.anthropic.com/settings/billing) to run for
real. Billing and auth failures abort the run in about a second with a plain
explanation rather than retrying sixteen times — they are never transient.

`web.py` reads credentials from its own environment, so set a key *before*
launching it.

## Three ways to pick the universe

| Flag | Behaviour |
|---|---|
| `--tickers NVDA,COST,ASML` | Fixed universe. No screening round, so all the budget goes into depth. Cheapest per unit of insight. |
| `--theme "grid infrastructure buildout"` | The screener finds 5–8 listed candidates in the theme, broadcasts the shortlist, then everyone covers it. |
| `--screen "S&P 500 industrials"` | The screener defines explicit criteria and shortlists from that universe. |

Add `--question "..."` to override the default research question.

## The 16 agents

| Agent | Job | Web search |
|---|---|:---:|
| `research-director` | Owns the run: mandate, coverage assignments, arbitration, writes the final memo, ends the run | |
| `screener` | Universe definition and shortlist; verifies listings | ✅ |
| `macro-strategist` | Rates/inflation/growth frame, sector tailwinds and headwinds, discount-rate anchor | ✅ |
| `fundamentals-analyst` | Growth, margins, FCF conversion, balance sheet, durability | ✅ |
| `valuation-analyst` | Multiples vs history and peers, reverse-DCF, the market's implied expectations | ✅ |
| `moat-analyst` | Competitive position, ROIC vs cost of capital, capital allocation | ✅ |
| `filings-analyst` | 10-K/10-Q/8-K: changed risk factors, footnotes, dilution, related-party items | ✅ |
| `catalyst-analyst` | Dated events in the next four quarters and which way each resolves the thesis | ✅ |
| `technical-analyst` | Trend, relative strength, levels that matter, invalidation prices | ✅ |
| `sentiment-analyst` | Revisions, short interest, ownership, insider buys vs plan sales; the crowding check | ✅ |
| `quant` | Base rates and expected-value distributions; the antidote to storytelling | |
| `bear-team` | Adversarial. Tries to falsify every long thesis; a name survives only if the unanswered points are named | ✅ |
| `risk-manager` | Sizing framework, correlation/concentration, drawdown walk, invalidation conditions | |
| `portfolio-constructor` | Illustrative weighted basket with what would change each weight | |
| `fact-checker` | Every material figure logged VERIFIED / UNSOURCED / DISPUTED; messages the owning agent | ✅ |
| `compliance-reviewer` | Strikes directive language, guarantees, unassumed-reader claims; enforces the disclaimer | |

## Agent statuses on the dashboard

| Status | Meaning |
|---|---|
| `thinking` | A model call is in flight. Never more of these than `--concurrency`. |
| `tool` | Executing a tool — writing an artifact, reading one, sending a message. |
| `queued` | Wants to call the model but is waiting for one of the concurrency slots. |
| `waiting` | Idle, asleep on its inbox until a teammate messages it. |
| `capped` | Hit its turn limit; further messages to it are dropped. |
| `blocked` | A call was refused because it would breach the budget ceiling. |
| `refused` | The model declined the request (`stop_reason: "refusal"`). |
| `error` | The turn raised. Detail shows the exception. |
| `done` | The run ended. |

The dashboard polls `/state` every 700ms and only transfers events newer than the
last one it saw. Other endpoints: `POST /start`, `POST /stop`,
`GET /artifact?path=…`.

## How it works

Each agent is an independent `asyncio` task with its own system prompt, effort
level, tool set, and conversation history. An agent sleeps until something lands
in its inbox, works the batch through a tool loop, then sleeps again.

**Coordination is through five tools:** `send_message` (wake one teammate),
`broadcast` (wake everyone — discouraged), plus `list_artifacts`,
`read_artifact`, `write_artifact` / `append_artifact` against a shared workspace
directory. The artifacts are the deliverable; messages are only coordination.
The director alone has `finish_project`.

Nine agents also get the real server-side `web_search` tool with a per-agent use
cap, and are told to prefer primary sources.

**A run ends** when the director calls `finish_project`, the budget ceiling is
hit, the wall-clock limit expires, or the swarm goes quiet and the director fails
to finish after three nudges from the supervisor.

## Cost control

This is the part that matters with 16 concurrent Opus agents.

- **Pre-flight admission control.** Every call is cost-estimated and *reserved*
  against the ceiling before it is made; a call whose reservation would breach
  the cap is refused. Checking spend afterwards does not work — 16 concurrent
  calls overshoot together. The estimate counts the system prompt (the largest
  input), not just the message history.
- **Two reservation modes** (`--reservation-mode`):
  - `strict` reserves output at the full `max_tokens` cap, so a reservation is
    always ≥ the call's actual cost and the ceiling **cannot** be breached — at
    the price of lower budget utilization (it reserves headroom calls rarely use).
  - `calibrated` (default) reserves an EWMA estimate plus a safety margin. It
    uses far more of the budget, but a call can bill slightly above its
    reservation, so the ceiling is a tight statistical bound, not a guarantee.

  `bench.py` measures both, per mode: worst-case overshoot, budget utilization,
  and refused-call count. See [Testing](#testing) for the current figures.

  **What the benchmark shows** (mock mode, 20 trials per cell over a budget ×
  concurrency grid). Strict never breaches, at any budget or concurrency. For
  calibrated, worst-case overshoot is:

  - **Invariant to `--concurrency`.** `try_reserve` runs *before* the concurrency
    semaphore, so the reservations outstanding when the ceiling binds track how
    many agents are concurrently *active*, not the concurrency cap. Measured
    spread across concurrency at a fixed budget: **$0.000**.
  - **A hump across budget, not a constant.** Overshoot only happens if the
    ceiling binds *while under-reserved calls are in flight*. Below ~$0.5 the
    ceiling binds (or the run stalls) before the team fans out, so little is in
    flight; above ~$3 the run reaches its memo before the ceiling ever binds
    (0 of 20 runs bind at $4); in between it binds mid-fan-out and catches first
    calls, peaking at **~$0.09 near $1**.
  - **Small in magnitude** because conservative estimates make per-call errors
    predominantly negative (median −$0.02), so most cancel in aggregate and only
    a few uncancelled first-call under-reservations remain. The peak (~$0.09)
    stays under calibrated's tolerance (**$0.13** = 2 × the frozen p99 of
    positive per-call error).
- **Converge-early notice at 80%.** Agents are told to file what they have and
  stop opening new lines of investigation. Delivered as a mid-conversation
  `role: "system"` message so it does not invalidate the cached prompt prefix.
- **Prompt caching** on each agent's system prompt (the largest stable block).
  The run report and dashboard show the net USD saved — cache reads billed at
  0.10× vs the full-rate counterfactual, minus the 0.25× write premium — and
  what the run would otherwise have cost. **In mock mode this figure is
  synthetic** (the mock invents the read/write split) and is labeled as such
  everywhere it appears; a real dollar figure needs a live API run.
- **Per-role effort levels** — `low` for the technical analyst, `high` for
  valuation, filings, bear-team, portfolio construction and the director.
- **Caps**: turns per agent, tool rounds per turn, API concurrency, wall clock.
- **Context trimming** drops whole oldest rounds, never splitting a
  `tool_use`/`tool_result` pair.
- **Loop guard**: an identical tool call is refused after two repeats.
- **Server-side `web_search` is metered too.** Anthropic bills web search per
  request ($10 per 1,000 = $0.01, `--search-price`), outside the token counts.
  Each search is folded into `spent`, so admission control accounts for it and
  the ceiling holds on search-heavy runs — not only token spend. Reported as its
  own line in the final breakdown.
- **`--mock`** runs the entire machine with a scripted responder for $0.

Spend is reported per agent at the end, and every event is logged to
`workspace/<run>/_transcript.jsonl`.

## Output

```
workspace/<timestamp>-<slug>/
  00_mandate.md              01_universe.md          02_macro.md
  10_<TICKER>_fundamentals.md  11_..._valuation.md   12_..._moat.md
  13_..._filings.md          14_..._catalysts.md     15_..._technicals.md
  16_..._sentiment.md        20_<TICKER>_bear.md
  30_quant_base_rates.md     31_risk_framework.md    40_portfolio_draft.md
  50_factcheck_log.md        51_compliance_log.md
  99_RESEARCH_MEMO.md        <- the deliverable
  _transcript.jsonl          _run.md
```

## Options

```
--tickers / --theme / --screen   universe mode (one required)
--question TEXT                  override the research question
--budget FLOAT                   USD spending ceiling (default 5)
--reservation-mode MODE          strict (breach-proof) | calibrated (default)
--reservation-margin FLOAT       calibrated safety margin (default 0.15)
--model NAME                     default claude-opus-5
--concurrency N                  max in-flight API calls (default 6)
--max-turns N                    turn cap per agent (default 12)
--max-minutes FLOAT              wall-clock limit (default 45)
--mock                           run with no API calls, $0
--mock-delay FLOAT               fake per-call latency in mock mode (default 0.05)
--no-fallbacks                   disable server-side refusal fallbacks
--verbose                        echo agent prose, not just actions
--out DIR                        output root (default ./workspace)
```

`web.py` takes `--port` (default 8765), `--out`, and `--no-browser`.

## Files

| File | What it is |
|---|---|
| `swarm.py` | The engine: message bus, workspace, ledger, agent turn loop, CLI |
| `roster.py` | The 16 agents and their prompts — pure configuration, no API calls |
| `web.py` | Local HTTP server: serves the dashboard, exposes run state as JSON |
| `dashboard.html` | The dashboard. Self-contained, no CDN, light and dark themes |
| `bench.py` | Ceiling benchmark across a budget × concurrency grid; writes `bench_results.json` |
| `bench_baseline.json` | Frozen calibrated-tolerance input (committed; re-freeze only in a reviewed commit) |
| `tests/` | pytest suite (`pytest` + `pytest-asyncio`, dev-only) |

## Testing

```bash
pip install pytest pytest-asyncio      # dev-only; anthropic stays the only runtime dep
python -m pytest -q                    # 146 tests, no network (an autouse fixture enforces it)
```

The benchmark doubles as a ceiling regression check — it exits non-zero if
`strict` ever breaches or `calibrated` exceeds its frozen tolerance:

```bash
python bench.py --budgets 0.25,0.50,1.00,2.50 --trials 20
python bench.py --baseline             # re-freeze the tolerance (reviewed commit only)
python bench.py --real --trials 3      # calibrate against the live API (asks before spending)
```

**Measured** (mock mode, 20 trials per cell, budget × concurrency grid):

- **`strict`: 0 ceiling breaches** at any budget or concurrency — breach is
  impossible by construction (it reserves output at `max_tokens`).
- **`calibrated`: worst-case overshoot +$0.087 (≈ +8.7%)**, at $1 — a hump that
  is ~$0 at low and high budgets and invariant to concurrency (see
  [Cost control](#cost-control)). Under the $0.13 frozen tolerance.
- **Prompt-cache saving: ~$0.47 net (~10%) per run** — **synthetic** (mock mode
  invents the read/write split; labeled as such in the report and dashboard). A
  real figure needs a live API run, still blocked on Console credit.

- **No market-data feed.** Agents get facts through web search, which is good
  for filings, news and reported financials but can return stale prices. Agents
  are instructed to date every price. For live quotes or clean fundamentals,
  add a data source or drop a CSV into the workspace and tell the agents about it.
- **Agents can still be wrong together.** The bear-team and fact-checker exist to
  reduce correlated error, not eliminate it. Treat the memo as a starting point
  for your own work.

## Extending it

The engine in `swarm.py` is mission-agnostic — bus, workspace, ledger, and the
turn loop know nothing about stocks. To repurpose it, edit `roster.py`: change
`GLOBAL_RULES`, the `AgentSpec` list, and `mission_block()`. The same 16-agent
machinery runs a code audit, a due-diligence review, or a writers' room.
