"""Make `import swarm` work no matter where pytest is invoked from."""
import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve().parent
for _p in (str(_HERE.parent), str(_HERE)):   # repo root, then tests/
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_api(monkeypatch):
    """Prove the suite never touches the network: fail any test that tries to
    construct a real Anthropic client. Mock-mode runs never do."""
    import anthropic

    def _boom(*a, **k):
        raise RuntimeError("test attempted to construct a real Anthropic API client")

    monkeypatch.setattr(anthropic.AsyncAnthropic, "__init__", _boom, raising=False)
