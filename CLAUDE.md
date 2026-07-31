# stock_swarm — notes for a fresh session

Location: `C:\Users\dmblack\Desktop\files\stock_swarm`. A 16-agent concurrent
equity-research swarm on the Anthropic API. See `README.md` and the git history
for how it works; this file records only what the code cannot tell you.

## Load-bearing invariants — do NOT "optimize" these away

Each of the three looks like an inefficiency or an oversight. Each is
deliberate, and "fixing" it reintroduces a bug that was specifically closed.
If you think one should change, re-read the reason and measure first.

1. **`Swarm.call_model` runs `try_reserve` BEFORE the `api_concurrency`
   semaphore — not after.** Holding the reservation across the queue wait keeps
   `spent + reserved` high while a call waits for a slot, so admission control
   refuses earlier — the tighter, more conservative ordering. Moving `try_reserve`
   behind `async with self.sem` would leave fewer outstanding reservations,
   loosen admission, widen the overshoot tail, and lose fail-fast (an
   unaffordable call would wait for a slot only to be refused). Measured
   consequence: worst-case overshoot is governed by active-agent count, not
   `api_concurrency` — and is invariant to `--concurrency`. Keep the ordering.
   (There is a comment at the call site saying the same thing.)

2. **`bench_baseline.json` is frozen on purpose; the calibrated tolerance must
   never be computed from the run being gated.** `bench.py` gates calibrated
   overshoot on `max($0.05, 2 × frozen_p99_positive_per_call_error)`, where the
   p99 is read from the committed `bench_baseline.json`. If you instead recompute
   it from the current run, a regression that inflates estimation error inflates
   the threshold with it, and the gate can never trip. Re-baselining
   (`python bench.py --baseline`) is a deliberate, reviewed commit — never
   automatic. The current run's p99 is reported alongside, and >50% drift warns;
   that warning is the signal to re-baseline on purpose, not to widen the gate.

3. **The mock client's token jitter is independent of what `estimate()`
   inspects — deliberately.** `_MockMessages` draws input/output/cache tokens
   from a seeded RNG unrelated to the request size. That independence is what
   makes the benchmark a real test of the estimator: it stresses the gap between
   predicted and actual cost. Deriving the mock's tokens from request size would
   make the mock agree with the estimator's blind spot and *hide* the
   under-reservation defect instead of catching it. Do not "make the mock
   realistic" by coupling its counts to the history/system size.

## Live-API validation is still pending

All benchmark and cache-savings figures are **mock-mode** numbers. Mock proves
the ceiling invariant (strict: 0 breaches; calibrated: bounded overshoot);
`--real` proves the estimator is calibrated against actual billing. Real runs
are blocked on **Anthropic Console credit**: Messages API usage is a separate
billing surface from Claude subscription usage credits, so a working
`ant auth login` / subscription does not fund `--real`. Until credit is added,
treat the cache-savings dollar figure as **synthetic** (the mock invents the
read/write split) — it is labeled as such in the report, dashboard, and README.
