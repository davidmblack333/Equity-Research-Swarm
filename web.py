"""Browser dashboard for the equity-research swarm.

Serves dashboard.html on localhost and exposes the live run state as JSON. You
start runs from the browser, watch all 16 agents light up as they work, and read
the artifacts they file -- no terminal needed after launch.

    python web.py                 # opens http://127.0.0.1:8765
    python web.py --port 9000 --no-browser

Standard library only: http.server in a thread, the swarm on an asyncio loop in
the main thread. Bound to 127.0.0.1 -- this is a local tool, not a service.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import swarm as S

HERE = Path(__file__).parent
DASHBOARD = HERE / "dashboard.html"


class App:
    """Owns at most one run at a time, plus the loop it runs on."""

    def __init__(self, loop: asyncio.AbstractEventLoop, out: str):
        self.loop = loop
        self.out = out
        self.swarm: S.Swarm | None = None
        self.task: asyncio.Task | None = None
        self.error = ""

    # ---------------- lifecycle ----------------

    def start(self, params: dict) -> dict:
        if self.swarm is not None and not self.swarm.done.is_set():
            return {"ok": False, "error": "A run is already in progress."}

        mode = params.get("mode", "tickers")
        target = (params.get("target") or "").strip()
        if not target:
            return {"ok": False, "error": "Give it a universe: tickers, a theme, or a screen."}

        mock = bool(params.get("mock"))
        if not mock and not S.have_credentials():
            return {
                "ok": False,
                "error": ("No Claude credentials found. Either run `ant auth login` "
                          "in a terminal, or set ANTHROPIC_API_KEY, then restart "
                          "the launcher. Or tick Mock mode to run for $0."),
            }

        try:
            cfg = S.Config(
                model=params.get("model") or "claude-opus-5",
                budget_usd=max(0.10, float(params.get("budget", 5.0))),
                api_concurrency=max(1, int(params.get("concurrency", 6))),
                max_minutes=max(1.0, float(params.get("max_minutes", 45))),
                max_turns_per_agent=max(1, int(params.get("max_turns", 12))),
                mock=mock,
                # Real calls take seconds; give mock runs comparable pacing so
                # the dashboard is actually watchable rather than over instantly.
                mock_latency=max(0.0, float(params.get("mock_delay", 1.2))),
                mock_seed=int(params.get("mock_seed", 0)),
            )
        except (TypeError, ValueError) as e:
            return {"ok": False, "error": f"Bad settings: {e}"}

        self.error = ""
        sw = S.build_swarm(mode, target, params.get("question"), cfg, self.out)
        self.swarm = sw

        async def runner():
            try:
                await sw.run()
            except Exception as e:                      # surface, don't swallow
                self.error = f"{type(e).__name__}: {e}"
                sw.stop_reason = f"crashed: {self.error}"
                sw.done.set()
            finally:
                sw.report()

        self.task = self.loop.create_task(runner())
        return {"ok": True, "meta": sw.meta}

    def stop(self) -> dict:
        if self.swarm is None or self.swarm.done.is_set():
            return {"ok": False, "error": "Nothing is running."}
        self.swarm.stop_reason = "stopped from the dashboard"
        self.loop.call_soon_threadsafe(self.swarm.done.set)
        return {"ok": True}

    # ---------------- reads ----------------

    def state(self, since: int) -> dict:
        if self.swarm is None:
            return {
                "idle": True,
                "error": self.error,
                "have_credentials": S.have_credentials(),
                "credential_source": S.credential_source(),
                "roster": [
                    {"name": a.name, "title": a.title, "effort": a.effort,
                     "search": a.search, "director": a.director, "task": a.task}
                    for a in S.ROSTER
                ],
            }
        snap = self.swarm.snapshot(since)
        snap["idle"] = False
        snap["error"] = self.error
        snap["roster_tasks"] = {a.name: a.task for a in S.ROSTER}
        return snap

    def artifact(self, path: str) -> tuple[bool, str]:
        if self.swarm is None:
            return False, "No run yet."
        try:
            return True, self.swarm.ws.read(path)
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SwarmDash/1.0"

        def log_message(self, *a):        # keep the swarm's own log readable
            pass

        # -------- helpers --------
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200) -> None:
            self._send(code, json.dumps(obj, default=str).encode("utf-8"),
                       "application/json; charset=utf-8")

        # -------- routes --------
        def do_GET(self) -> None:
            u = urlparse(self.path)
            q = parse_qs(u.query)

            if u.path in ("/", "/index.html"):
                if not DASHBOARD.exists():
                    return self._send(500, b"dashboard.html is missing", "text/plain")
                return self._send(200, DASHBOARD.read_bytes(),
                                  "text/html; charset=utf-8")

            if u.path == "/state":
                since = int((q.get("since") or ["0"])[0])
                return self._json(app.state(since))

            if u.path == "/artifact":
                path = (q.get("path") or [""])[0]
                ok, body = app.artifact(path)
                return self._json({"ok": ok, "path": path, "content": body})

            self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:
            u = urlparse(self.path)
            try:
                n = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._json({"ok": False, "error": "bad JSON"}, 400)

            if u.path == "/start":
                # The HTTP server runs in its own thread, so creating the run's
                # task has to hop onto the asyncio loop.
                ev = threading.Event()
                result: dict = {}

                def go():
                    try:
                        result.update(app.start(payload))
                    except Exception as e:
                        result.update({"ok": False, "error": f"{type(e).__name__}: {e}"})
                    finally:
                        ev.set()

                app.loop.call_soon_threadsafe(go)
                ev.wait(timeout=20)
                return self._json(result or {"ok": False, "error": "start timed out"})

            if u.path == "/stop":
                return self._json(app.stop())

            self._json({"ok": False, "error": "not found"}, 404)

    return Handler


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Web dashboard for the research swarm.")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--out", default="workspace")
    p.add_argument("--no-browser", action="store_true")
    a = p.parse_args(argv)

    S._enable_ansi()
    mimetypes.init()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = App(loop, a.out)

    httpd = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(app))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    url = f"http://127.0.0.1:{a.port}"
    creds = "yes" if S.have_credentials() else "no -- use Mock mode, or set ANTHROPIC_API_KEY"
    print(f"\n{S.C.BOLD}Swarm dashboard{S.C.RESET}  {url}")
    print(f"{S.C.DIM}{len(S.ROSTER)} agents ready   credentials: {creds}")
    print(f"Ctrl+C to quit. Runs write to ./{a.out}/{S.C.RESET}\n")

    if not a.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        loop.run_forever()
    except KeyboardInterrupt:
        print("\nshutting down")
        if app.swarm and not app.swarm.done.is_set():
            app.swarm.done.set()
    finally:
        httpd.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
