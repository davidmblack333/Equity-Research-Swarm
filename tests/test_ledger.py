"""Ledger admission-control tests.

The reserve-then-commit ceiling is the project's central engineering claim, so
it gets the hardest coverage: concurrency, leak-on-exception, exact cost
arithmetic, and the estimate-vs-actual property that makes strict mode safe.
"""
import asyncio

import pytest

from swarm import PRICING, Config, DIRECTOR_NAME, Ledger, build_swarm


class Usage:
    """Stand-in for the anthropic SDK usage object."""

    def __init__(self, i=0, o=0, cr=0, cw=0):
        self.input_tokens = i
        self.output_tokens = o
        self.cache_read_input_tokens = cr
        self.cache_creation_input_tokens = cw


# 1 -- ceiling holds under concurrency ---------------------------------------
async def test_ceiling_holds_under_concurrency():
    """200 concurrent try_reserve calls against a budget that permits exactly 8.

    A naive "read spent, then spend" design lets concurrent callers all observe
    the same pre-spend total and proceed together, overshooting the cap. The
    reserve-under-lock invariant admits exactly floor(budget / est) and no more.
    """
    led = Ledger(2.0, "claude-opus-5")
    est = 0.25  # exact in binary; budget / est == 8 exactly
    results = await asyncio.gather(*[led.try_reserve(est) for _ in range(200)])
    assert led.spent + led.reserved <= led.budget + 1e-9   # never overshoots
    assert sum(results) == int(led.budget / est) == 8
    assert led.reserved == pytest.approx(8 * est)
    assert led.refused == 200 - 8


# 2 -- reservations are released ---------------------------------------------
async def test_reservation_released():
    led = Ledger(2.0, "claude-opus-5")
    assert await led.try_reserve(1.5)
    assert led.reserved == pytest.approx(1.5)
    await led.release(1.5)
    assert led.reserved == 0.0
    assert await led.try_reserve(1.5)          # the freed room is reusable


# 3 -- release on exception --------------------------------------------------
async def test_reservation_released_on_exception(tmp_path):
    """Swarm.call_model releases in a finally. If the inner call raises, the
    reservation must still be freed -- otherwise the leak silently strangles the
    run as phantom reservations accrete against the ceiling."""
    sw = build_swarm("tickers", "NVDA,COST", None, Config(mock=True), str(tmp_path))
    agent = sw.agents[DIRECTOR_NAME]

    async def boom(_agent):
        raise RuntimeError("kaboom")

    sw._call_model_inner = boom
    with pytest.raises(RuntimeError):
        await sw.call_model(agent)
    assert sw.ledger.reserved == 0.0
    assert await sw.ledger.try_reserve(0.01)   # a later call can still proceed


# 4 -- refusal accounting ----------------------------------------------------
async def test_refused_call_does_not_reserve():
    led = Ledger(0.10, "claude-opus-5")
    assert not await led.try_reserve(0.20)
    assert led.refused == 1
    assert led.reserved == 0.0


# 5 -- cost arithmetic -------------------------------------------------------
async def test_cost_arithmetic():
    """cache writes bill at 1.25x input rate, cache reads at 0.10x."""
    led = Ledger(100.0, "claude-opus-5")
    pin, pout = PRICING["claude-opus-5"]           # (5, 25)
    cost = await led.record("a", "claude-opus-5", Usage(i=1000, o=1000, cr=1000, cw=1000))
    expected = (1000 * pin + 1000 * pin * 1.25 + 1000 * pin * 0.10 + 1000 * pout) / 1_000_000
    assert cost == pytest.approx(expected)
    assert cost == pytest.approx(0.03675)
    assert led.spent == pytest.approx(0.03675)
    assert led.cache_reads == 1000 and led.cache_writes == 1000


# 5b -- cache savings counterfactual ----------------------------------------
async def test_cache_savings_matches_record_counterfactual():
    """cache_savings must equal (no-cache cost) - (actual cost), where the
    no-cache counterfactual bills every cached token at the full input rate."""
    led = Ledger(1e9, "claude-opus-5")
    pin, pout = PRICING["claude-opus-5"]
    u = Usage(i=1000, o=1000, cr=1000, cw=1000)
    actual = await led.record("a", "claude-opus-5", u)
    # counterfactual: reads + writes rebilled as ordinary full-rate input
    no_cache = (1000 * pin + (1000 + 1000) * pin + 1000 * pout) / 1_000_000
    gross, overhead, net = led.cache_savings
    assert gross == pytest.approx(1000 * pin * 0.90 / 1_000_000)
    assert overhead == pytest.approx(1000 * pin * 0.25 / 1_000_000)
    assert net == pytest.approx(no_cache - actual)
    assert net == pytest.approx(0.00325)


# 5c -- web_search cost folded into spend -----------------------------------
async def test_web_search_cost_folded_into_spend():
    """Server-side web_search is billed per request outside the token counts;
    it must be folded into spent so admission control sees it."""
    led = Ledger(1e9, "claude-opus-5", search_price_usd=0.01)
    pin, pout = PRICING["claude-opus-5"]

    class _STU:
        web_search_requests = 3

    class _U:
        input_tokens = 1000
        output_tokens = 1000
        cache_read_input_tokens = 0
        cache_creation_input_tokens = 0
        server_tool_use = _STU()

    token_cost = (1000 * pin + 1000 * pout) / 1_000_000
    cost = await led.record("a", "claude-opus-5", _U())
    assert led.searches == 3
    assert led.search_spend == pytest.approx(0.03)
    assert cost == pytest.approx(token_cost + 0.03)
    assert led.spent == pytest.approx(token_cost + 0.03)   # admission will now see it


async def test_no_search_usage_bills_zero():
    led = Ledger(1e9, "claude-opus-5")
    await led.record("a", "claude-opus-5", Usage(i=100, o=100))  # no server_tool_use attr
    assert led.searches == 0 and led.search_spend == 0.0


# 6 -- EWMA convergence ------------------------------------------------------
async def test_ewma_converges():
    led = Ledger(1e9, "claude-opus-5")
    assert led._avg_out == 1500.0
    await led.record("a", "claude-opus-5", Usage(o=3000))
    assert led._avg_out == pytest.approx(1500 * 0.8 + 3000 * 0.2)   # 1800, the 0.8/0.2 blend
    for _ in range(100):
        await led.record("a", "claude-opus-5", Usage(o=3000))
    assert led._avg_out == pytest.approx(3000, abs=1.0)            # converges to observed


# 7 -- boundary properties ---------------------------------------------------
@pytest.mark.parametrize("spent,expected", [(0.79, False), (0.80, True), (0.81, True), (1.0, True)])
def test_pressured_boundary(spent, expected):
    led = Ledger(1.0, "claude-opus-5")
    led.spent = spent
    assert led.pressured is expected            # exactly 80% is pressured


@pytest.mark.parametrize("spent,expected", [(0.99, False), (1.0, True), (1.5, True)])
def test_exhausted_boundary(spent, expected):
    led = Ledger(1.0, "claude-opus-5")
    led.spent = spent
    assert led.exhausted is expected


@pytest.mark.parametrize("spent,expected", [(0.3, 0.7), (1.0, 0.0), (1.5, 0.0)])
def test_remaining(spent, expected):
    led = Ledger(1.0, "claude-opus-5")
    led.spent = spent
    assert led.remaining == pytest.approx(expected)


def test_starved_is_mode_aware():
    # strict reserves output at max_tokens, so one reservation (~$0.41) already
    # exceeds a $0.40 budget: starved.
    strict = Ledger(0.40, "claude-opus-5", reservation_mode="strict", max_tokens=16000)
    assert strict.starved is True
    assert Ledger(5.0, "claude-opus-5", reservation_mode="strict", max_tokens=16000).starved is False
    # calibrated's floor is EWMA-sized and far smaller, so the same $0.40 is fine.
    assert Ledger(0.40, "claude-opus-5", reservation_mode="calibrated").starved is False


# 8 -- estimate vs actual: the property that carries the ceiling claim -------
async def test_strict_reservation_bounds_actual_calibrated_neednt():
    """For a call in the mock's token regime (output well under max_tokens),
    strict's reservation is >= the call's actual cost, so admission control
    cannot be breached. Calibrated's EWMA reservation can fall below actual --
    which is why calibrated is a tight statistical bound, not a guarantee."""
    history = [{"role": "user", "content": "hi"}]
    system = "S" * 8000
    usage = Usage(i=6000, o=4000, cr=0, cw=6000)          # a heavy mock first call
    actual = await Ledger(1e9, "claude-opus-5").record("a", "claude-opus-5", usage)

    led = Ledger(1e9, "claude-opus-5")
    strict = led.estimate(history, 16000, system=system, mode="strict")
    calibrated = led.estimate(history, 16000, system=system, mode="calibrated", margin=0.15)
    assert strict >= actual          # bounded by construction
    assert calibrated < actual       # may under-reserve
