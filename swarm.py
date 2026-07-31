"""Concurrent multi-agent equity-research swarm.

16 specialist agents run as concurrent asyncio tasks. They coordinate by
messaging each other through an in-process bus and by reading/writing a shared
artifact workspace on disk. A token ledger enforces a hard USD ceiling.

    python swarm.py --tickers NVDA,COST,ASML --budget 5
    python swarm.py --theme "grid infrastructure buildout" --budget 8
    python swarm.py --screen "S&P 500 industrials" --question "..."
    python swarm.py --tickers NVDA,COST --mock          # $0, no API calls

Output lands in ./workspace/<run-id>/, final memo at 99_RESEARCH_MEMO.md.

This produces research, not investment advice. See README.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anthropic

from roster import (
    DIRECTOR_NAME,
    ROSTER,
    AgentSpec,
    build_system_prompt,
    mission_block,
)

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

# $ per million tokens: (input, output). Cache writes bill at 1.25x input,
# cache reads at 0.1x input.
PRICING = {
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-sonnet-5": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}

FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _fallbacks_are_native() -> bool:
    """Newer SDKs type `fallbacks` directly; older ones need extra_body."""
    try:
        import inspect

        from anthropic.resources.beta.messages.messages import AsyncMessages

        return "fallbacks" in inspect.signature(AsyncMessages.create).parameters
    except Exception:
        return False


FALLBACKS_NATIVE = _fallbacks_are_native()


def _supports_mid_system(model: str) -> bool:
    """Whether a model accepts a mid-conversation `role: "system"` message.

    Current-generation models do; Claude 3.x / 2.x and the first 4-series 400 on
    it. This is a best-effort guess from the name -- a 400 at call time is the
    real backstop (see Swarm._call_model_inner), which flips the run to the
    inline-prefix path and retries.
    """
    m = model.lower()
    old_markers = ("claude-2", "claude-instant", "claude-3-", "claude-3.",
                   "-opus-4-0", "-opus-4-1", "-sonnet-4-0", "-haiku-4-0")
    return not any(k in m for k in old_markers)


@dataclass
class Config:
    model: str = "claude-opus-5"
    budget_usd: float = 5.0
    max_tokens: int = 16000
    reservation_mode: str = "calibrated"  # "strict" = reserve max_tokens out (breach-proof) | "calibrated" = EWMA + margin
    reservation_margin: float = 0.15      # calibrated-only safety margin added to each reservation
    search_price_usd: float = 0.01        # $/web_search: Anthropic bills $10 per 1,000 searches
    api_concurrency: int = 6          # simultaneous in-flight API calls
    max_turns_per_agent: int = 12     # a turn = one inbound batch worked through
    max_tool_rounds: int = 14         # tool round-trips inside a single turn
    history_messages: int = 40        # per-agent context cap before trimming
    max_minutes: float = 45.0
    idle_nudges: int = 3              # director wake-ups on quiescence before giving up
    mock: bool = False
    mock_latency: float = 0.05        # fake per-call latency, so runs are watchable
    mock_seed: int = 0                # seed for mock token jitter; fixed (not None) so a run reproduces
    fallbacks: bool = True
    system_messages: str = "auto"     # auto | on | off -- how to deliver the mid-run wrap-up notice
    verbose: bool = False


# --------------------------------------------------------------------------
# Console
# --------------------------------------------------------------------------

class C:
    RESET = "\033[0m"
    DIM = "\033[2m"
    BOLD = "\033[1m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"


AGENT_COLORS = [C.CYAN, C.GREEN, C.YELLOW, C.MAGENTA, C.BLUE]


def _enable_ansi() -> None:
    if os.name == "nt":
        try:
            import ctypes

            k = ctypes.windll.kernel32
            k.SetConsoleMode(k.GetStdHandle(-11), 7)
        except Exception:
            pass


# --------------------------------------------------------------------------
# Ledger
# --------------------------------------------------------------------------

class Ledger:
    """Tracks spend against a hard ceiling."""

    def __init__(self, budget_usd: float, model: str, *,
                 reservation_mode: str = "calibrated",
                 reservation_margin: float = 0.15,
                 max_tokens: int = 16000,
                 search_price_usd: float = 0.01):
        self.budget = budget_usd
        self.model = model
        # Admission-control parameters, needed so `starved` knows the real
        # per-call floor (strict reserves output at max_tokens, not the EWMA).
        self.reservation_mode = reservation_mode
        self.reservation_margin = reservation_margin
        self.max_tokens = max_tokens
        self.search_price_usd = search_price_usd
        self.spent = 0.0
        self.calls = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.cache_reads = 0
        self.cache_writes = 0
        self.searches = 0
        self.search_spend = 0.0
        self.by_agent: dict[str, float] = {}
        self.reserved = 0.0            # cost of calls currently in flight
        self.refused = 0               # calls blocked by admission control
        self._avg_out = 1500.0         # rolling estimate of output tokens/call
        self._lock = asyncio.Lock()

    def estimate(self, history: list[dict], max_tokens: int, *,
                 system: str = "", mode: str = "calibrated",
                 margin: float = 0.15) -> float:
        """Pre-flight cost estimate for one call, used by admission control.

        Two things this gets right that the original did not, both of which were
        measured to under-size reservations:

        1. It counts the system prompt, not just the message history. The system
           block is sent to the API separately (see `_call_model_inner`) and is
           the single largest input; omitting it under-reserved every call.
        2. It bills that cacheable system block at the cache-WRITE rate (1.25x
           pin, the multiplier record() uses for cache_creation), not a flat 1.0x.
           A reservation must bound the worst case for those tokens: the first
           call per agent -- and any call after the 5-min cache TTL lapses -- is a
           write, billed at 1.25x. Billing flat left first calls (where
           cache_creation is largest) under-reserved; that was measured to be 87%
           of all calibrated-mode overshoot. The read rate (0.10x) is deliberately
           NOT used -- reserving at it assumes a cache hit and under-reserves.

        mode:
          "strict"     -- reserve output at the full `max_tokens` ceiling. The API
                          can never emit more than that, so the reservation is >=
                          the call's actual cost and the ceiling cannot be
                          breached by construction. The cost is lower budget
                          utilization: it reserves headroom most calls will not use.
          "calibrated" -- reserve the EWMA output estimate plus `margin`. Higher
                          utilization, but a call can bill slightly above its
                          reservation, so the ceiling is a tight statistical bound
                          rather than a guarantee. bench.py measures the residual.
        """
        pin, pout = PRICING.get(self.model, PRICING["claude-opus-5"])
        sys_tok = len(system) / 3.5                 # ~3.5 chars/token
        hist_tok = len(json.dumps(history, default=str)) / 3.5
        in_cost = (sys_tok * 1.25 + hist_tok) * pin  # system billed at the cache-write rate
        if mode == "strict":
            return (in_cost + max_tokens * pout) / 1_000_000
        est_out = min(float(max_tokens), self._avg_out * 1.5 + 500)
        return (in_cost + est_out * pout) / 1_000_000 * (1.0 + margin)

    async def try_reserve(self, est: float) -> bool:
        """Admission control: refuse a call that would breach the ceiling.

        This is why the cap holds with 16 agents in flight -- checking spend
        after the fact lets concurrent calls overshoot together.
        """
        async with self._lock:
            if self.spent + self.reserved + est > self.budget:
                self.refused += 1
                return False
            self.reserved += est
            return True

    async def release(self, est: float) -> None:
        async with self._lock:
            self.reserved = max(0.0, self.reserved - est)

    async def record(self, agent: str, model: str, usage: Any) -> float:
        pin, pout = PRICING.get(model, PRICING["claude-opus-5"])
        raw_in = getattr(usage, "input_tokens", 0) or 0
        raw_out = getattr(usage, "output_tokens", 0) or 0
        c_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        c_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
        # Server-side web_search is billed by Anthropic per request, OUTSIDE the
        # token counts, at $10 per 1,000 searches = $0.01/search (Anthropic web
        # search tool pricing). Folding it into spent is what makes the ceiling
        # hold on search-heavy runs: admission control sees the accumulated
        # search spend on the next call. (Billed post-hoc from the reported
        # count -- the pre-flight estimate does not know a call will search.)
        searches = getattr(getattr(usage, "server_tool_use", None),
                           "web_search_requests", 0) or 0
        search_cost = searches * self.search_price_usd

        cost = (
            raw_in * pin
            + c_write * pin * 1.25
            + c_read * pin * 0.10
            + raw_out * pout
        ) / 1_000_000 + search_cost

        async with self._lock:
            self.spent += cost
            self.calls += 1
            self.tokens_in += raw_in
            self.tokens_out += raw_out
            self.cache_reads += c_read
            self.cache_writes += c_write
            self.searches += searches
            self.search_spend += search_cost
            self.by_agent[agent] = self.by_agent.get(agent, 0.0) + cost
            if raw_out:
                self._avg_out = self._avg_out * 0.8 + raw_out * 0.2
        return cost

    @property
    def remaining(self) -> float:
        return max(0.0, self.budget - self.spent)

    @property
    def exhausted(self) -> bool:
        return self.spent >= self.budget

    @property
    def starved(self) -> bool:
        """True when even a minimal affordable call would breach the ceiling.

        Mode-aware: `strict` reserves output at `max_tokens`, so the real
        admission floor in strict mode is a max_tokens-sized output reservation,
        not an EWMA-sized one. A mode-blind floor reports False at a budget where
        every strict call is in fact refused -- the run then idles through nudges
        to the wall-clock limit instead of exiting cleanly on budget starvation.
        """
        pin, pout = PRICING.get(self.model, PRICING["claude-opus-5"])
        if self.reservation_mode == "strict":
            floor = (2000 * pin + self.max_tokens * pout) / 1_000_000
        else:
            floor = (2000 * pin + self._avg_out * pout) / 1_000_000 * (1.0 + self.reservation_margin)
        return self.spent + floor > self.budget

    @property
    def pressured(self) -> bool:
        """80% burned -- time to tell agents to converge."""
        return self.spent >= self.budget * 0.8

    @property
    def cache_savings(self) -> tuple[float, float, float]:
        """(gross, write_overhead, net) USD saved by prompt caching.

        Counterfactual: every cached token billed at the full input rate. This
        mirrors record() exactly -- a cache read costs 0.10x input, so vs full
        rate it saves 0.90x; a cache write costs 1.25x, a 0.25x premium over
        full input. So gross = reads x 0.90, overhead = writes x 0.25, both x
        price_in; net = gross - overhead. (Verified: 1000 read + 1000 write +
        1000 in + 1000 out on opus bills $0.03675 vs a $0.04000 no-cache
        counterfactual -- a $0.00325 net saving the formula reproduces.)
        """
        pin, _ = PRICING.get(self.model, PRICING["claude-opus-5"])
        gross = self.cache_reads * pin * 0.90 / 1_000_000
        overhead = self.cache_writes * pin * 0.25 / 1_000_000
        return gross, overhead, gross - overhead


# --------------------------------------------------------------------------
# Workspace
# --------------------------------------------------------------------------

_SAFE = re.compile(r"[^A-Za-z0-9._\-/]")
_ANSI = re.compile(r"\033\[[0-9;]*m")


class Workspace:
    """Shared artifact directory. Every write is confined to the run root."""

    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.root = root.resolve()
        self.writes: dict[str, int] = {}

    def _resolve(self, rel: str) -> Path:
        rel = _SAFE.sub("_", (rel or "").strip().lstrip("/"))
        if not rel:
            raise ValueError("empty artifact path")
        if not rel.endswith((".md", ".txt", ".csv", ".json")):
            rel += ".md"
        p = (self.root / rel).resolve()
        if not str(p).startswith(str(self.root.resolve())):
            raise ValueError("path escapes workspace")
        return p

    def write(self, rel: str, content: str, *, append: bool = False) -> str:
        p = self._resolve(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if append else "w"
        with p.open(mode, encoding="utf-8") as fh:
            if append and p.stat().st_size:
                fh.write("\n")
            fh.write(content.rstrip() + "\n")
        key = str(p.relative_to(self.root)).replace("\\", "/")
        self.writes[key] = self.writes.get(key, 0) + 1
        return key

    def read(self, rel: str) -> str:
        p = self._resolve(rel)
        if not p.exists():
            raise FileNotFoundError(rel)
        return p.read_text(encoding="utf-8")

    def listing(self) -> list[tuple[str, int]]:
        out = []
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and not p.name.startswith("_"):
                rel = str(p.relative_to(self.root)).replace("\\", "/")
                out.append((rel, p.stat().st_size))
        return out


# --------------------------------------------------------------------------
# Bus
# --------------------------------------------------------------------------

@dataclass
class Envelope:
    frm: str
    to: str
    subject: str
    body: str
    kind: str = "message"     # message | broadcast | system
    ts: float = field(default_factory=time.time)

    def render(self) -> str:
        tag = "BROADCAST" if self.kind == "broadcast" else self.kind.upper()
        return f"[{tag} from {self.frm}] {self.subject}\n{self.body}"


class Bus:
    def __init__(self, names: list[str]):
        self.inboxes: dict[str, asyncio.Queue[Envelope]] = {
            n: asyncio.Queue() for n in names
        }
        self.sent = 0
        self.broadcasts = 0

    def send(self, env: Envelope) -> None:
        if env.to not in self.inboxes:
            raise KeyError(env.to)
        self.inboxes[env.to].put_nowait(env)
        self.sent += 1

    def broadcast(self, env: Envelope) -> int:
        n = 0
        for name, q in self.inboxes.items():
            if name == env.frm:
                continue
            q.put_nowait(Envelope(env.frm, name, env.subject, env.body, "broadcast"))
            n += 1
        self.broadcasts += 1
        self.sent += n
        return n

    def pending(self) -> int:
        return sum(q.qsize() for q in self.inboxes.values())


# --------------------------------------------------------------------------
# Agent
# --------------------------------------------------------------------------

class Agent:
    def __init__(self, spec: AgentSpec, system_prompt: str, tools: list[dict]):
        self.spec = spec
        self.name = spec.name
        self.system = system_prompt
        self.tools = tools
        self.history: list[dict] = []
        self.turns = 0
        self.tool_calls = 0
        # crc32, not hash(): builtin string hashing is randomised per process
        # (PYTHONHASHSEED), so hash() gave each agent a different colour every run.
        self.color = AGENT_COLORS[zlib.crc32(spec.name.encode()) % len(AGENT_COLORS)]
        # Live state, surfaced to the web dashboard.
        self.status = "waiting"      # waiting|thinking|tool|writing|capped|blocked|refused|error|done
        self.detail = ""
        self.status_ts = time.time()
        self.inbound = 0
        self.outbound = 0
        self.artifacts: list[str] = []

    def set_status(self, status: str, detail: str = "") -> None:
        self.status = status
        self.detail = detail[:180]
        self.status_ts = time.time()

    def trim(self, keep: int) -> None:
        """Drop whole oldest rounds, never splitting a tool_use/tool_result pair."""
        if len(self.history) <= keep:
            return
        # A "round start" is a user message carrying no tool_result blocks.
        starts = [
            i
            for i, m in enumerate(self.history)
            if i > 0
            and m["role"] == "user"
            and not _has_block(m.get("content"), "tool_result")
        ]
        for cut in starts:
            if len(self.history) - cut + 1 <= keep:
                self.history = [self.history[0]] + self.history[cut:]
                return


def _has_block(content: Any, kind: str) -> bool:
    if not isinstance(content, list):
        return False
    for b in content:
        t = b.get("type") if isinstance(b, dict) else getattr(b, "type", None)
        if t == kind:
            return True
    return False


# --------------------------------------------------------------------------
# Tool definitions
# --------------------------------------------------------------------------

def build_tools(spec: AgentSpec, peer_names: list[str]) -> list[dict]:
    others = [n for n in peer_names if n != spec.name]
    tools: list[dict] = [
        {
            "name": "list_artifacts",
            "description": "List every artifact in the shared workspace with its size. Call this before writing so you build on the team's work instead of duplicating it.",
            "input_schema": {"type": "object", "properties": {}, "required": []},
        },
        {
            "name": "read_artifact",
            "description": "Read one artifact another agent filed. Use it whenever your job depends on their output.",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Artifact path, e.g. 10_NVDA_fundamentals.md"}},
                "required": ["path"],
            },
        },
        {
            "name": "write_artifact",
            "description": "File your output to the shared workspace, overwriting any existing content at that path. This is how you deliver work.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Artifact path following the team naming convention."},
                    "content": {"type": "string", "description": "Full markdown content of the artifact."},
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "append_artifact",
            "description": "Append to an existing artifact instead of overwriting it. Use for running logs such as the factcheck or compliance log.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "send_message",
            "description": "Wake one teammate. Call this when you need something only they can produce, or when your finding changes their work. Say what you need and where you filed the context.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "enum": others, "description": "Recipient agent name."},
                    "subject": {"type": "string", "description": "One line."},
                    "body": {"type": "string", "description": "What you need or what changed, specifically."},
                },
                "required": ["to", "subject", "body"],
            },
        },
        {
            "name": "broadcast",
            "description": "Wake every agent. Only for findings that change what several agents should do, such as a change to the covered universe. Noise here costs the whole team budget.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                },
                "required": ["subject", "body"],
            },
        },
    ]

    if spec.director:
        tools.append(
            {
                "name": "finish_project",
                "description": "End the entire run. Call this only once 99_RESEARCH_MEMO.md is written, fact-checked, and compliance-reviewed.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string", "description": "What was produced and what remains unverified."}
                    },
                    "required": ["summary"],
                },
            }
        )

    if spec.search:
        tools.append(
            {
                "type": "web_search_20260209",
                "name": "web_search",
                "max_uses": spec.search_max_uses,
            }
        )
    return tools


# --------------------------------------------------------------------------
# Swarm
# --------------------------------------------------------------------------

WRAP_UP_NOTICE = (
    "Budget notice: the run is at 80% of its token ceiling. Stop opening new "
    "lines of investigation. File what you have now, name what is unfinished, "
    "and hand off to whoever needs it. Do not start new research."
)

IDLE_NUDGE = (
    "Coordination check: every inbox is empty and no agent is working, but the "
    "run has not been finished. Either the memo is ready -- in which case verify "
    "it with fact-checker and compliance-reviewer and call finish_project -- or "
    "somebody is blocked. Read the workspace, identify what is missing, and "
    "assign it explicitly."
)


class Swarm:
    def __init__(self, cfg: Config, mission: str, kickoff: str, run_dir: Path,
                 meta: dict | None = None):
        self.cfg = cfg
        self.mission = mission
        self.kickoff = kickoff
        self.meta = meta or {}
        self.events: list[dict] = []
        self._event_id = 0
        self.ws = Workspace(run_dir)
        self.ledger = Ledger(
            cfg.budget_usd, cfg.model,
            reservation_mode=cfg.reservation_mode,
            reservation_margin=cfg.reservation_margin,
            max_tokens=cfg.max_tokens,
            search_price_usd=cfg.search_price_usd,
        )
        self.bus = Bus([a.name for a in ROSTER])
        self.sem = asyncio.Semaphore(cfg.api_concurrency)
        self.done = asyncio.Event()
        self.stop_reason = "unknown"
        self.final_summary = ""
        self.active = 0
        self.nudges = 0
        self.warned = False
        self.started = time.monotonic()
        self.ended_at: float | None = None
        self.fatal = ""          # unrecoverable setup problem (billing/auth)
        self.transcript = run_dir / "_transcript.jsonl"
        self.fallbacks = cfg.fallbacks
        # Flipped off if a call 400s on the mid-conversation system-role message;
        # from then on the wrap-up notice is inlined into the user turn instead.
        self.system_role_ok = True
        # Flipped off if a call 400s on adaptive thinking (unsupported on some
        # models, e.g. Haiku 4.5); the run then continues without it.
        self.thinking_ok = True
        # Same, for the output_config effort control (also Opus/Sonnet-5 only).
        self.effort_ok = True

        peer_names = [a.name for a in ROSTER]
        self.agents: dict[str, Agent] = {}
        for spec in ROSTER:
            self.agents[spec.name] = Agent(
                spec,
                build_system_prompt(spec, mission, ROSTER),
                build_tools(spec, peer_names),
            )

        self.client = (
            MockClient(self) if cfg.mock else anthropic.AsyncAnthropic(max_retries=4)
        )

    # ---------------- logging ----------------

    def log(self, kind: str, agent: str, text: str, color: str = "") -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        spend = f"${self.ledger.spent:5.2f}"
        print(f"{C.DIM}{stamp} {spend}{C.RESET} {color}{agent:<22}{C.RESET} {text}",
              flush=True)

        plain = _ANSI.sub("", text)
        self._event_id += 1
        event = {
            "id": self._event_id,
            "ts": datetime.now(timezone.utc).isoformat(),
            "clock": stamp,
            "kind": kind,
            "agent": agent,
            "text": plain,
            "spent_usd": round(self.ledger.spent, 4),
        }
        self.events.append(event)
        if len(self.events) > 400:
            del self.events[:-400]
        with self.transcript.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")

    # ---------------- state for the dashboard ----------------

    def snapshot(self, since: int = 0) -> dict:
        """JSON-serializable view of the whole run. Read by the web dashboard."""
        l = self.ledger
        now = time.time()
        agents = []
        for a in self.agents.values():
            agents.append(
                {
                    "name": a.name,
                    "title": a.spec.title,
                    "effort": a.spec.effort,
                    "search": a.spec.search,
                    "director": a.spec.director,
                    "status": a.status,
                    "detail": a.detail,
                    "for_secs": round(now - a.status_ts, 1),
                    "turns": a.turns,
                    "max_turns": self.cfg.max_turns_per_agent,
                    "tool_calls": a.tool_calls,
                    "inbound": a.inbound,
                    "outbound": a.outbound,
                    "queued": self.bus.inboxes[a.name].qsize(),
                    "spend": round(l.by_agent.get(a.name, 0.0), 4),
                    "artifacts": a.artifacts[-6:],
                }
            )
        return {
            "running": not self.done.is_set(),
            "stop_reason": self.stop_reason if self.done.is_set() else "",
            "fatal": self.fatal,
            "final_summary": self.final_summary,
            "meta": self.meta,
            # Freeze the clock when the run ends rather than counting forever.
            "elapsed": round((self.ended_at or time.monotonic()) - self.started, 1),
            "max_minutes": self.cfg.max_minutes,
            "active": self.active,
            "ledger": {
                "spent": round(l.spent, 4),
                "budget": l.budget,
                "pct": round(min(100.0, l.spent / l.budget * 100) if l.budget else 0, 1),
                "calls": l.calls,
                "refused": l.refused,
                "tokens_in": l.tokens_in,
                "tokens_out": l.tokens_out,
                "cache_reads": l.cache_reads,
                "cache_writes": l.cache_writes,
                "cache_saved_net": round(l.cache_savings[2], 4),
                "cache_saved_pct": round(
                    l.cache_savings[2] / (l.spent + l.cache_savings[2]) * 100
                    if (l.spent + l.cache_savings[2]) > 0 else 0.0, 1),
                "cache_synthetic": self.cfg.mock,
                "searches": l.searches,
                "search_spend": round(l.search_spend, 4),
                "pressured": l.pressured,
            },
            "bus": {"sent": self.bus.sent, "broadcasts": self.bus.broadcasts,
                    "pending": self.bus.pending()},
            "agents": agents,
            "artifacts": [{"path": p, "size": s} for p, s in self.ws.listing()],
            "events": [e for e in self.events if e["id"] > since],
            "last_event_id": self._event_id,
        }

    # ---------------- API ----------------

    def fail_fast(self, headline: str, detail: str = "") -> None:
        """Kill the run on an error every agent would hit anyway.

        Billing and auth failures are not transient: retrying them 16 times and
        then idling for half an hour tells the operator nothing.
        """
        if self.fatal:
            return
        self.fatal = headline
        self.stop_reason = headline
        self.log("fatal", "SWARM", f"{C.RED}{C.BOLD}{headline}{C.RESET}")
        if detail:
            self.log("fatal", "SWARM", f"{C.DIM}{detail[:300]}{C.RESET}")
        self.done.set()

    async def call_model(self, agent: Agent) -> Any | None:
        # Reserve BEFORE acquiring the api_concurrency semaphore, deliberately --
        # do not "optimise" this by moving try_reserve past `async with self.sem`:
        #   1. Tighter ceiling. Holding the reservation across the queue wait keeps
        #      spent+reserved high while the call waits for a slot, so admission
        #      refuses earlier. Reserving only after the semaphore would leave
        #      fewer outstanding reservations, loosen admission, and widen the
        #      overshoot tail.
        #   2. Fail-fast. An unaffordable call is refused immediately instead of
        #      waiting for a slot only to be turned away.
        # (Measured: outstanding reservations, and thus worst-case overshoot, are
        # governed by active-agent count, not api_concurrency -- see bench.py.)
        est = self.ledger.estimate(
            agent.history, self.cfg.max_tokens,
            system=agent.system,
            mode=self.cfg.reservation_mode,
            margin=self.cfg.reservation_margin,
        )
        if not await self.ledger.try_reserve(est):
            agent.set_status("blocked", f"budget ceiling; needed ${est:.3f}")
            self.log("budget", agent.name,
                     f"{C.RED}call refused - would breach ${self.ledger.budget:.2f} "
                     f"ceiling (est ${est:.3f}, ${self.ledger.remaining:.3f} left){C.RESET}")
            return None
        agent.set_status("queued", f"waiting for 1 of {self.cfg.api_concurrency} API slots")
        try:
            return await self._call_model_inner(agent)
        finally:
            await self.ledger.release(est)

    async def _call_model_inner(self, agent: Agent) -> Any | None:
        kwargs: dict[str, Any] = {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens,
            "system": [
                {
                    "type": "text",
                    "text": agent.system,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": agent.history,
            "tools": agent.tools,
        }
        # Optional Opus/Sonnet-5 features. Smaller models (e.g. Haiku 4.5) 400 on
        # these; each is dropped for the rest of the run the first time the API
        # rejects it (see the degrade loop below).
        if self.effort_ok:
            kwargs["output_config"] = {"effort": agent.spec.effort}
        if self.thinking_ok:
            kwargs["thinking"] = {"type": "adaptive"}
        if self.fallbacks and not self.cfg.mock:
            # Claude Opus 5's safety classifiers can decline a request; this
            # re-runs it server-side on Anthropic's recommended fallback model
            # instead of losing the turn.
            kwargs["betas"] = [FALLBACK_BETA]
            if FALLBACKS_NATIVE:
                kwargs["fallbacks"] = "default"
            else:
                kwargs["extra_body"] = {"fallbacks": "default"}

        async with self.sem:
            agent.set_status("thinking", f"model call, effort={agent.spec.effort}")
            # A model may reject several optional Opus-5 features (adaptive
            # thinking, the effort control, server-side fallbacks, a
            # mid-conversation system message). Strip whichever the API names in
            # a 400 and retry, so a run on a smaller model (e.g. Haiku 4.5)
            # degrades feature-by-feature instead of losing every turn. Bounded
            # so a genuine, non-degradable 400 can't spin.
            for _ in range(6):
                try:
                    return await self.client.beta.messages.create(**kwargs)
                except anthropic.AuthenticationError as e:
                    self.fail_fast(
                        "Authentication failed. Run `ant auth login` again, or set a "
                        "valid ANTHROPIC_API_KEY, then restart the launcher.", str(e))
                    return None
                except anthropic.PermissionDeniedError as e:
                    self.fail_fast(
                        "Your credentials are not permitted to call this model. Check "
                        "the workspace and model access on your Anthropic account.", str(e))
                    return None
                except anthropic.BadRequestError as e:
                    msg = str(e)
                    low = msg.lower()
                    if "credit balance" in low or "plans & billing" in low or "billing" in low:
                        self.fail_fast(
                            "No Anthropic API credit. Your login is valid, but API usage "
                            "is billed separately from a Claude subscription -- add credit "
                            "at console.anthropic.com under Plans & Billing, or run in "
                            "Mock mode.", msg)
                        return None
                    if "fallback" in low and self.fallbacks:
                        self.fallbacks = False
                        kwargs.pop("betas", None)
                        kwargs.pop("extra_body", None)
                        kwargs.pop("fallbacks", None)
                        self.log("warn", agent.name,
                                 f"{C.YELLOW}server-side fallbacks unavailable; continuing without{C.RESET}")
                        continue
                    if self.thinking_ok and "thinking" in low and "thinking" in kwargs:
                        self.thinking_ok = False
                        kwargs.pop("thinking", None)
                        self.log("warn", agent.name,
                                 f"{C.YELLOW}model rejects adaptive thinking; continuing without{C.RESET}")
                        continue
                    if self.effort_ok and "effort" in low and "output_config" in kwargs:
                        self.effort_ok = False
                        kwargs.pop("output_config", None)
                        self.log("warn", agent.name,
                                 f"{C.YELLOW}model rejects the effort parameter; continuing without{C.RESET}")
                        continue
                    has_sys = any(isinstance(m, dict) and m.get("role") == "system"
                                  for m in kwargs.get("messages", []))
                    if self.system_role_ok and has_sys and "system" in low:
                        self.system_role_ok = False
                        self._degrade_system_to_prefix(agent)
                        kwargs["messages"] = agent.history
                        self.log("warn", agent.name,
                                 f"{C.YELLOW}model rejects mid-conversation system messages; "
                                 f"inlining the wrap-up notice and retrying{C.RESET}")
                        continue
                    self.log("error", agent.name, f"{C.RED}400 {msg[:200]}{C.RESET}")
                    return None
                except anthropic.APIStatusError as e:
                    self.log("error", agent.name,
                             f"{C.RED}API {e.status_code}: {str(e)[:160]}{C.RESET}")
                    return None
                except anthropic.APIConnectionError as e:
                    self.log("error", agent.name, f"{C.RED}connection: {str(e)[:160]}{C.RESET}")
                    return None
        return None

    # ---------------- tools ----------------

    def exec_tool(self, agent: Agent, name: str, args: dict) -> tuple[str, bool]:
        try:
            if name == "list_artifacts":
                items = self.ws.listing()
                if not items:
                    return "Workspace is empty. Nothing has been filed yet.", False
                return "\n".join(f"{p}  ({s}b)" for p, s in items), False

            if name == "read_artifact":
                return self.ws.read(args["path"]), False

            if name in ("write_artifact", "append_artifact"):
                key = self.ws.write(
                    args["path"], args["content"], append=(name == "append_artifact")
                )
                if key not in agent.artifacts:
                    agent.artifacts.append(key)
                verb = "appended to" if name == "append_artifact" else "wrote"
                self.log("artifact", agent.name,
                         f"{verb} {C.BOLD}{key}{C.RESET} ({len(args['content'])} chars)",
                         agent.color)
                return f"OK: {verb} {key}", False

            if name == "send_message":
                to = args["to"]
                if to not in self.bus.inboxes:
                    return (f"No agent named '{to}'. Valid: "
                            f"{', '.join(self.bus.inboxes)}"), True
                if to == agent.name:
                    return "You cannot message yourself.", True
                self.bus.send(Envelope(agent.name, to, args["subject"], args["body"]))
                agent.outbound += 1
                self.agents[to].inbound += 1
                self.log("msg", agent.name,
                         f"-> {C.BOLD}{to}{C.RESET}: {args['subject'][:80]}", agent.color)
                return f"Delivered to {to}.", False

            if name == "broadcast":
                n = self.bus.broadcast(
                    Envelope(agent.name, "*", args["subject"], args["body"], "broadcast")
                )
                agent.outbound += n
                for other in self.agents.values():
                    if other.name != agent.name:
                        other.inbound += 1
                self.log("bcast", agent.name,
                         f"{C.BOLD}-> all ({n}){C.RESET}: {args['subject'][:70]}",
                         agent.color)
                return f"Broadcast to {n} agents.", False

            if name == "finish_project":
                self.final_summary = args.get("summary", "")
                self.stop_reason = "director finished the run"
                self.done.set()
                self.log("done", agent.name, f"{C.GREEN}{C.BOLD}FINISH{C.RESET} run complete")
                return "Run ended.", False

            return f"Unknown tool '{name}'.", True

        except FileNotFoundError as e:
            return (f"No artifact at '{e}'. Call list_artifacts to see what exists.",
                    True)
        except KeyError as e:
            return f"Missing required parameter: {e}", True
        except Exception as e:  # keep one bad tool call from killing an agent
            return f"Tool error: {type(e).__name__}: {e}", True

    # ---------------- turn ----------------

    def _system_msgs_enabled(self) -> bool:
        """Whether to deliver the wrap-up notice as a mid-conversation
        system-role message (vs inlining it into the user turn)."""
        if not self.system_role_ok:      # a 400 already proved this model rejects it
            return False
        mode = self.cfg.system_messages
        if mode == "on":
            return True
        if mode == "off":
            return False
        return _supports_mid_system(self.cfg.model)    # auto

    def _degrade_system_to_prefix(self, agent: Agent) -> bool:
        """Move a mid-conversation system-role notice into a user message as a
        prefix, for models that reject the system role. This loses the
        prefix-caching benefit (the notice now varies the user content), which
        is the correct tradeoff over losing the turn to a 400."""
        h = agent.history
        for i in range(len(h) - 1, -1, -1):
            if isinstance(h[i], dict) and h[i].get("role") == "system":
                note = h[i]["content"]
                del h[i]
                order = list(range(i - 1, -1, -1)) + list(range(i, len(h)))
                for j in order:
                    if h[j].get("role") == "user" and isinstance(h[j].get("content"), str):
                        h[j]["content"] = note + "\n\n---\n\n" + h[j]["content"]
                        return True
        return False

    async def take_turn(self, agent: Agent, batch: list[Envelope]) -> None:
        agent.turns += 1
        inbound = "\n\n---\n\n".join(e.render() for e in batch)
        use_system = self.ledger.pressured and self._system_msgs_enabled()
        if self.ledger.pressured and not use_system:
            # This model won't take a mid-conversation system-role message, so
            # inline the wrap-up notice into the user turn instead. Costs the
            # prefix-caching benefit (variable user content), but delivers the
            # notice rather than dropping it.
            inbound = WRAP_UP_NOTICE + "\n\n---\n\n" + inbound
        agent.history.append({"role": "user", "content": inbound})

        if self.ledger.pressured and not self.warned:
            self.warned = True
            self.log("budget", "LEDGER",
                     f"{C.YELLOW}80% of ${self.ledger.budget:.2f} spent - telling agents to converge{C.RESET}")
        if use_system:
            # Mid-conversation system message: adds the notice without
            # invalidating the cached system-prompt prefix.
            agent.history.append({"role": "system", "content": WRAP_UP_NOTICE})

        repeats: dict[str, int] = {}
        for _ in range(self.cfg.max_tool_rounds):
            if self.done.is_set() or self.ledger.exhausted:
                return
            resp = await self.call_model(agent)
            if resp is None:
                return

            await self.ledger.record(agent.name, self.cfg.model, resp.usage)
            agent.history.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason == "refusal":
                cat = getattr(getattr(resp, "stop_details", None), "category", None)
                agent.set_status("refused", f"model declined (category={cat})")
                self.log("refusal", agent.name,
                         f"{C.RED}model declined (category={cat}) - skipping turn{C.RESET}")
                return

            if resp.stop_reason == "pause_turn":
                continue  # server-side tool loop paused; re-send to resume

            calls = [b for b in resp.content if getattr(b, "type", None) == "tool_use"]
            if not calls:
                text = " ".join(
                    b.text for b in resp.content if getattr(b, "type", None) == "text"
                ).strip()
                if text and self.cfg.verbose:
                    self.log("say", agent.name, f"{C.DIM}{text[:300]}{C.RESET}", agent.color)
                return

            results = []
            for tu in calls:
                agent.tool_calls += 1
                args = dict(tu.input or {})
                # Loop guard: an agent repeating an identical call learns nothing
                # new and burns budget. Refuse it after two repeats.
                sig = f"{tu.name}:{json.dumps(args, sort_keys=True)[:400]}"
                repeats[sig] = repeats.get(sig, 0) + 1
                if repeats[sig] > 2:
                    self.log("loop", agent.name,
                             f"{C.YELLOW}blocked repeated {tu.name} call{C.RESET}")
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": tu.id,
                        "content": (f"Blocked: you have already called {tu.name} with "
                                    "these exact arguments. The result will not change. "
                                    "Do something different or end your turn."),
                        "is_error": True,
                    })
                    continue
                hint = args.get("path") or args.get("to") or args.get("subject") or ""
                agent.set_status("tool", f"{tu.name} {hint}".strip())
                out, is_err = self.exec_tool(agent, tu.name, args)
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": tu.id,
                        "content": out[:20000] or "(empty)",
                        **({"is_error": True} if is_err else {}),
                    }
                )
            if self.done.is_set():
                return
            agent.history.append({"role": "user", "content": results})
        else:
            self.log("warn", agent.name,
                     f"{C.YELLOW}hit max_tool_rounds - ending turn{C.RESET}")

        agent.trim(self.cfg.history_messages)

    # ---------------- agent loop ----------------

    async def run_agent(self, agent: Agent) -> None:
        q = self.bus.inboxes[agent.name]
        while not self.done.is_set():
            try:
                first = await asyncio.wait_for(q.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            batch = [first]
            while not q.empty() and len(batch) < 6:
                batch.append(q.get_nowait())

            if agent.turns >= self.cfg.max_turns_per_agent:
                agent.set_status("capped", f"{agent.turns} turns used")
                self.log("cap", agent.name,
                         f"{C.DIM}turn cap reached; dropping {len(batch)} message(s){C.RESET}")
                continue
            if self.ledger.exhausted:
                agent.set_status("blocked", "budget ceiling")
                continue

            self.active += 1
            try:
                await self.take_turn(agent, batch)
                if agent.status in ("thinking", "tool", "queued"):
                    agent.set_status("waiting", "turn complete")
            except Exception as e:
                agent.set_status("error", f"{type(e).__name__}: {e}")
                self.log("error", agent.name, f"{C.RED}turn failed: {type(e).__name__}: {e}{C.RESET}")
            finally:
                self.active -= 1
                agent.trim(self.cfg.history_messages)

    # ---------------- supervisor ----------------

    async def supervise(self) -> None:
        idle = 0
        while not self.done.is_set():
            await asyncio.sleep(1.0)

            mins = (time.monotonic() - self.started) / 60
            if mins >= self.cfg.max_minutes:
                self.stop_reason = f"wall-clock limit ({self.cfg.max_minutes:.0f} min)"
                self.done.set()
                return
            if self.ledger.exhausted or (self.ledger.starved and self.active == 0):
                self.stop_reason = (
                    f"budget ceiling (${self.ledger.budget:.2f}) reached - "
                    f"${self.ledger.spent:.2f} spent, no further calls affordable"
                )
                self.log("budget", "LEDGER", f"{C.RED}{C.BOLD}CEILING HIT - halting{C.RESET}")
                self.done.set()
                return

            if self.bus.pending() == 0 and self.active == 0:
                idle += 1
                if idle >= 3:
                    idle = 0
                    self.nudges += 1
                    if self.nudges > self.cfg.idle_nudges:
                        self.stop_reason = "swarm went quiet and the director did not finish"
                        self.done.set()
                        return
                    self.log("idle", "SUPERVISOR",
                             f"{C.YELLOW}quiescent - nudging director "
                             f"({self.nudges}/{self.cfg.idle_nudges}){C.RESET}")
                    self.bus.send(
                        Envelope("SUPERVISOR", DIRECTOR_NAME,
                                 "Run is idle", IDLE_NUDGE, "system")
                    )
            else:
                idle = 0

    # ---------------- entry ----------------

    async def run(self) -> None:
        self.ws.write(
            "_run.md",
            f"# Run started {datetime.now().isoformat(timespec='seconds')}\n\n"
            f"{self.mission}\n\n## Kickoff\n\n{self.kickoff}\n",
        )
        self.bus.send(
            Envelope("OPERATOR", DIRECTOR_NAME, "Mandate", self.kickoff, "system")
        )
        tasks = [asyncio.create_task(self.run_agent(a)) for a in self.agents.values()]
        tasks.append(asyncio.create_task(self.supervise()))
        try:
            await self.done.wait()
        finally:
            self.ended_at = time.monotonic()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for a in self.agents.values():
                if a.status not in ("error", "refused"):
                    a.set_status("done", self.stop_reason)

    def report(self) -> None:
        l = self.ledger
        print(f"\n{C.BOLD}{'=' * 74}{C.RESET}")
        if self.fatal:
            print(f"{C.RED}{C.BOLD}Run aborted{C.RESET} - {self.fatal}")
        else:
            print(f"{C.BOLD}Run complete{C.RESET} - {self.stop_reason}")
        print(f"{'=' * 74}")
        over = f" {C.RED}OVER{C.RESET}" if l.spent > l.budget else ""
        print(f"  spend        ${l.spent:.3f} of ${l.budget:.2f}{over} "
              f"({l.calls} API calls, {l.tokens_in:,} in / {l.tokens_out:,} out)")
        if l.refused:
            print(f"  refused      {l.refused} calls blocked by the ceiling")
        if l.searches:
            print(f"  web search   {l.searches} searches, ${l.search_spend:.3f} "
                  f"(server-side tool, folded into spend above)")
        print(f"  cache        {l.cache_reads:,} read / {l.cache_writes:,} written")
        _, _, net = l.cache_savings
        would_have = l.spent + net
        pct = net / would_have * 100 if would_have > 0 else 0.0
        synth = (f" {C.YELLOW}[SYNTHETIC: mock read/write split, not a measurement]{C.RESET}"
                 if self.cfg.mock else "")
        print(f"  cache saved  ${net:.3f} net, {pct:.0f}% of the ${would_have:.2f} this run "
              f"would otherwise have cost{synth}")
        print(f"  traffic      {self.bus.sent} messages, {self.bus.broadcasts} broadcasts")
        turns = sum(a.turns for a in self.agents.values())
        calls = sum(a.tool_calls for a in self.agents.values())
        print(f"  work         {turns} agent turns, {calls} tool calls")
        print(f"  workspace    {self.ws.root}")

        items = self.ws.listing()
        if items:
            print(f"\n  {C.BOLD}Artifacts{C.RESET}")
            for p, s in items:
                mark = f" {C.GREEN}<- deliverable{C.RESET}" if "RESEARCH_MEMO" in p else ""
                print(f"    {p:<44} {s:>7,}b{mark}")

        top = sorted(l.by_agent.items(), key=lambda kv: -kv[1])[:5]
        if top:
            print(f"\n  {C.BOLD}Spend by agent{C.RESET}")
            for name, cost in top:
                print(f"    {name:<26} ${cost:.3f}")

        if self.final_summary:
            print(f"\n  {C.BOLD}Director's summary{C.RESET}\n    "
                  + self.final_summary.replace("\n", "\n    "))
        print(f"\n{C.DIM}Research output, not investment advice. "
              f"Verify every figure before acting on it.{C.RESET}\n")


# --------------------------------------------------------------------------
# Mock client -- exercises the whole machine for $0
# --------------------------------------------------------------------------

class _MockBlock:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _MockUsage:
    def __init__(self, input_tokens: int, output_tokens: int,
                 cache_read: int, cache_creation: int):
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read_input_tokens = cache_read
        self.cache_creation_input_tokens = cache_creation


class _MockResponse:
    def __init__(self, content, stop_reason="tool_use", usage: _MockUsage | None = None):
        self.content = content
        self.stop_reason = stop_reason
        self.stop_details = None
        self.usage = usage
        self.model = "mock"


class _MockMessages:
    """Scripted behaviour: file an artifact, hand off to a teammate, then stop.

    Token usage per call is drawn from a seeded RNG (see `_usage`) so mock runs
    exercise the cost estimator against variable, realistic counts rather than a
    constant -- which is the whole point of being able to prove the estimator.
    """

    def __init__(self, swarm: "Swarm"):
        self.swarm = swarm
        self.step: dict[str, int] = {}
        self._n = 0
        self._memo_written = False
        self.seed = swarm.cfg.mock_seed

    def _usage(self, name: str, step: int) -> _MockUsage:
        """Seeded synthetic token usage, keyed by (run seed, agent, step).

        Seeding *per call* rather than drawing from one shared RNG makes a run
        reproduce exactly regardless of the order concurrent calls interleave --
        a given (agent, step) always yields the same counts. A string seed is
        deliberate: random's str/bytes seeding is stable across processes,
        whereas the builtin hash() is per-process randomised unless
        PYTHONHASHSEED is pinned.
        """
        rng = random.Random(f"{self.seed}:{name}:{step}")
        input_tokens = rng.randint(800, 6000)
        output_tokens = rng.randint(200, 4000)
        first_call = step == 0
        # First call per agent writes the prompt-cache prefix; later calls read
        # most of it back (60-90% of input), as prefix caching actually behaves.
        cache_creation = input_tokens if first_call else 0
        cache_read = 0 if first_call else int(input_tokens * rng.uniform(0.60, 0.90))
        return _MockUsage(input_tokens, output_tokens, cache_read, cache_creation)

    async def create(self, **kw):
        await asyncio.sleep(self.swarm.cfg.mock_latency)
        name = _who(kw["system"][0]["text"])
        step = self.step.get(name, 0)
        self.step[name] = step + 1
        self._n += 1
        spec = next(a for a in ROSTER if a.name == name)

        usage = self._usage(name, step)

        def R(content, stop_reason="tool_use"):
            return _MockResponse(content, stop_reason, usage)

        if spec.director:
            filed = len(self.swarm.ws.listing())
            if step == 0:
                return R([self._tool("write_artifact", {
                    "path": "00_mandate.md",
                    "content": "# Mandate (mock)\n\nCoverage assignments per agent.\n",
                })])
            if step == 1:
                return R([self._tool("broadcast", {
                    "subject": "Mandate filed - begin coverage",
                    "body": "00_mandate.md is on file. Start your section.",
                })])
            if self._memo_written:
                return R([self._tool("finish_project", {
                    "summary": "Mock run: 16 agents filed coverage, memo assembled.",
                })])
            if filed >= 8:
                self._memo_written = True
                return R([self._tool("write_artifact", {
                    "path": "99_RESEARCH_MEMO.md",
                    "content": "# Research memo (mock)\n\nAssembled from filed artifacts.\n",
                })])
            return R([_MockBlock(type="text", text="Waiting on coverage.")],
                     "end_turn")

        if step == 0:
            return R([self._tool("list_artifacts", {})])
        if step == 1:
            return R([self._tool("write_artifact", {
                "path": f"mock_{spec.name}.md",
                "content": f"# {spec.title} (mock)\n\nSection filed by {spec.name}.\n",
            })])
        if step == 2:
            return R([self._tool("send_message", {
                "to": DIRECTOR_NAME,
                "subject": f"{spec.title} section filed",
                "body": f"mock_{spec.name}.md is on file.",
            })])
        return R([_MockBlock(type="text", text="Nothing further.")], "end_turn")

    def _tool(self, name: str, args: dict) -> _MockBlock:
        return _MockBlock(type="tool_use", id=f"toolu_mock{self._n}", name=name, input=args)


def _who(system_text: str) -> str:
    m = re.search(r"# You are `([a-z\-]+)`", system_text)
    return m.group(1) if m else DIRECTOR_NAME


class MockClient:
    def __init__(self, swarm: "Swarm"):
        self.beta = _MockBeta(swarm)


class _MockBeta:
    def __init__(self, swarm: "Swarm"):
        self.messages = _MockMessages(swarm)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="16-agent concurrent equity-research swarm.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    u = p.add_mutually_exclusive_group(required=True)
    u.add_argument("--tickers", help="Fixed universe, e.g. NVDA,COST,ASML (no screening round)")
    u.add_argument("--theme", help='Theme to find candidates within, e.g. "grid infrastructure"')
    u.add_argument("--screen", help='Screening universe, e.g. "S&P 500 industrials"')

    p.add_argument("--question", default=None,
                   help="The research question. Defaults to something sensible for the mode.")
    p.add_argument("--budget", type=float, default=5.0, help="USD spending ceiling (default 5)")
    p.add_argument("--reservation-mode", choices=["strict", "calibrated"], default="calibrated",
                   help="strict = breach-proof (reserve max output); calibrated = higher utilization (default)")
    p.add_argument("--reservation-margin", type=float, default=0.15,
                   help="Calibrated-mode safety margin added to each reservation (default 0.15)")
    p.add_argument("--search-price", type=float, default=0.01,
                   help="USD per web_search request, folded into spend (default 0.01 = $10/1k)")
    p.add_argument("--model", default="claude-opus-5")
    p.add_argument("--concurrency", type=int, default=6, help="Max in-flight API calls")
    p.add_argument("--max-minutes", type=float, default=45.0)
    p.add_argument("--max-turns", type=int, default=12, help="Turn cap per agent")
    p.add_argument("--max-tokens", type=int, default=16000,
                   help="Max output tokens per call (lower for smaller models, e.g. 8000 for Haiku)")
    p.add_argument("--mock", action="store_true", help="Run the machinery with no API calls")
    p.add_argument("--mock-delay", type=float, default=0.05,
                   help="Fake per-call latency in mock mode (default 0.05; try 1.0 to watch it)")
    p.add_argument("--mock-seed", type=int, default=0,
                   help="Seed for mock token jitter; same seed reproduces a run exactly (default 0)")
    p.add_argument("--no-fallbacks", action="store_true",
                   help="Disable server-side refusal fallbacks")
    p.add_argument("--system-messages", choices=["auto", "on", "off"], default="auto",
                   help="Deliver the 80%% wrap-up notice as a mid-conversation system message: "
                        "auto (detect from model), on, or off (always inline into the user turn)")
    p.add_argument("--verbose", action="store_true", help="Echo agent prose, not just actions")
    p.add_argument("--out", default="workspace", help="Output root (default ./workspace)")
    return p.parse_args(argv)


def normalise_universe(mode: str, target: str) -> tuple[str, str, str]:
    """-> (target, default_question, dir_slug) for the chosen universe mode."""
    if mode == "tickers":
        target = ",".join(t.strip().upper() for t in target.split(",") if t.strip())
        q = (f"Build the investment case, and the case against, for each of: {target}. "
             "Where does the market's implied expectation look wrong?")
        return target, q, target.replace(",", "-")[:40]
    if mode == "theme":
        q = (f"Which listed companies offer the best risk-adjusted exposure to "
             f"{target}, and what has to be true for each to work?")
        return target, q, re.sub(r"\W+", "-", target)[:40]
    q = (f"Screen {target} and build a research case for the most compelling names, "
         "with the bear case for each.")
    return target, q, re.sub(r"\W+", "-", target)[:40]


def build_swarm(mode: str, target: str, question: str | None, cfg: Config,
                out: str = "workspace") -> Swarm:
    """Assemble a ready-to-run Swarm. Shared by the CLI and the web dashboard."""
    target, default_q, slug = normalise_universe(mode, target)
    question = (question or "").strip() or default_q
    run_dir = Path(out) / f"{datetime.now():%Y%m%d-%H%M%S}-{slug}"
    kickoff = (
        f"{question}\n\nUniverse mode: {mode} -> {target}\n"
        f"Budget ceiling: ${cfg.budget_usd:.2f} of model spend for the whole team. "
        f"Team size: {len(ROSTER)} agents.\n\n"
        "Write the mandate, assign coverage, and get the team working. Assign in "
        "parallel -- every agent runs concurrently, so do not serialise work that "
        "does not depend on other work."
    )
    return Swarm(
        cfg,
        mission_block(mode, target, question),
        kickoff,
        run_dir,
        meta={
            "mode": mode, "target": target, "question": question,
            "model": cfg.model, "mock": cfg.mock, "run_dir": str(run_dir),
            "agents": len(ROSTER), "budget": cfg.budget_usd,
        },
    )


def _anthropic_config_dir() -> Path:
    """Where `ant auth login` stores profiles."""
    override = os.environ.get("ANTHROPIC_CONFIG_DIR")
    if override:
        return Path(override)
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "Anthropic"
    return Path.home() / ".config" / "anthropic"


def credential_source() -> str:
    """Human-readable description of the credential the SDK will use, or "".

    Resolution order matches the SDK: API key, then auth token, then an
    `ant auth login` profile on disk. An exported key shadows a profile.
    """
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "ANTHROPIC_API_KEY environment variable"
    if os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return "ANTHROPIC_AUTH_TOKEN environment variable"

    creds = _anthropic_config_dir() / "credentials"
    named = os.environ.get("ANTHROPIC_PROFILE")
    candidates = []
    if named:
        candidates.append(creds / f"{named}.json")
    candidates.append(creds / "default.json")
    if creds.is_dir():
        candidates.extend(sorted(creds.glob("*.json")))

    for p in candidates:
        try:
            if p.is_file() and p.stat().st_size > 2:
                return f"ant login profile '{p.stem}'"
        except OSError:
            continue
    return ""


def have_credentials() -> bool:
    return bool(credential_source())


def main(argv: list[str] | None = None) -> int:
    _enable_ansi()
    a = parse_args(argv)

    mode = "tickers" if a.tickers else ("theme" if a.theme else "screen")
    target = a.tickers or a.theme or a.screen

    cfg = Config(
        model=a.model,
        budget_usd=a.budget,
        reservation_mode=a.reservation_mode,
        reservation_margin=a.reservation_margin,
        search_price_usd=a.search_price,
        api_concurrency=a.concurrency,
        max_minutes=a.max_minutes,
        max_turns_per_agent=a.max_turns,
        max_tokens=a.max_tokens,
        mock=a.mock,
        mock_latency=a.mock_delay,
        mock_seed=a.mock_seed,
        fallbacks=not a.no_fallbacks,
        system_messages=a.system_messages,
        verbose=a.verbose,
    )

    if not cfg.mock and not have_credentials():
        print(f"{C.YELLOW}No ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN in the "
              f"environment.{C.RESET}\nEither export a key, run `ant auth login`, "
              f"or try it for free:\n\n  python swarm.py --tickers NVDA,COST --mock\n")
        # An `ant auth login` profile also works, so try anyway rather than bail.

    swarm = build_swarm(mode, target, a.question, cfg, a.out)
    print(f"\n{C.BOLD}Equity-research swarm{C.RESET} - {len(ROSTER)} agents, "
          f"{cfg.model}{' (MOCK)' if cfg.mock else ''}")
    print(f"{C.DIM}mode={mode} target={swarm.meta['target']}")
    print(f"budget=${cfg.budget_usd:.2f}  concurrency={cfg.api_concurrency}  "
          f"out={swarm.ws.root}{C.RESET}")
    print(f"{C.DIM}{'-' * 74}{C.RESET}")

    try:
        asyncio.run(swarm.run())
    except KeyboardInterrupt:
        swarm.stop_reason = "interrupted by operator"
    swarm.report()
    return 0


if __name__ == "__main__":
    sys.exit(main())
