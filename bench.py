#!/usr/bin/env python
"""Benchmark the spending ceiling across a budget x concurrency grid.

    python bench.py --budgets 0.25,0.50,1.00,2.50 --trials 20
    python bench.py --baseline          # (re)freeze the tolerance -- reviewed commit only
    python bench.py --real --trials 3   # calibrate the estimator against the live API

For each (mode, budget, concurrency) cell it runs `--trials` mock swarms with
seeds 0..trials-1 and records final ledger.spent. It prints, per cell, mean /
min / max spend, worst-case overshoot in dollars and percent, mean budget
utilization, and refused-call count, then writes the raw results to
bench_results.json.

Ceiling policy (see README "Cost control"):
  * strict is a HARD invariant: any breach at any budget or concurrency exits
    non-zero. This doubles as a regression check.
  * calibrated is gated on an ABSOLUTE dollar tolerance. Worst-case overshoot is
    invariant to both budget and concurrency -- it is bounded by a single
    uncancelled under-reservation, because conservative estimates make per-call
    errors predominantly negative and they cancel in aggregate. The tolerance is
    2 x the p99 of POSITIVE per-call estimation error, FROZEN in
    bench_baseline.json (not recomputed from the run being gated -- otherwise a
    regression that inflated estimation error would inflate the threshold with
    it and never trip). A floor keeps it from collapsing to zero.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import swarm as S

HERE = Path(__file__).parent
BASELINE_FILE = HERE / "bench_baseline.json"
RESULTS_FILE = HERE / "bench_results.json"
TOLERANCE_FLOOR_USD = 0.05
TOLERANCE_K = 2.0
DRIFT_WARN = 0.50            # warn if current p99 drifts >50% from the frozen baseline

# --------------------------------------------------------------------------
# Per-call (estimate, actual) instrumentation -- lets us measure the positive
# estimation error that bounds overshoot. Paired per agent (an agent's calls
# are sequential), so it is robust to cross-agent concurrency.
# --------------------------------------------------------------------------

_est_log: dict[str, list[float]] = {}
_rec_log: dict[str, list[float]] = {}


def _install_probes() -> None:
    orig_call = S.Swarm.call_model
    orig_record = S.Ledger.record

    async def wrapped_call(self, agent):
        est = self.ledger.estimate(
            agent.history, self.cfg.max_tokens, system=agent.system,
            mode=self.cfg.reservation_mode, margin=self.cfg.reservation_margin)
        _est_log.setdefault(agent.name, []).append(est)
        resp = await orig_call(self, agent)
        if resp is None:                      # refused/errored: no record pairs with it
            _est_log[agent.name].pop()
        return resp

    async def wrapped_record(self, agent, model, usage):
        cost = await orig_record(self, agent, model, usage)
        _rec_log.setdefault(agent, []).append(cost)
        return cost

    S.Swarm.call_model = wrapped_call
    S.Ledger.record = wrapped_record


# --------------------------------------------------------------------------
# Stats helpers
# --------------------------------------------------------------------------

def percentile(data: list[float], q: float) -> float:
    if not data:
        return 0.0
    s = sorted(data)
    k = (len(s) - 1) * q / 100.0
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=HERE,
                              capture_output=True, text=True).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


# --------------------------------------------------------------------------
# Running one swarm
# --------------------------------------------------------------------------

def run_one(seed: int, budget: float, conc: int, mode: str, mock: bool = True) -> dict:
    _est_log.clear()
    _rec_log.clear()
    cfg = S.Config(budget_usd=budget, mock=mock, mock_latency=0.0, mock_seed=seed,
                   reservation_mode=mode, api_concurrency=conc, max_minutes=10)
    sw = S.build_swarm("tickers", "NVDA,COST", None, cfg, tempfile.mkdtemp())
    ctx = contextlib.redirect_stdout(io.StringIO()) if mock else contextlib.nullcontext()
    with ctx:
        asyncio.run(sw.run())
    pos_err = []
    for name, ests in _est_log.items():
        for e, a in zip(ests, _rec_log.get(name, [])):
            if a - e > 0:
                pos_err.append(a - e)
    return {"seed": seed, "budget": budget, "conc": conc, "mode": mode,
            "spent": sw.ledger.spent, "refused": sw.ledger.refused,
            "calls": sw.ledger.calls, "pos_err": pos_err}


def measure_grid(budgets, concurrencies, trials, modes, mock=True):
    cells = {}
    all_pos_err = []
    for mode in modes:
        for b in budgets:
            for c in concurrencies:
                spends, refs = [], []
                for s in range(trials):
                    r = run_one(s, b, c, mode, mock=mock)
                    spends.append(r["spent"])
                    refs.append(r["refused"])
                    all_pos_err += r["pos_err"]
                worst = max(x - b for x in spends)
                cells[(mode, b, c)] = {
                    "mean": sum(spends) / len(spends),
                    "min": min(spends),
                    "max": max(spends),
                    "worst_overshoot_usd": worst,
                    "worst_overshoot_pct": worst / b * 100 if b else 0.0,
                    "util_mean_pct": sum(min(x, b) for x in spends) / len(spends) / b * 100 if b else 0.0,
                    "refused_mean": sum(refs) / len(refs),
                }
    return cells, all_pos_err


# --------------------------------------------------------------------------
# Baseline (frozen tolerance) management
# --------------------------------------------------------------------------

def cmd_baseline(args) -> int:
    print("Measuring baseline p99 of positive per-call estimation error (mock)...")
    _install_probes()
    budgets = [0.50, 1.00, 2.00]
    concurrencies = [1, 6, 16]
    _, pos_err = measure_grid(budgets, concurrencies, args.trials, ["calibrated"])
    p99 = percentile(pos_err, 99)
    payload = {
        "baseline_p99_positive_usd": round(p99, 6),
        "measured_at_commit": git_sha(),
        "measured_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "trials": args.trials,
        "budgets": budgets,
        "concurrencies": concurrencies,
        "n_positive_errors": len(pos_err),
        "note": ("Frozen tolerance input for bench.py's calibrated gate. Re-freeze "
                 "ONLY as a deliberate, reviewed commit -- never automatically."),
    }
    BASELINE_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"  p99(positive per-call error) = ${p99:.5f}  over {len(pos_err)} under-reservations")
    print(f"  tolerance = max(${TOLERANCE_FLOOR_USD:.2f}, {TOLERANCE_K:g} x ${p99:.5f}) "
          f"= ${max(TOLERANCE_FLOOR_USD, TOLERANCE_K * p99):.5f}")
    print(f"  wrote {BASELINE_FILE.name} (commit {payload['measured_at_commit'][:9]})")
    return 0


def load_baseline() -> dict | None:
    if not BASELINE_FILE.exists():
        return None
    try:
        return json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


# --------------------------------------------------------------------------
# Main benchmark
# --------------------------------------------------------------------------

def cmd_bench(args) -> int:
    budgets = [float(x) for x in args.budgets.split(",") if x.strip()]
    concurrencies = [int(x) for x in args.concurrency.split(",") if x.strip()]
    modes = ["strict", "calibrated"]
    mock = not args.real

    if args.real:
        if not S.have_credentials():
            print("--real needs Anthropic credentials (ANTHROPIC_API_KEY or `ant auth login`).")
            return 2
        n_runs = len(modes) * len(budgets) * len(concurrencies) * args.trials
        est_max = args.trials * sum(budgets) * len(concurrencies) * len(modes)
        print(f"\n  {S.C.BOLD}--real makes live API calls.{S.C.RESET}")
        print(f"  {n_runs} runs (2 modes x {len(budgets)} budgets x {len(concurrencies)} "
              f"concurrencies x {args.trials} trials).")
        print(f"  Upper-bound spend if every run hit its ceiling: ~${est_max:.2f} "
              f"(actual will be less; calibrated lands near budget, strict well under).")
        if input("  Type 'yes' to proceed: ").strip().lower() != "yes":
            print("  aborted.")
            return 1

    baseline = load_baseline()
    if baseline is None:
        print(f"No {BASELINE_FILE.name}. Run `python bench.py --baseline` first "
              "(and commit it) so the calibrated tolerance is frozen.")
        return 2
    frozen_p99 = baseline["baseline_p99_positive_usd"]
    tolerance = max(TOLERANCE_FLOOR_USD, TOLERANCE_K * frozen_p99)

    _install_probes()
    print(f"\n{S.C.BOLD}Ceiling benchmark{S.C.RESET}  "
          f"{'(MOCK)' if mock else '(REAL)'}  trials={args.trials}")
    print(f"budgets={budgets}  concurrencies={concurrencies}")
    print(f"frozen tolerance = max(${TOLERANCE_FLOOR_USD:.2f}, {TOLERANCE_K:g}x"
          f"${frozen_p99:.5f}) = ${tolerance:.4f}  "
          f"[baseline @ {baseline['measured_at_commit'][:9]}]")
    print("-" * 92)

    cells, pos_err = measure_grid(budgets, concurrencies, args.trials, modes, mock=mock)
    cur_p99 = percentile(pos_err, 99)

    hdr = f"{'mode':<11}{'budget':>8}{'conc':>6}{'mean':>9}{'max':>9}" \
          f"{'over$':>10}{'over%':>9}{'util%':>8}{'refused':>9}"
    print(hdr)
    for mode in modes:
        for b in budgets:
            for c in concurrencies:
                d = cells[(mode, b, c)]
                flag = ""
                if mode == "strict" and d["worst_overshoot_usd"] > 1e-9:
                    flag = f"  {S.C.RED}STRICT BREACH{S.C.RESET}"
                elif mode == "calibrated" and d["worst_overshoot_usd"] > tolerance:
                    flag = f"  {S.C.RED}OVER TOLERANCE{S.C.RESET}"
                print(f"{mode:<11}{b:>8.2f}{c:>6}{d['mean']:>9.4f}{d['max']:>9.4f}"
                      f"{d['worst_overshoot_usd']:>+10.4f}{d['worst_overshoot_pct']:>+8.1f}%"
                      f"{d['util_mean_pct']:>7.1f}%{d['refused_mean']:>9.1f}{flag}")

    # ---- invariance / profile ----
    # Concurrency-invariance is the real claim: at a fixed budget, overshoot is
    # identical across --concurrency (spread ~0), because try_reserve precedes
    # the semaphore. Budget is NOT flat -- it is a hump (zero when the ceiling
    # binds pre-fan-out, a peak mid-budget, zero again once the swarm finishes
    # before the ceiling binds) -- so report the profile, do not fit it to ~0.
    print("-" * 92)
    prof = {b: cells[("calibrated", b, concurrencies[0])]["worst_overshoot_usd"] for b in budgets}
    conc_spread = max(
        max(cells[("calibrated", b, c)]["worst_overshoot_usd"] for c in concurrencies)
        - min(cells[("calibrated", b, c)]["worst_overshoot_usd"] for c in concurrencies)
        for b in budgets)
    peak_b = max(prof, key=prof.get)
    peak_v = prof[peak_b]
    invariance = {"conc_spread_usd": conc_spread, "budget_profile": prof,
                  "peak_overshoot_usd": peak_v, "peak_budget": peak_b}
    print("invariance / profile (calibrated worst overshoot $):")
    print(f"  across concurrency: max spread at a fixed budget = ${conc_spread:.5f}  "
          f"(0 => invariant to --concurrency)")
    print(f"  across budget: a hump, not flat -- peak ${peak_v:+.4f} at ${peak_b:.2f}")
    print("    profile  " + "  ".join(f"${b:.2f}={prof[b]:+.4f}" for b in budgets))
    print(f"  current p99(positive per-call error) = ${cur_p99:.5f}   frozen = ${frozen_p99:.5f}")

    drift = abs(cur_p99 - frozen_p99) / frozen_p99 if frozen_p99 else 0.0
    if drift > DRIFT_WARN:
        print(f"  {S.C.YELLOW}{S.C.BOLD}WARNING{S.C.RESET} current p99 drifts "
              f"{drift*100:.0f}% from baseline (>{DRIFT_WARN*100:.0f}%). "
              f"Re-baseline deliberately (reviewed commit), do not ignore.")

    # ---- gate ----
    strict_breaches = [(b, c, cells[("strict", b, c)]["worst_overshoot_usd"])
                       for b in budgets for c in concurrencies
                       if cells[("strict", b, c)]["worst_overshoot_usd"] > 1e-9]
    cal_over = [(b, c, cells[("calibrated", b, c)]["worst_overshoot_usd"])
                for b in budgets for c in concurrencies
                if cells[("calibrated", b, c)]["worst_overshoot_usd"] > tolerance]

    ok = not strict_breaches and not cal_over
    _write_results(cells, budgets, concurrencies, modes, tolerance, frozen_p99,
                   cur_p99, drift, invariance, strict_breaches, cal_over, ok, mock)

    print("-" * 92)
    if strict_breaches:
        print(f"{S.C.RED}{S.C.BOLD}FAIL{S.C.RESET} strict breached the ceiling: {strict_breaches}")
    if cal_over:
        print(f"{S.C.RED}{S.C.BOLD}FAIL{S.C.RESET} calibrated exceeded ${tolerance:.4f}: {cal_over}")
    if ok:
        print(f"{S.C.GREEN}{S.C.BOLD}PASS{S.C.RESET} strict never breached; "
              f"calibrated within ${tolerance:.4f}. Wrote {RESULTS_FILE.name}.")
    return 0 if ok else 1


def _write_results(cells, budgets, concurrencies, modes, tolerance, frozen_p99,
                   cur_p99, drift, invariance, strict_breaches, cal_over, ok, mock):
    payload = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": git_sha(),
        "mock": mock,
        "budgets": budgets,
        "concurrencies": concurrencies,
        "tolerance_usd": tolerance,
        "frozen_p99_usd": frozen_p99,
        "current_p99_usd": cur_p99,
        "p99_drift_frac": drift,
        "invariance": invariance,
        "pass": ok,
        "strict_breaches": strict_breaches,
        "calibrated_over_tolerance": cal_over,
        "cells": [{"mode": m, "budget": b, "concurrency": c, **cells[(m, b, c)]}
                  for m in modes for b in budgets for c in concurrencies],
    }
    RESULTS_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Benchmark the swarm's spending ceiling.")
    p.add_argument("--budgets", default="0.25,0.50,1.00,2.50",
                   help="Comma-separated USD ceilings to grid (default 0.25,0.50,1.00,2.50)")
    p.add_argument("--concurrency", default="1,6,16",
                   help="Comma-separated api_concurrency values to grid (default 1,6,16)")
    p.add_argument("--trials", type=int, default=20, help="Seeds 0..trials-1 per cell (default 20)")
    p.add_argument("--baseline", action="store_true",
                   help="(Re)measure and freeze the tolerance to bench_baseline.json. Reviewed commit only.")
    p.add_argument("--real", action="store_true",
                   help="Run against the live API (small --trials), with a confirmation prompt.")
    args = p.parse_args(argv)

    S._enable_ansi()
    if args.baseline:
        return cmd_baseline(args)
    if args.real and args.trials == 20:
        args.trials = 3        # sane small default for costly real runs
    return cmd_bench(args)


if __name__ == "__main__":
    sys.exit(main())
