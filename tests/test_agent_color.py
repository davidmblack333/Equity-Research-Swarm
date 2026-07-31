"""Agent colours must be stable across runs -- they keyed off hash(), which
Python randomises per process unless PYTHONHASHSEED is pinned."""
import os
import subprocess
import sys
import zlib

import swarm as S
from swarm import AGENT_COLORS, Agent

REPO = os.path.dirname(os.path.abspath(S.__file__))


def _color(name):
    spec = next(a for a in S.ROSTER if a.name == name)
    return Agent(spec, "sys", []).color


def test_color_is_crc32_of_name():
    name = "research-director"
    expected = AGENT_COLORS[zlib.crc32(name.encode()) % len(AGENT_COLORS)]
    assert _color(name) == expected
    assert _color(name) == _color(name)          # stable within a process


def test_color_stable_across_process_hash_seeds():
    """The point of the fix: colour must not depend on PYTHONHASHSEED."""
    snippet = (
        "import swarm as S; from swarm import Agent;"
        "print(Agent(next(a for a in S.ROSTER if a.name=='research-director'),'s',[])"
        ".color.encode().hex())"
    )
    outs = set()
    for seed in ("0", "1", "12345", "99999"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        r = subprocess.run([sys.executable, "-c", snippet], cwd=REPO,
                           capture_output=True, text=True, env=env)
        assert r.returncode == 0, r.stderr
        outs.add(r.stdout.strip())
    assert len(outs) == 1, f"colour varied across PYTHONHASHSEED: {outs}"
