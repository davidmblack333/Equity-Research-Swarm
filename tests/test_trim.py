"""Agent.trim must drop whole oldest rounds and never orphan a tool_result
from its tool_use, or the next API call 400s on a malformed history."""
import random

import pytest

from swarm import Agent


class _H:
    """Minimal carrier so we can exercise Agent.trim without a full Agent."""

    trim = Agent.trim

    def __init__(self, history):
        self.history = history


def _blocks(msg):
    c = msg.get("content")
    return c if isinstance(c, list) else []


def _btype(b):
    return b.get("type") if isinstance(b, dict) else getattr(b, "type", None)


def assert_pairs_intact(history):
    """Every tool_use id has a matching tool_result and vice versa."""
    uses, results = set(), set()
    for m in history:
        for b in _blocks(m):
            if _btype(b) == "tool_use":
                uses.add(b["id"] if isinstance(b, dict) else b.id)
            elif _btype(b) == "tool_result":
                results.add(b["tool_use_id"] if isinstance(b, dict) else b.tool_use_id)
    assert uses == results, f"orphaned pairs: uses={uses} results={results}"


def _opens_mid_pair(history):
    """True if history[1] is a user message carrying tool_result blocks -- i.e.
    the surviving history opens in the middle of a tool exchange."""
    if len(history) < 2:
        return False
    m = history[1]
    return m["role"] == "user" and any(_btype(b) == "tool_result" for b in _blocks(m))


def make_history(rng):
    """A valid multi-turn history: an anchor, then turns of one or more tool
    round-trips (with 1-2 parallel calls each) closed by an assistant message."""
    h = [{"role": "user", "content": "anchor mandate"}]
    tid = 0
    for t in range(rng.randint(1, 6)):
        h.append({"role": "user", "content": f"inbound {t}"})            # round start
        for _ in range(rng.randint(1, 3)):
            tid += 1
            n = rng.randint(1, 2)
            h.append({"role": "assistant",
                      "content": [{"type": "tool_use", "id": f"t{tid}_{k}",
                                   "name": "x", "input": {}} for k in range(n)]})
            h.append({"role": "user",
                      "content": [{"type": "tool_result", "tool_use_id": f"t{tid}_{k}",
                                   "content": "ok"} for k in range(n)]})
        h.append({"role": "assistant", "content": [{"type": "text", "text": "done"}]})
    return h


def test_no_orphan_and_no_mid_pair_open():
    a = _H(make_history(random.Random(1)))
    a.trim(keep=6)
    assert not _opens_mid_pair(a.history)
    assert_pairs_intact(a.history)


def test_history0_preserved():
    h = make_history(random.Random(2))
    a = _H(list(h))
    a.trim(keep=5)
    assert a.history[0] is h[0]


def test_shorter_than_keep_is_noop():
    h = [{"role": "user", "content": "anchor"},
         {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}]
    a = _H(list(h))
    a.trim(keep=40)
    assert a.history == h


def test_no_cut_point_left_unchanged():
    """A history with no round-start after index 0 has no safe cut point; trim
    must leave it whole rather than slice through a tool pair."""
    h = [{"role": "user", "content": "anchor"}]
    for i in range(10):
        h.append({"role": "assistant",
                  "content": [{"type": "tool_use", "id": f"t{i}", "name": "x", "input": {}}]})
        h.append({"role": "user",
                  "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "ok"}]})
    a = _H(list(h))
    a.trim(keep=5)
    assert a.history == h              # unchanged, not corrupted
    assert_pairs_intact(a.history)


@pytest.mark.parametrize("seed", range(100))
def test_pairs_intact_after_trim_property(seed):
    rng = random.Random(seed)
    h = make_history(rng)
    assert_pairs_intact(h)                       # sanity: the generator is valid
    a = _H(list(h))
    a.trim(keep=rng.randint(2, max(2, len(h))))
    assert a.history[0] == h[0]
    assert not _opens_mid_pair(a.history)
    assert_pairs_intact(a.history)
