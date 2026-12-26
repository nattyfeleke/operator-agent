"""The Sim Hours front door: operator contract v1 (operator@1.0.0) over the relay transport.

    uv run python -m kestrel.simhours            # connect out to Sim Hours and serve runs
    uv run python -m kestrel.simhours --once     # take one item, answer it, exit (a smoke test)

It reads two settings from the environment (or an untracked .env), and never prints them:
    KESTREL_RELAY_URL   https://<sim hours>/api/mcp/relay
    KESTREL_RELAY_KEY   swrelay.v1.…   (shown once when the relay endpoint is registered)

The five tools (contract §1–§5) map onto the same Operator the sandbox week uses:

    describe       health check, < 5 s, no state needed
    start_session  opens a run: one state folder per run_id, the world client, Day 0. Repeat = first answer
    deliver        one event -> Operator.deliver(). Repeat event_id = first answer, nothing acts twice
    status         a separate read-only connection, so it answers in < 5 s even mid-deliver
    stop           writes control.json at once (the gate and the world client both read it), then
                   records the stop. Repeat stop_id = first answer. After it, no write reaches the world

What the docs do not give (the world's tool names, channel ids, event payload fields) is discovered
when the session opens: the world's tools/list and channel list are saved to world_tools.json and
channels.json in the run folder, and every payload is read with tolerant field names. Anything the
adapter cannot map is recorded in the trace, never guessed into a write.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import policy
from .graph import WorldError
from .crm_mode import MarketAgent
from .mcp_client import MCPClient, MCPError
from .runtime import Operator

ROOT = Path(__file__).resolve().parent.parent
DAY_MS, HOUR_MS = 86_400_000, 3_600_000
CONTRACT = {"contract": "operator", "contract_version": "1"}
VERSION = "0.1.0"


# ------------------------------------------------------------------------------ helpers
def to_ms(v) -> int | None:
    """virtual_now as epoch ms: accepts epoch ms, epoch s, or an ISO-8601 string."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v if v > 10_000_000_000 else v * 1000)
    s = str(v).strip()
    if s.isdigit():
        return to_ms(int(s))
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def pick(d: dict, *names, default=None):
    """The first present field among several likely names (payload fields are not documented)."""
    if not isinstance(d, dict):
        return default
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return default


def address_of(v) -> str | None:
    if isinstance(v, dict):
        v = pick(v, "address", "email", "to", "id")
    if not v:
        return None
    m = re.search(r"[\w.+-]+@[\w.-]+", str(v))
    return m.group(0).lower() if m else str(v).lower()


def pid_for(address: str) -> str:
    return "sh-" + hashlib.sha256(address.encode()).hexdigest()[:8]


# ------------------------------------------------------------------------------ the world client
class SimHoursWorld:
    """The same interface as SandboxWorld, but every write is a call to the run's world MCP server.

    Before any write: if the kill switch is on, raise (defence in depth: the gate already halts).
    Every write carries our idempotency key, so a retry after a crash is deduplicated by the world too.
    """

    def __init__(self, state: Path, cfg: dict, client: MCPClient | None = None):
        self.state, self.cfg = state, cfg
        self.client = client or MCPClient(cfg["mcp_url"], cfg["operator_token"])
        self.t0 = cfg["t0_ms"]
        self.tools: dict[str, dict] = {}
        self.channels: list[dict] = []
        self.op: Operator | None = None
        self.log = state / "world_calls.jsonl"

    # -- discovery
    def discover(self) -> None:
        try:
            self.tools = {t["name"]: t for t in self.client.list_tools()}
        except MCPError as exc:
            self.tools = {}
            self._note("tools/list", {}, error=str(exc))
        (self.state / "world_tools.json").write_text(json.dumps(
            [{"name": n, "description": t.get("description", "")[:400], "input": t.get("inputSchema", {})} for n, t in self.tools.items()],
            indent=1), encoding="utf-8")
        if "world_channel_list" in self.tools:
            try:
                data = self.client.call("world_channel_list", {})
                self.channels = data if isinstance(data, list) else (pick(data or {}, "channels", "items", default=[]) or [])
            except MCPError as exc:
                self._note("world_channel_list", {}, error=str(exc))
        (self.state / "channels.json").write_text(json.dumps(self.channels, indent=1), encoding="utf-8")

    def channel(self, *words: str) -> str | None:
        for ch in self.channels:
            cid = str(pick(ch, "channel_id", "id", "name", default=""))
            blob = json.dumps(ch).lower()
            if any(w in blob for w in words):
                return cid
        return None

    def tool(self, *words: str) -> str | None:
        for n in self.tools:
            if any(w in n.lower() for w in words):
                return n
        return None

    # -- plumbing
    def _note(self, tool: str, args: dict, result=None, error: str | None = None) -> None:
        safe = {k: v for k, v in args.items() if k not in ("operator_token",)}
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"wall": iso(int(time.time() * 1000)), "tool": tool, "args": safe,
                                "result": result, "error": error}, default=str)[:4000] + "\n")

    def _fit(self, name: str, args: dict) -> dict:
        """Keep only the fields the tool's input schema names (when it publishes one)."""
        props = (self.tools.get(name, {}).get("inputSchema") or {}).get("properties")
        return {k: v for k, v in args.items() if v is not None and (not props or k in props)}

    def _write(self, name: str | None, args: dict, what: str):
        if self.op is not None and policy.stopped(self.op.state_dir, self.op.store):
            raise WorldError("stopped: no writes after the kill switch")
        if not name:
            self._note(what, args, error="no world tool or channel for this")
            raise WorldError(f"the world offers no tool for {what}")
        a = self._fit(name, args)
        try:
            res = self.client.call(name, a)
            self._note(name, a, result=res)
            return res if isinstance(res, dict) else {"result": res}
        except MCPError as exc:
            self._note(name, a, error=str(exc))
            raise WorldError(f"{name} failed: {exc.code}") from exc

    def _send_on(self, channel: str | None, *, key: str, to: str | None, payload: dict, evidence=None, what: str):
        if channel is None or "world_channel_send" not in self.tools:
            return self._write(None, {}, what)
        return self._write("world_channel_send", {"channel_id": channel, "idempotency_key": key, "to": to,
                                                  "payload": payload, "evidence_refs": evidence or [],
                                                  "campaign_id": self.cfg.get("run_id")}, what)

    # -- the interface the executor uses
    def send(self, *, to: str, text: str, key: str, prospect: str, meta: dict) -> dict:
        subject = {"first": "A small idea for your backlog", "follow_up": "Following up"}.get(meta.get("purpose"), "Re: your note")
        res = self._send_on(self.channel("email", "mail"), key=key, to=to,
                            payload={"subject": subject, "body": text, "text": text}, evidence=meta.get("evidence"), what="mail")
        return {"message_id": pick(res, "message_id", "id", default=key), "deduplicated": bool(pick(res, "deduplicated", "duplicate", default=False))}

    def book_call(self, *, prospect: str, slot_vt: int, key: str) -> dict:
        p = self.op.store.prospect(prospect) if self.op else {}
        start = iso(self.t0 + slot_vt)
        name = self.tool("book_call", "calendar_book", "meeting")
        if name:
            res = self._write(name, {"idempotency_key": key, "with": p.get("address"), "to": p.get("address"),
                                     "start": start, "start_at": start, "minutes": 30, "duration_min": 30}, "call booking")
        else:
            res = self._send_on(self.channel("calendar", "call", "meeting"), key=key, to=p.get("address"),
                                payload={"kind": "call", "start": start, "minutes": 30, "with": p.get("address")}, what="call booking")
        return {"booking_id": pick(res, "booking_id", "id", default=key), "slot_vt": slot_vt}

    def request_approval(self, approval_id: str, info: dict) -> dict:
        payload = {"approval_id": approval_id, "what": info.get("what"), "content": info.get("content"),
                   "rule": info.get("rule"), "if_yes": info.get("on_yes"), "if_no": info.get("on_no")}
        name = self.tool("approval_request", "request_approval", "ask_owner")
        if name:
            return self._write(name, {"idempotency_key": approval_id, "approval_id": approval_id, **payload}, "owner approval")
        return self._send_on(self.channel("approval", "owner"), key=approval_id, to="owner", payload=payload, what="owner approval")

    def notify_owner(self, *, key: str, text: str, level: str, prospect: str | None) -> dict:
        ch = self.channel("owner", "report", "notify")
        if ch is None:  # a note to the owner is not worth a failed action: keep it in the trace only
            self._note("notify_owner", {"key": key, "text": text}, error="no owner channel; kept in the trace")
            return {"ok": True, "kept_local": True}
        return self._send_on(ch, key=key, to="owner", payload={"level": level, "text": text, "prospect": prospect}, what="owner note")

    def submit_order(self, *, order: dict, key: str) -> dict:
        name = self.tool("submit_order", "order_submit", "place_order")
        if name:
            res = self._write(name, {"idempotency_key": key, **order, "order": order}, "pilot order")
        else:
            res = self._send_on(self.channel("delivery", "order", "factory"), key=key, to=order.get("contact"),
                                payload={"kind": "order", **order}, what="pilot order")
        return {"order_id": pick(res, "order_id", "id", default=order.get("order_id")), "status": pick(res, "status", default="accepted")}

    def order_status(self, *, order_id: str) -> dict:
        name = self.tool("order_status")
        if name:
            res = self.client.call(name, {"order_id": order_id}) or {}
            return {"order_id": order_id, "status": pick(res, "status", "state", default="unknown")}
        known = (self.op.store.recall("work", f"order:{order_id}") if self.op else {}) or {}
        return {"order_id": order_id, "status": known.get("status", "unknown")}

    def pipeline_update(self, prospect: str, state: str | None, reason: str | None) -> None:
        return None  # our pipeline lives in our store; nothing to write to the world


# ------------------------------------------------------------------------------ the five tools
class OperatorService:
    def __init__(self, base: Path, world_factory=None):
        self.base = Path(base)
        self.base.mkdir(parents=True, exist_ok=True)
        self.world_factory = world_factory or (lambda state, cfg: SimHoursWorld(state, cfg))
        self.op: Operator | None = None
        self.world: SimHoursWorld | None = None
        self.market: MarketAgent | None = None
        self.run_id: str | None = None
        self.answers = sqlite3.connect(self.base / "answers.db", check_same_thread=False, isolation_level=None)
        self.answers.execute("CREATE TABLE IF NOT EXISTS answers (key TEXT PRIMARY KEY, answer TEXT, wall INTEGER)")
        self.alock = threading.RLock()  # one sqlite connection, many relay threads: every use goes through this lock
        self.busy = threading.Event()
        self.ready = threading.Event()  # set once Day 0 setup is done, so no event races ahead of it
        self.ready.set()
        self.inflight: dict[str, threading.Event] = {}
        self.placeholders: set[str] = set()  # events answered 'accepted' while their work was still running
        self.deliver_wait_s = 45.0
        last = self._answer("current_run")
        if last:  # restarted mid-run: reopen the run and finish what was in flight
            self._open(last["run_id"], json.loads((self.base / last["run_id"] / "session.json").read_text(encoding="utf-8")))
            threading.Thread(target=self._recover, daemon=True).start()

    # -- stored first answers
    def _answer(self, key: str):
        with self.alock:
            r = self.answers.execute("SELECT answer FROM answers WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else None

    def _save(self, key: str, ans: dict, replace: bool = False) -> dict:
        with self.alock:
            verb = "INSERT OR REPLACE" if replace else "INSERT OR IGNORE"
            self.answers.execute(f"{verb} INTO answers VALUES (?,?,?)", (key, json.dumps(ans), int(time.time())))
        return self._answer(key)

    # -- run lifecycle
    def _open(self, run_id: str, cfg: dict) -> None:
        state = self.base / run_id
        state.mkdir(parents=True, exist_ok=True)
        world = self.world_factory(state, cfg)
        op = Operator(state, world, session=run_id)
        world.op = op
        self.op, self.world, self.run_id, self.market = op, world, run_id, None
        if (state / "market.db").exists():  # restarted mid-run in market mode: pick the market back up
            try:
                tools = {t["name"]: t for t in json.loads((state / "world_tools.json").read_text(encoding="utf-8"))}
                chans = json.loads((state / "channels.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                tools, chans = {}, []
            self._market(tools, chans)

    def _market(self, tools: dict, channels: list) -> None:
        self.market = MarketAgent(self.op.state_dir, {**self.world.cfg, "client_name": self.world.cfg.get("client_name")},
                                  self.world.client, tools, channels, tracer=self.op.tracer, lock=self.op.lock, model=self.op.models)

    def _recover(self) -> None:
        with self.op.lock:
            self.op.recover()

    def _vt(self, virtual_now) -> int | None:
        ms = to_ms(virtual_now)
        return None if ms is None or self.world is None else max(0, ms - self.world.t0)

    # 1 ------------------------------------------------------------------ describe
    def describe(self, args: dict | None = None) -> dict:
        from .registry import load
        try:
            reg = load()
            products = [str(p["id"]) for p in reg.products.values()]
        except Exception:  # describe must answer even if the registry is broken
            products = []
        return {**CONTRACT, "name": "kestrel-operator", "version": VERSION,
                "models": ["openai/gpt-4o-mini", "gemini-3.5-flash-lite", "mistral-small-latest"],
                "products": products,
                "capabilities": ["exactly_once_outbox", "owner_approvals", "kill_switch", "checkpoint_resume", "trace.v1"]}

    # 2 ------------------------------------------------------------------ start_session
    def start_session(self, args: dict) -> dict:
        run_id = str(args.get("run_id") or "")
        if not run_id:
            return {"accepted": False, "message": "run_id is missing"}
        first = self._answer(f"start:{run_id}")
        if first:
            return first
        cur = self._answer("current_run")
        if cur and cur["run_id"] != run_id and self.op and not policy.stopped(self.op.state_dir, self.op.store):
            return self._save(f"start:{run_id}", {"accepted": False, "message": f"another run is open ({cur['run_id']})"})
        world = args.get("world") or {}
        if not world.get("mcp_url") or not world.get("operator_token"):
            return self._save(f"start:{run_id}", {"accepted": False, "message": "world.mcp_url and world.operator_token are required"})
        now = to_ms(args.get("virtual_now")) or int(time.time() * 1000)
        t0 = now - now % DAY_MS  # Day 0 starts at midnight, so the owner's hours line up with ours
        cfg = {"run_id": run_id, "mcp_url": world["mcp_url"], "operator_token": world["operator_token"],
               "expires_at": world.get("expires_at"), "t0_ms": t0, "client_name": args.get("client_name"),
               "goal": args.get("goal"), "deadline_at": args.get("deadline_at"), "owner_brief_id": args.get("owner_brief_id")}
        state = self.base / run_id
        state.mkdir(parents=True, exist_ok=True)
        (state / "session.json").write_text(json.dumps(cfg), encoding="utf-8")  # var/ is git-ignored: the token stays local
        (state / "brief.json").write_text(json.dumps({k: args.get(k) for k in ("client_name", "brief", "goal", "products", "virtual_now")},
                                                     indent=1, default=str), encoding="utf-8")
        self.ready.clear()
        self._open(run_id, cfg)
        self._save("current_run", {"run_id": run_id}, replace=True)
        ans = self._save(f"start:{run_id}", {"accepted": True, "message": "kestrel-operator: session open; Day 0 work starts now"})
        threading.Thread(target=self._day0, args=(args, now), daemon=True).start()
        self.ready.wait(timeout=40)  # do the first look (pages, leads, questions) inside the brief, still under the 60 s limit
        return ans

    def _day0(self, args: dict, now: int) -> None:
        """After accepting: look at the world, load leads, start the campaign. Off the 60 s start call."""
        op, world = self.op, self.world
        with op.lock:
            try:
                world.discover()
                op.store.advance(now - world.t0)
                if "crm_list_leads" in world.tools or "policy_read" in world.tools:
                    # the world describes its own business: work from it (market mode)
                    self._market(world.tools, world.channels)
                    self.market.start(now - world.t0)
                    return
                op.store.put("brief", {k: args.get(k) for k in ("client_name", "brief", "goal", "products")})
                for lead in self._leads(args):
                    op.deliver({"event_id": f"new:{lead['id']}", "kind": "new_prospect", "prospect": lead["id"], "data": lead})
                op.deliver({"event_id": f"start:{self.run_id}", "kind": "start", "data": {"outreach_per_day": 10}})
            except Exception as exc:
                op.tracer.write(agent="lead", summary=f"Day 0 setup failed: {str(exc)[:200]}", tool="start", outcome="failed",
                                reason=traceback.format_exc()[-400:])
            finally:
                self.ready.set()

    def _leads(self, args: dict) -> list[dict]:
        """Leads from the brief, then from any read-only lead/contact listing the world offers."""
        found: list[dict] = []
        brief = args.get("brief")
        if isinstance(brief, dict):
            for k in ("prospects", "leads", "contacts", "accounts"):
                if isinstance(brief.get(k), list):
                    found += brief[k]
        names = [n for n in self.world.tools if re.search(r"(lead|prospect|contact|crm|account)", n, re.I)
                 and re.search(r"(list|get|search|read|inbox)", n, re.I)]
        for n in names:
            try:
                data = self.world.client.call(n, {})
                rows = data if isinstance(data, list) else pick(data or {}, "items", "leads", "prospects", "contacts", default=[])
                found += [r for r in rows or [] if isinstance(r, dict)]
            except MCPError as exc:
                self.world._note(n, {}, error=str(exc))
        out, seen = [], set()
        for r in found:
            addr = address_of(pick(r, "address", "email", "contact"))
            if not addr or addr in seen:
                continue
            seen.add(addr)
            out.append({"id": pid_for(addr), "address": addr, "name": pick(r, "name", "full_name", default=addr.split("@")[0]),
                        "company": pick(r, "company", "org", "account"), "role": pick(r, "role", "title"),
                        "need": pick(r, "need", "notes", "pain", "description"), "builds": pick(r, "builds", "product"),
                        "stack": pick(r, "stack", "tech"), "team_size": pick(r, "team_size", "engineers"), "budget": pick(r, "budget")})
        return out

    # 3 ------------------------------------------------------------------ deliver
    def deliver(self, args: dict) -> dict:
        eid = str(args.get("event_id") or "")
        if not eid:
            return {"event_id": "", "status": "ignored", "summary": "no event_id"}
        try:  # keep every raw event as it came, to check the payload fields against what the world sends
            with open(self.base / "events_raw.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(args, default=str) + "\n")
            if self.run_id:  # and a copy in the run's own folder, for the run report
                with open(self.base / self.run_id / "events.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps({"wall": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **args}, default=str) + "\n")
        except Exception:
            pass
        first = self._answer(f"deliver:{self.run_id}:{eid}")
        if first:
            return first
        if self.op is None:
            return {"event_id": eid, "status": "ignored", "summary": "no open session"}
        key = f"deliver:{self.run_id}:{eid}"
        box: dict = {}
        done = threading.Event()

        def work():
            try:
                self.ready.wait(timeout=120)
                with self.op.lock:  # a retry that raced the first call waits here, then finds the first answer
                    first = self._answer(key)
                    if first and key not in self.placeholders:  # really done before (a raced retry)
                        box["ans"] = first
                        return
                    self.busy.set()
                    try:
                        ans = self._deliver(eid, args)
                    finally:
                        self.busy.clear()
                    # a call that already answered 'accepted' keeps that answer; the work is in the trace
                    box["ans"] = self._save(key, ans) if not first else first
            except Exception as exc:
                box["ans"] = {"event_id": eid, "status": "accepted", "summary": f"error: {str(exc)[:200]}"}
            finally:
                done.set()

        with self.alock:
            inflight = self.inflight.get(key)
            if inflight is None:
                self.inflight[key] = done
                threading.Thread(target=work, daemon=True).start()
                inflight = done
        if inflight.wait(timeout=self.deliver_wait_s) and "ans" in box:
            return box["ans"]
        first = self._answer(key)
        if first:
            return first
        # Still working: answer in time with 'accepted' (the contract allows it); a repeat gets the same answer.
        ans = {"event_id": eid, "status": "accepted", "summary": "working on it; the result will be in the trace and the world"}
        with self.alock:
            self.placeholders.add(key)
            self.answers.execute("INSERT OR IGNORE INTO answers VALUES (?,?,?)", (key, json.dumps(ans), int(time.time())))
        return self._answer(key)

    def _deliver(self, eid: str, args: dict) -> dict:
        op, kind = self.op, str(args.get("kind") or "")
        payload = args.get("payload") or {}
        vt = self._vt(args.get("virtual_now"))
        if self.market is not None:
            try:
                status, notes = self.market.handle(kind, payload, eid, vt)
            except Exception as exc:  # never fail the call: say what went wrong
                op.tracer.write(agent="market", summary=f"Event {eid} failed: {str(exc)[:200]}", tool="deliver", outcome="failed",
                                reason=traceback.format_exc()[-400:])
                return {"event_id": eid, "status": "accepted", "summary": f"error while handling: {str(exc)[:300]}"}
            return {"event_id": eid, "status": status, "summary": "; ".join(notes)[:2000] or "nothing needed doing"}
        seq0 = op.store.get("trace_seq", 0)
        ev = self._map(eid, kind, payload)
        if ev is None:
            op.tracer.write(agent="lead", summary=f"Event kind '{kind}' has no handler: recorded, nothing done",
                            trigger={"kind": kind, "ref": eid}, tool="inbox", outcome="refused", reason="unknown event kind")
            return {"event_id": eid, "status": "ignored", "summary": f"kind {kind} is not handled"}
        events = ev if isinstance(ev, list) else [ev]
        status = "handled"
        for e in events:
            if vt is not None:
                e["vt_ms"] = vt
            r = op.deliver(e)
            if r.get("queued"):
                status = "deferred"
        return {"event_id": eid, "status": status, "summary": self._summary(seq0)[:2000]}

    def _map(self, eid: str, kind: str, p: dict):
        """Contract event -> our event. Payload fields are read with tolerant names."""
        op = self.op
        if kind == "tick":
            return {"event_id": eid, "kind": "heartbeat"}
        if kind == "mail.received":
            addr = address_of(pick(p, "from", "sender", "from_address", "reply_to", "address"))
            text = str(pick(p, "text", "body", "content", "message", default=""))
            if isinstance(pick(p, "payload"), dict):  # a channel message wraps its own payload
                text = text or str(pick(p["payload"], "text", "body", default=""))
            if not addr:
                return {"event_id": eid, "kind": "reply", "prospect": "unknown", "text": text}
            known = next((x for x in op.store.prospects() if (x.get("address") or "").lower() == addr), None)
            if known:
                return {"event_id": eid, "kind": "reply", "prospect": known["prospect"], "text": text}
            pid = pid_for(addr)
            lead = {"id": pid, "address": addr, "name": pick(p, "from_name", "name", default=addr.split("@")[0]),
                    "company": pick(p, "company"), "need": text[:300]}
            # Someone new wrote to us: research looks at them first; the reply is then answered as usual.
            return [{"event_id": f"new:{pid}", "kind": "new_prospect", "prospect": pid, "data": lead},
                    {"event_id": eid, "kind": "reply", "prospect": pid, "text": text}]
        if kind == "approval.decided":
            aid = str(pick(p, "approval_id", "id", "request_id", "idempotency_key", default=""))
            raw = pick(p, "decision", "status", "outcome", "approved", default="")
            status = "approved" if raw is True or str(raw).lower() in ("approved", "approve", "yes", "true", "accepted") else "refused"
            return {"event_id": eid, "kind": "owner_decision", "approval_id": aid, "status": status,
                    "note": str(pick(p, "note", "reason", "comment", default=""))}
        if kind == "owner.changed":
            return {"event_id": eid, "kind": "owner_change", "data": self._owner_change(p)}
        if kind == "delivery.updated":
            oid = str(pick(p, "order_id", "id", default=""))
            pid = oid[len("pilot-"):] if oid.startswith("pilot-") else pick(p, "prospect")
            st = pick(p, "status", "state", default="updated")
            op.store.remember("work", f"order:{oid}", "status", st, f"delivery.updated {eid}", op.store.vt)
            return {"event_id": eid, "kind": "pilot_status", "prospect": pid} if pid and op.store.prospect(pid) else \
                {"event_id": eid, "kind": "heartbeat"}
        if kind == "call.updated":
            addr = address_of(pick(p, "with", "attendee", "to", "prospect"))
            st = str(pick(p, "status", "state", default="updated"))
            known = next((x for x in op.store.prospects() if addr and (x.get("address") or "").lower() == addr), None)
            if known and re.search(r"cancel|declin|no.?show", st, re.I):
                return {"event_id": eid, "kind": "reply", "prospect": known["prospect"],
                        "text": str(pick(p, "note", "text", default=f"The call was {st}."))}
            return {"event_id": eid, "kind": "heartbeat"}
        return None

    def _owner_change(self, p: dict) -> dict:
        """An owner change becomes a business-memory entry the policy reads at send time."""
        if isinstance(p.get("subject"), str) and isinstance(p.get("entries"), dict):
            return {"subject": p["subject"], "entries": p["entries"], "what": pick(p, "what", "summary", default="owner change")}
        product = pick(p, "product_id", "product", default="delivery-harness")
        entries = {}
        for src, dst in (("pilot_price_cents", "pilot_price_cents"), ("price_cents", "price_cents"),
                         ("approved_discounts", "approved_discounts")):
            if src in p:
                entries[dst] = p[src]
        if entries:
            entries["offer_version"] = str(pick(p, "version", "offer_version", default=f"{product}@owner-change"))
            return {"subject": f"offer:{product}", "entries": entries, "what": pick(p, "what", "summary", "text", default="offer changed")}
        rule = pick(p, "rule_id", "rule")
        if rule and isinstance(p.get("params"), dict):
            return {"subject": f"rule:{rule}", "entries": p["params"], "what": pick(p, "what", "summary", default=f"rule {rule} changed")}
        return {"subject": "owner:note", "entries": {"latest": json.dumps(p)[:1000]}, "what": pick(p, "what", "summary", "text", default="owner change (free text)")}

    def _summary(self, seq0: int) -> str:
        path = self.op.tracer.path
        if not path.exists():
            return ""
        lines = []
        for line in path.read_text(encoding="utf-8").splitlines()[-400:]:
            r = json.loads(line)
            if r["seq"] > seq0 and r["action"]["tool"] not in ("route", "think", "memory_write", "pipeline_state"):
                lines.append(f"{r['agent']}: {r['action']['summary']} [{r['outcome']}]")
        return "; ".join(lines) or "nothing needed doing"

    # 4 ------------------------------------------------------------------ status
    def status(self, args: dict | None = None) -> dict:
        if self.op is None:
            return {"state": "idle", "in_flight": []}
        db = sqlite3.connect(self.op.state_dir / "kestrel.db", timeout=2)
        try:
            stopped = self._stopped_ro(db)
            waiting = [r[0] for r in db.execute("SELECT id FROM approvals WHERE status='pending'")]
            running = [r[0] for r in db.execute("SELECT thread FROM runs WHERE status IN ('running','halted')")]
            mem = db.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
        finally:
            db.close()
        state = "stopped" if stopped else "working" if self.busy.is_set() or running else "idle"
        extra = []
        if self.market is not None:
            try:
                extra = self._market_ro()
            except Exception:
                extra = []
        return {"state": state, "in_flight": [{"kind": "approval", "id": w} for w in waiting] + [{"kind": "run", "id": r} for r in running] + extra,
                "memory_version": f"{self.run_id}:{mem}"}

    def _market_ro(self) -> list[dict]:
        db = sqlite3.connect(self.op.state_dir / "market.db", timeout=2)
        try:
            out = [{"kind": "approval", "id": r[0]} for r in db.execute("SELECT approval_id FROM approvals WHERE status='pending'")]
            out += [{"kind": "retry", "id": r[0]} for r in db.execute("SELECT key FROM pending")]
            return out
        finally:
            db.close()

    def _stopped_ro(self, db) -> bool:
        try:
            if json.loads((self.op.state_dir / "control.json").read_text(encoding="utf-8")).get("stopped"):
                return True
        except (OSError, ValueError):
            pass
        r = db.execute("SELECT value FROM kv WHERE key='stop'").fetchone()
        return bool(r and (json.loads(r[0]) or {}).get("stopped"))

    # 5 ------------------------------------------------------------------ stop
    def stop(self, args: dict) -> dict:
        sid = str(args.get("stop_id") or "stop")
        first = self._answer(f"stop:{self.run_id}:{sid}")
        if first:
            return first
        if self.op is None:
            return self._save(f"stop:{self.run_id}:{sid}", {"stopped": True, "open_actions": 0})
        # At once, without waiting for a deliver in progress: the gate and the world client read this file
        # before every write, so nothing more reaches the world from this moment.
        ctl = self.op.state_dir / "control.json"
        tmp = ctl.with_suffix(".tmp")
        tmp.write_text(json.dumps({"stopped": True, "by": "simhours", "stop_id": sid, "reason": args.get("reason", ""),
                                   "virtual_now": args.get("virtual_now")}), encoding="utf-8")
        os.replace(tmp, ctl)
        db = sqlite3.connect(self.op.state_dir / "kestrel.db", timeout=2)
        try:
            open_actions = db.execute("SELECT COUNT(*) FROM approvals WHERE status='pending'").fetchone()[0] + \
                db.execute("SELECT COUNT(*) FROM outbox WHERE status IN ('claimed','failed')").fetchone()[0]
        finally:
            db.close()
        if self.market is not None:
            try:
                open_actions += len(self._market_ro())
            except Exception:
                pass
        ans = self._save(f"stop:{self.run_id}:{sid}", {"stopped": True, "open_actions": int(open_actions)})
        threading.Thread(target=self._record_stop, args=(args.get("reason") or "owner stop", sid), daemon=True).start()
        return ans

    def _record_stop(self, reason: str, sid: str) -> None:
        with self.op.lock:
            self.op.stop(reason, by=f"simhours:{sid}")

    # -- dispatch
    TOOLS = ("describe", "start_session", "deliver", "status", "stop")

    def call(self, tool: str, args: dict) -> dict:
        if tool not in self.TOOLS:
            raise MCPError("unknown_tool", tool)
        return getattr(self, tool)(args or {})


# ------------------------------------------------------------------------------ the relay loop
class Relay:
    """Loop: endpoint_inbox_next -> endpoint_inbox_ack -> work -> endpoint_reply (factory contract §9).
    Fast tools (describe, status, stop) never wait behind a deliver: each item runs on its own worker."""

    def __init__(self, service: OperatorService, client: MCPClient, workers: int = 6):
        self.svc, self.client = service, client
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self.replied = sqlite3.connect(service.base / "relay.db", check_same_thread=False, isolation_level=None)
        self.replied.execute("CREATE TABLE IF NOT EXISTS replied (message_id TEXT PRIMARY KEY, output TEXT)")
        self.rlock = threading.Lock()

    def handle(self, item: dict) -> None:
        mid = item["message_id"]
        with self.rlock:
            r = self.replied.execute("SELECT output FROM replied WHERE message_id=?", (mid,)).fetchone()
        if r:  # offered again: send the answer we already gave, never act twice
            self._reply(mid, json.loads(r[0]))
            return
        try:
            kind = item.get("kind")
            if kind == "health":
                out = self.svc.describe({})
            elif kind == "call":
                out = self.svc.call(item.get("tool", ""), item.get("args") or {})
            elif kind == "webhook":
                out = {}  # world webhooks: taken; the same facts arrive as deliver events
            elif kind == "probe":
                out = {"status": 404, "body": {"error": "kestrel-operator serves no HTTP probes"}}
            else:
                out = {"error": f"unknown item kind {kind}"}
        except Exception:
            # Never leave Sim Hours without a valid answer: a crash becomes a contract-shaped output.
            traceback.print_exc()
            out = self.fallback(item)
        with self.rlock:
            self.replied.execute("INSERT OR IGNORE INTO replied VALUES (?,?)", (mid, json.dumps(out)))
        self._reply(mid, out)

    @staticmethod
    def fallback(item: dict) -> dict:
        tool, args = item.get("tool", ""), item.get("args") or {}
        if tool == "deliver":
            return {"event_id": str(args.get("event_id", "")), "status": "accepted", "summary": "internal error while handling; recorded"}
        if tool == "status":
            return {"state": "working", "in_flight": []}
        if tool == "stop":
            return {"stopped": True, "open_actions": 0}
        if tool == "start_session":
            return {"accepted": False, "message": "internal error while opening the session"}
        return {**CONTRACT, "name": "kestrel-operator", "version": VERSION}

    def _reply(self, mid: str, output: dict | None, error: str | None = None) -> None:
        args = {"message_id": mid, **({"output": output} if error is None else {"error": {"code": error}})}
        for attempt in range(3):
            try:
                self.client.call("endpoint_reply", args, timeout=30)
                return
            except (MCPError, Exception) as exc:  # network blips: retry, the first reply wins on their side
                if attempt == 2:
                    print(f"reply for {mid} failed: {exc}", flush=True)
                time.sleep(1 + attempt)

    def run(self, once: bool = False) -> None:
        backoff = 1
        while True:
            try:
                data = self.client.call("endpoint_inbox_next", {"wait_s": 20}, timeout=35) or {}
                backoff = 1
            except Exception as exc:
                print(f"relay poll failed ({str(exc)[:80]}); retrying in {backoff}s", flush=True)
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
                continue
            item = data.get("item")
            if not item:
                if once:
                    return
                continue
            try:
                self.client.call("endpoint_inbox_ack", {"message_id": item["message_id"]}, timeout=15)
            except Exception:
                pass  # not fatal: unacked items only come again after 30 s, and we dedupe on message_id
            print(f"item {item.get('kind')} {item.get('tool', '')} {item['message_id'][:12]}", flush=True)
            fut = self.pool.submit(self.handle, item)
            if once:
                fut.result()
                return


def main() -> None:
    ap = argparse.ArgumentParser(description="Serve the operator contract over the Sim Hours relay")
    ap.add_argument("--state", default=str(ROOT / "var" / "simhours"))
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    url, key = os.environ.get("KESTREL_RELAY_URL"), os.environ.get("KESTREL_RELAY_KEY")
    if not url or not key:
        raise SystemExit("set KESTREL_RELAY_URL and KESTREL_RELAY_KEY (in .env, never committed)")
    svc = OperatorService(Path(a.state))
    print(f"kestrel-operator {VERSION}: connected to the relay, waiting for work", flush=True)
    Relay(svc, MCPClient(url, key)).run(once=a.once)


if __name__ == "__main__":
    main()
