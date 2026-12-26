"""Live dashboard for the operator agent. Standard library only.

    python -m dashboard.server                 # reads ./var
    python -m dashboard.server --state var-demo --port 8800

It listens on 127.0.0.1 only. It reads the agent's trace files and pushes a
fresh view to the browser whenever a file changes (server-sent events). The one
thing it writes is the kill switch (control.json), and every press is appended
to control.log.jsonl so the stop is on record.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import state as state_mod

STATIC = Path(__file__).resolve().parent / "static"
POLL_S = 0.5
KEEPALIVE_S = 15


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_control(root: Path, stopped: bool, reason: str) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    rec = {"stopped": stopped, "at": _now_iso(), "by": "owner (dashboard)", "reason": reason[:300]}
    tmp = root / "control.json.tmp"
    tmp.write_text(json.dumps(rec), encoding="utf-8")
    os.replace(tmp, root / "control.json")  # atomic: the agent never reads half a file
    with open(root / "control.log.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


class Handler(BaseHTTPRequestHandler):
    root: Path = state_mod.state_dir()
    server_version = "operator-dashboard/1"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._json(200, state_mod.build(self.root))
        elif path == "/api/stream":
            self._stream()
        else:
            self._json(404, {"error": "not_found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        # Only the dashboard page may press the switch: a custom header a cross-site form cannot send.
        if self.headers.get("X-Dashboard") != "1":
            self._json(403, {"error": "forbidden"})
            return
        length = min(int(self.headers.get("Content-Length") or 0), 4096)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = {}
        reason = str(body.get("reason") or "")
        if path == "/api/stop":
            self._json(200, write_control(self.root, True, reason or "stopped from the dashboard"))
        elif path == "/api/resume":
            self._json(200, write_control(self.root, False, reason or "resumed from the dashboard"))
        else:
            self._json(404, {"error": "not_found"})

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last_sig, last_beat = None, time.monotonic()
        try:
            while True:
                sig = state_mod.signature(self.root)
                if sig != last_sig:
                    last_sig = sig
                    data = json.dumps(state_mod.build(self.root))
                    self.wfile.write(f"event: state\ndata: {data}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_beat = time.monotonic()
                elif time.monotonic() - last_beat > KEEPALIVE_S:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_beat = time.monotonic()
                time.sleep(POLL_S)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return


def main() -> None:
    ap = argparse.ArgumentParser(description="Operator agent live dashboard")
    ap.add_argument("--state", help="state directory (default: OPERATOR_STATE_DIR or ./var)")
    ap.add_argument("--port", type=int, default=8800)
    args = ap.parse_args()
    if args.state:
        Handler.root = Path(args.state).resolve()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    print(f"Dashboard: http://localhost:{args.port}  (reading {Handler.root})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
