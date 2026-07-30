"""End-to-end mock-mode runs: the ceiling holds, runs reproduce, the loop guard
bites, and the swarm always terminates in a clean terminal state. No network."""
import asyncio
import tempfile

import pytest

import swarm as S
from swarm import Config, DIRECTOR_NAME, Envelope, PRICING, build_swarm


async def _run(cfg, out):
    sw = build_swarm("tickers", "NVDA,COST", None, cfg, str(out))
    await asyncio.wait_for(sw.run(), timeout=60)     # never hang the suite
    return sw


def _strict_floor_budget():
    """Smallest budget at which a strict run can admit a call, derived from
    config + pricing so the test does not rot when max_tokens or prices change."""
    cfg = Config()
    pin, pout = PRICING[cfg.model]
    sw = build_swarm("tickers", "NVDA,COST", None, Config(mock=True), tempfile.mkdtemp())
    sys_tokens = len(next(iter(sw.agents.values())).system) / 3.5
    return (cfg.max_tokens * pout + sys_tokens * pin) / 1_000_000


async def test_strict_never_over_and_does_work(tmp_path):
    """Never-over AND non-vacuous: assert work actually happened, so a future
    regression where strict admits nothing cannot pass silently."""
    budget = 4 * _strict_floor_budget()
    sw = await _run(Config(mock=True, mock_seed=1, mock_latency=0.0,
                           reservation_mode="strict", budget_usd=budget), tmp_path)
    assert sw.ledger.spent <= budget                 # never over
    assert sw.ledger.calls > 0                        # calls were actually made
    assert len(sw.ws.listing()) > 0                   # at least one artifact filed


@pytest.mark.parametrize("seed", [3, 7])
async def test_strict_never_over_various_budgets(tmp_path, seed):
    floor = _strict_floor_budget()
    for mult in (2, 4, 8):
        sw = await _run(Config(mock=True, mock_seed=seed, mock_latency=0.0,
                               reservation_mode="strict", budget_usd=mult * floor),
                        tmp_path / f"s{seed}_{mult}")
        assert sw.ledger.spent <= mult * floor


async def test_strict_below_floor_exits_on_starvation(tmp_path):
    """Below one strict reservation nothing is affordable. The run must exit
    promptly on budget starvation -- not idle through nudges to the wall clock."""
    sw = await _run(Config(mock=True, mock_seed=1, mock_latency=0.0,
                           reservation_mode="strict", budget_usd=0.40, max_minutes=45),
                    tmp_path)
    assert sw.ledger.spent == 0.0
    assert sw.ledger.calls == 0
    assert "budget" in sw.stop_reason.lower()
    assert (sw.ended_at - sw.started) < 10            # not the 45-minute timeout


async def test_same_seed_same_spend(tmp_path):
    a = await _run(Config(mock=True, mock_seed=7, mock_latency=0.0), tmp_path / "a")
    b = await _run(Config(mock=True, mock_seed=7, mock_latency=0.0), tmp_path / "b")
    assert a.ledger.spent == b.ledger.spent


async def test_terminates_with_reason(tmp_path):
    sw = await _run(Config(mock=True, mock_seed=1, mock_latency=0.0, budget_usd=5.0), tmp_path)
    assert sw.done.is_set()
    assert sw.stop_reason and sw.stop_reason != "unknown"


async def test_all_agents_end_terminal(tmp_path):
    sw = await _run(Config(mock=True, mock_seed=1, mock_latency=0.0, budget_usd=5.0), tmp_path)
    for a in sw.agents.values():
        assert a.status not in ("thinking", "tool", "queued"), (a.name, a.status)


async def test_loop_guard_blocks_repeated_call(tmp_path):
    """An identical tool call is refused after two repeats."""

    class _RepeatMessages:
        async def create(self, **kw):
            return S._MockResponse(
                [S._MockBlock(type="tool_use", id="fixed", name="list_artifacts", input={})],
                usage=S._MockUsage(1000, 100, 0, 1000))

    class _RepeatClient:
        def __init__(self):
            self.beta = type("B", (), {"messages": _RepeatMessages()})()

    cfg = Config(mock=True, budget_usd=100.0, max_tool_rounds=6, mock_latency=0.0)
    sw = build_swarm("tickers", "NVDA,COST", None, cfg, str(tmp_path))
    sw.client = _RepeatClient()
    agent = sw.agents[DIRECTOR_NAME]
    await asyncio.wait_for(
        sw.take_turn(agent, [Envelope("OPERATOR", agent.name, "s", "b", "system")]),
        timeout=30)
    blocked = any(
        m["role"] == "user" and isinstance(m["content"], list) and any(
            isinstance(b, dict) and b.get("is_error") and "Blocked" in str(b.get("content", ""))
            for b in m["content"])
        for m in agent.history)
    assert blocked
