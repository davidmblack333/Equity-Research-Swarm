"""The 80% wrap-up notice must be delivered whether or not the model accepts a
mid-conversation system-role message: as a system message where supported,
inlined into the user turn where not -- including a 400-at-runtime fallback."""
import anthropic
import httpx
import pytest

import swarm as S
from swarm import Config, DIRECTOR_NAME, Envelope, WRAP_UP_NOTICE, build_swarm


class _OneShotMessages:
    async def create(self, **kw):
        return S._MockResponse([S._MockBlock(type="text", text="ok")], "end_turn",
                               usage=S._MockUsage(500, 100, 0, 500))


class _OneShotClient:
    def __init__(self):
        self.beta = type("B", (), {"messages": _OneShotMessages()})()


class _RejectOnceMessages:
    """400s the first time it sees a system-role message, then succeeds."""

    def __init__(self):
        self.calls = 0
        self.saw_system_after_reject = None

    async def create(self, **kw):
        self.calls += 1
        has_system = any(isinstance(m, dict) and m.get("role") == "system"
                         for m in kw["messages"])
        if has_system and self.calls == 1:
            req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.BadRequestError(
                "messages: a system message is not supported by this model",
                response=httpx.Response(400, request=req), body=None)
        self.saw_system_after_reject = has_system
        return S._MockResponse([S._MockBlock(type="text", text="ok")], "end_turn",
                               usage=S._MockUsage(500, 100, 0, 500))


class _RejectOnceClient:
    def __init__(self):
        self.messages = _RejectOnceMessages()
        self.beta = type("B", (), {"messages": self.messages})()


class _RejectThinkingMessages:
    """400s the first time it sees an adaptive-thinking request, then succeeds."""

    def __init__(self):
        self.calls = 0
        self.saw_thinking_after_reject = None

    async def create(self, **kw):
        self.calls += 1
        has_thinking = "thinking" in kw
        if has_thinking and self.calls == 1:
            req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.BadRequestError(
                "adaptive thinking is not supported on this model",
                response=httpx.Response(400, request=req), body=None)
        self.saw_thinking_after_reject = has_thinking
        return S._MockResponse([S._MockBlock(type="text", text="ok")], "end_turn",
                               usage=S._MockUsage(500, 100, 0, 500))


class _RejectThinkingClient:
    def __init__(self):
        self.messages = _RejectThinkingMessages()
        self.beta = type("B", (), {"messages": self.messages})()


async def test_400_on_thinking_degrades_and_retries(tmp_path):
    """A model that rejects adaptive thinking (e.g. Haiku 4.5) must not lose
    every turn: drop thinking, retry once, and stay dropped for the run."""
    cfg = Config(mock=True, mock_latency=0.0, budget_usd=5.0, model="claude-haiku-4-5")
    sw = build_swarm("tickers", "NVDA,COST", None, cfg, str(tmp_path))
    client = _RejectThinkingClient()
    sw.client = client
    agent = sw.agents[DIRECTOR_NAME]
    await sw.take_turn(agent, [Envelope("OPERATOR", agent.name, "s", "b", "system")])
    assert sw.thinking_ok is False                       # flipped by the 400
    assert client.messages.calls == 2                    # rejected once, retried once
    assert client.messages.saw_thinking_after_reject is False  # retry carried no thinking
    assert any(m.get("role") == "assistant" for m in agent.history)  # turn completed


class _RejectThinkingThenEffortMessages:
    """400s on adaptive thinking, then on the effort param, then succeeds --
    the real Haiku sequence. The degrade loop must strip both and complete."""

    def __init__(self):
        self.calls = 0

    async def create(self, **kw):
        self.calls += 1
        req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
        if "thinking" in kw:
            raise anthropic.BadRequestError(
                "adaptive thinking is not supported on this model",
                response=httpx.Response(400, request=req), body=None)
        if "output_config" in kw:
            raise anthropic.BadRequestError(
                "This model does not support the effort parameter.",
                response=httpx.Response(400, request=req), body=None)
        return S._MockResponse([S._MockBlock(type="text", text="ok")], "end_turn",
                               usage=S._MockUsage(500, 100, 0, 500))


class _RejectThinkingThenEffortClient:
    def __init__(self):
        self.messages = _RejectThinkingThenEffortMessages()
        self.beta = type("B", (), {"messages": self.messages})()


async def test_two_unsupported_features_strip_in_one_loop(tmp_path):
    cfg = Config(mock=True, mock_latency=0.0, budget_usd=5.0, model="claude-haiku-4-5")
    sw = build_swarm("tickers", "NVDA,COST", None, cfg, str(tmp_path))
    client = _RejectThinkingThenEffortClient()
    sw.client = client
    agent = sw.agents[DIRECTOR_NAME]
    await sw.take_turn(agent, [Envelope("OPERATOR", agent.name, "s", "b", "system")])
    assert sw.thinking_ok is False and sw.effort_ok is False   # both stripped
    assert client.messages.calls == 3                          # thinking 400, effort 400, success
    assert any(m.get("role") == "assistant" for m in agent.history)  # turn completed


def _has_system_msg(h):
    return any(isinstance(m, dict) and m.get("role") == "system" for m in h)


def _notice_inlined(h):
    return any(m.get("role") == "user" and isinstance(m.get("content"), str)
               and WRAP_UP_NOTICE in m["content"] for m in h)


def _pressured_swarm(tmp_path, model, system_messages="auto", client=None):
    cfg = Config(mock=True, mock_latency=0.0, budget_usd=1.0, model=model,
                 system_messages=system_messages)
    sw = build_swarm("tickers", "NVDA,COST", None, cfg, str(tmp_path))
    sw.ledger.spent = 0.80           # pressured (>=80%) but NOT exhausted, so the call runs
    sw.client = client or _OneShotClient()
    return sw


async def _turn(sw):
    agent = sw.agents[DIRECTOR_NAME]
    await sw.take_turn(agent, [Envelope("OPERATOR", agent.name, "s", "b", "system")])
    return agent


async def test_auto_current_model_uses_system_message(tmp_path):
    sw = _pressured_swarm(tmp_path, "claude-opus-5", "auto")
    agent = await _turn(sw)
    assert _has_system_msg(agent.history)
    assert not _notice_inlined(agent.history)


async def test_auto_old_model_inlines_notice(tmp_path):
    sw = _pressured_swarm(tmp_path, "claude-3-opus-20240229", "auto")
    agent = await _turn(sw)
    assert not _has_system_msg(agent.history)
    assert _notice_inlined(agent.history)


async def test_off_always_inlines(tmp_path):
    sw = _pressured_swarm(tmp_path, "claude-opus-5", "off")
    agent = await _turn(sw)
    assert not _has_system_msg(agent.history)
    assert _notice_inlined(agent.history)


async def test_on_forces_system_message_even_on_old_model(tmp_path):
    sw = _pressured_swarm(tmp_path, "claude-3-opus-20240229", "on")
    agent = await _turn(sw)
    assert _has_system_msg(agent.history)
    assert not _notice_inlined(agent.history)


async def test_no_notice_when_not_pressured(tmp_path):
    cfg = Config(mock=True, mock_latency=0.0, budget_usd=1.0, model="claude-opus-5")
    sw = build_swarm("tickers", "NVDA,COST", None, cfg, str(tmp_path))
    sw.client = _OneShotClient()     # spent=0 -> not pressured
    agent = await _turn(sw)
    assert not _has_system_msg(agent.history)
    assert not _notice_inlined(agent.history)


async def test_400_flips_to_inline_and_retries(tmp_path):
    """A 400 on the system-role message must not lose the turn: the run flips to
    the inline path and retries once, and stays flipped for the rest of the run."""
    client = _RejectOnceClient()
    sw = _pressured_swarm(tmp_path, "claude-opus-5", "auto", client=client)
    agent = await _turn(sw)
    assert sw.system_role_ok is False                 # flipped by the 400
    assert client.messages.calls == 2                 # rejected once, retried once
    assert client.messages.saw_system_after_reject is False   # retry carried no system msg
    assert not _has_system_msg(agent.history)         # degraded out
    assert _notice_inlined(agent.history)             # delivered inline instead
    assert any(m.get("role") == "assistant" for m in agent.history)  # turn completed
