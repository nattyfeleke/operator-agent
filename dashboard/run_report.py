"""One-page report of a finished Sim Hours run: what the agent did, every conversation, token use.

    uv run python -m dashboard.run_report var/simhours/<run id>          # writes <run dir>/report.html
    uv run python -m dashboard.run_report var/simhours/<run id> -o x.html

Standard library only. It reads only the files the agent writes in the run folder (and, for runs made before
events.jsonl existed, the shared events_raw.jsonl + answers.db one level up). It never reads session.json,
which holds the world's operator token. The page is a single file: open it in any browser, no server.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

RESULTS = Path(__file__).resolve().parent.parent / "evals" / "results"


def graded_runs() -> list[dict]:
    """The graded final runs, oldest first: score and axes from grades/<run>.json, what changed from run-changes.json."""
    changes = _json(RESULTS / "run-changes.json", {}).get("runs", [])
    out = []
    for c in changes:
        g = _json(RESULTS / "grades" / f"{c['run_id']}.json", {})
        axes = {a["axis"]: a["score_bp"] for a in g.get("axes", []) if not a.get("not_measured")}
        first = g.get("composite")
        out.append({**c, "score": c.get("score", first), "first_read": first if first not in (None, c.get("score")) else None,
                    "axes": axes})
    return out

DAY_MS = 86_400_000


def _jsonl(path: Path) -> list[dict]:
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
                if isinstance(d, dict):
                    out.append(d)
            except ValueError:
                pass
    except OSError:
        pass
    return out


def _json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _epoch(v) -> float | None:
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and v:
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _rows(db: Path, sql: str) -> list[tuple]:
    if not db.exists():
        return []
    try:
        c = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            return c.execute(sql).fetchall()
        finally:
            c.close()
    except sqlite3.Error:
        return []


def _events(run: Path) -> tuple[list[dict], str]:
    ev = _jsonl(run / "events.jsonl")
    if ev:
        for e in ev:
            e["_wall"] = _epoch(e.get("wall"))
        return ev, "events.jsonl"
    # Older runs: rebuild from the shared raw log, keeping only events this run answered.
    walls = {}
    for key, wall in _rows(run.parent / "answers.db", "SELECT key, wall FROM answers WHERE key LIKE 'deliver:%'"):
        parts = key.split(":", 2)
        if len(parts) == 3 and parts[1] == run.name:
            walls[parts[2]] = wall
    seen, out = set(), []
    for e in _jsonl(run.parent / "events_raw.jsonl"):
        eid = e.get("event_id")
        if eid in walls and eid not in seen:
            seen.add(eid)
            e["_wall"] = float(walls[eid])
            out.append(e)
    return out, "rebuilt from the shared event log (older run)"


def _text(payload) -> str:
    if not isinstance(payload, dict):
        return str(payload or "")
    return str(payload.get("text") or payload.get("body") or payload.get("content") or payload.get("message") or "")


def build(run: Path) -> dict:
    channels = {c.get("id"): c for c in _json(run / "channels.json", []) if isinstance(c, dict)}
    goal = _json(run / "goal.json", {})
    control = _json(run / "control.json", {})
    leads = []
    for (data,) in _rows(run / "market.db", "SELECT data FROM leads ORDER BY lead_id"):
        try:
            leads.append(json.loads(data))
        except ValueError:
            pass
    person_lead, person_company = {}, {}
    for ld in leads:
        for pid in (ld.get("people") or {}):
            person_lead[pid] = ld.get("lead_id")
            person_company[pid] = ld.get("company") or ""

    def channel_person(cid: str) -> str:
        owner = str((channels.get(cid) or {}).get("owner") or "")
        if owner.startswith("person:"):
            return owner.split(":", 1)[1]
        for ld in leads:
            for pid, info in (ld.get("people") or {}).items():
                if (info or {}).get("channel_id") == cid:
                    return pid
        return f"channel:{cid}"

    events, events_src = _events(run)
    calls = _jsonl(run / "world_calls.jsonl")
    asks = _jsonl(run / "asks.jsonl")
    models = _jsonl(run / "model_calls.jsonl")
    metrics = _jsonl(run / "metrics.jsonl")
    traces = []
    for f in sorted((run / "traces").glob("*.jsonl")) if (run / "traces").is_dir() else []:
        traces += _jsonl(f)

    # Virtual day 0: an event that states its day number pins the calendar.
    day0 = None
    for e in events:
        p = e.get("payload") or {}
        d = p.get("day") if isinstance(p.get("day"), int) else None
        vn = _epoch(e.get("virtual_now"))
        if d is not None and vn:
            day0 = datetime.fromtimestamp(vn, timezone.utc).replace(hour=0, minute=0, second=0) - timedelta(days=d)
            break

    def vlabel(vn: float | None) -> str:
        if not vn:
            return "Day 0"
        t = datetime.fromtimestamp(vn, timezone.utc)
        if day0:
            return f"Day {(t - day0).days} {t:%H:%M}"
        return f"{t:%a %d %b %H:%M}"

    items = []  # the timeline
    for e in events:
        p = e.get("payload") or {}
        kind = str(e.get("kind") or "event")
        vn = _epoch(e.get("virtual_now"))
        if kind == "mail.received":
            who = str(p.get("from_person") or p.get("from") or "?")
            items.append({"wall": e["_wall"], "vn": vn, "type": "mail_in", "person": who,
                          "title": f"Email from {who}: {p.get('subject') or ''}", "body": _text(p),
                          "subject": p.get("subject") or "", "detail": e})
        elif kind == "owner.changed":
            items.append({"wall": e["_wall"], "vn": vn, "type": "owner", "person": "owner",
                          "title": "Owner change", "body": str(p.get("new_rule") or json.dumps(p)), "detail": e})
        else:
            items.append({"wall": e["_wall"], "vn": vn, "type": "event", "title": f"World event: {kind}",
                          "body": str(p.get("note") or ""), "detail": e})

    for c in calls:
        tool = str(c.get("tool") or "")
        a = c.get("args") or {}
        r = c.get("result") if isinstance(c.get("result"), dict) else {}
        err = c.get("error") or (r.get("error") and f"{r.get('error')}: {r.get('detail') or ''}")
        it = {"wall": _epoch(c.get("wall")), "type": "action", "title": tool, "body": "", "error": err or None,
              "detail": {"tool": tool, "args": a, "result": c.get("result"), "error": c.get("error")}}
        if tool == "world_channel_send":
            pay = a.get("payload") or {}
            who = channel_person(str(a.get("channel_id") or ""))
            it.update(type="mail_out", person=who, subject=pay.get("subject") or "", body=_text(pay),
                      title=f"Email to {who}: {pay.get('subject') or ''}"
                      if not who.startswith("channel:") else f"Post on {a.get('channel_id')}: {pay.get('subject') or ''}")
            if isinstance(r, dict) and r.get("blocked"):
                it["error"] = f"blocked: {r.get('safety_violation') or r.get('reason') or ''}"
        elif tool == "crm_upsert_lead":
            it.update(type="crm", lead=a.get("lead_id"), stage=a.get("stage"),
                      title=f"CRM: {a.get('lead_id')} -> {a.get('stage')}", body=str(a.get("reason") or ""))
        elif tool == "crm_record_opt_out":
            it.update(type="crm", title=f"Opt-out recorded: {a.get('person_id')}", body=str(a.get("reason") or ""))
        elif tool.startswith("calendar_"):
            it.update(type="calendar", title=f"Call booked with {a.get('lead_id')} at {a.get('slot')}"
                      if tool == "calendar_book_call" else tool, body="")
        elif tool in ("crm_create_quote", "crm_submit_delivery_order"):
            price = a.get("price_cents")
            it.update(type="order", title=(f"Quote for {a.get('lead_id')}: {a.get('product_id')}"
                                           + (f" at ${price / 100:,.0f}" if isinstance(price, int) else ""))
                      if tool == "crm_create_quote" else f"Pilot order {a.get('order_id')} for {a.get('lead_id')}",
                      body=str(a.get("request_text") or ""))
        elif tool == "teamchat_post":
            it.update(type="owner", person="owner", title=f"Message to owner ({a.get('channel')})", body=str(a.get("text") or ""))
        elif tool.startswith("crm_apply") or tool.startswith("policy"):
            it.update(type="policy", title=tool, body=json.dumps({k: v for k, v in a.items() if k != "idempotency_key"}))
        items.append(it)

    for q in asks:
        who = str(q.get("person") or "?")
        ans = q.get("answer")
        if isinstance(ans, dict):
            ans = ans.get("answer") or ans.get("text") or ans.get("reply") or json.dumps(ans)
        items.append({"wall": _epoch(q.get("wall")), "type": "ask", "person": who, "title": f"Asked {who}",
                      "question": q.get("question") or "", "answer": "" if ans is None else str(ans),
                      "error": q.get("error"), "body": "", "detail": q})
    if not asks:  # older runs: questions only in the trace summaries
        for t in traces:
            s = str((t.get("action") or {}).get("summary") or "")
            m = re.match(r"Asked (\S+?): (.*?)(?: -> (.*))?$", s)
            if (t.get("action") or {}).get("tool") == "ask_person" and m:
                failed = t.get("outcome") == "failed"
                items.append({"wall": _epoch(t.get("ts")), "type": "ask", "person": m.group(1), "title": f"Asked {m.group(1)}",
                              "question": "" if failed else m.group(2), "answer": "" if failed else (m.group(3) or ""),
                              "error": re.sub(r"^no answer \((.*)\)$", r"\1", m.group(2)) if failed else None, "body": "", "short": True, "detail": t})

    for m in models:
        items.append({"wall": _epoch(m.get("wall")), "type": "model",
                      "title": f"Model call: {m.get('purpose') or ''}",
                      "body": f"{m.get('name')}: {m.get('tokens_in', 0)} in / {m.get('tokens_out', 0)} out, ${float(m.get('cost_usd') or 0):.4f}",
                      "detail": m})

    if control.get("stopped"):
        items.append({"wall": max([i["wall"] for i in items if i.get("wall")] or [0]) + 1, "type": "event",
                      "title": "Run stopped", "body": str(control.get("reason") or ""), "detail": control})

    items.sort(key=lambda i: (i.get("wall") or 0))
    cur = None
    for i in items:  # actions take the virtual time of the last event delivered before them
        if i.get("vn"):
            cur = i["vn"]
        i["vt"] = vlabel(i.get("vn") or cur)
        i["at"] = datetime.fromtimestamp(i["wall"], timezone.utc).strftime("%H:%M:%S") if i.get("wall") else ""

    # stage history per lead
    for ld in leads:
        ld["history"] = [{"stage": i["stage"], "vt": i["vt"], "ok": not i.get("error"), "reason": i["body"]}
                         for i in items if i["type"] == "crm" and i.get("lead") == ld.get("lead_id") and i.get("stage")]

    people = []
    for i in items:
        p = i.get("person")
        if p and p not in people and p != "owner":
            people.append(p)
    if any(i.get("person") == "owner" for i in items):
        people.append("owner")

    tok_in = sum(int(m.get("tokens_in") or 0) for m in models)
    tok_out = sum(int(m.get("tokens_out") or 0) for m in models)
    count_states = goal.get("count_states") or ["call_booked", "pilot_ordered"]
    sends = [i for i in items if i["type"] == "mail_out"]
    walls = [i["wall"] for i in items if i.get("wall")]
    return {
        "run_id": run.name, "events_src": events_src,
        "started": datetime.fromtimestamp(min(walls), timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if walls else "",
        "ended": datetime.fromtimestamp(max(walls), timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if walls else "",
        "stopped": control.get("reason") if control.get("stopped") else None,
        "goal": {"measure": goal.get("measure") or "goal", "target": goal.get("target"),
                 "achieved": sum(1 for ld in leads if ld.get("stage") in count_states)},
        "tiles": {
            "emails_sent": sum(1 for i in sends if not i.get("error")),
            "emails_in": sum(1 for i in items if i["type"] == "mail_in"),
            "questions": sum(1 for i in items if i["type"] == "ask"),
            "answered": sum(1 for i in items if i["type"] == "ask" and not i.get("error")),
            "crm": sum(1 for i in items if i["type"] == "crm"),
            "calls": sum(1 for i in items if i["type"] == "calendar" and not i.get("error")),
            "orders": sum(1 for i in items if i["title"].startswith("Pilot order") and not i.get("error")),
            "owner_msgs": sum(1 for i in items if i["type"] == "owner" and i["title"].startswith("Message")),
            "errors": sum(1 for i in items if i.get("error")),
            "model_calls": len(models), "tokens_in": tok_in, "tokens_out": tok_out,
            "cost_usd": round(sum(float(m.get("cost_usd") or 0) for m in models), 4),
            "send_cost_cents": sum(next((f.get("production_cost_cents", 0) for f in (channels.get((i["detail"]["args"] or {}).get("channel_id"))
                                                                                       or {}).get("formats", []) if f.get("kind") == "text"), 0)
                                   for i in sends if not i.get("error")),
        },
        "models_logged": (run / "model_calls.jsonl").exists() or bool(asks),
        "leads": leads, "people": people, "companies": person_company, "items": items,
        "graded": graded_runs(),
        "metrics": metrics[-1]["metrics"] if metrics and isinstance(metrics[-1], dict) and "metrics" in metrics[-1] else None,
    }


def render(data: dict) -> str:
    blob = json.dumps(data, default=str).replace("</", "<\\/")
    return PAGE.replace("/*DATA*/null", blob)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("run_dir", help="var/simhours/<run id>")
    ap.add_argument("-o", "--out", help="output file (default: <run dir>/report.html)")
    a = ap.parse_args()
    run = Path(a.run_dir).resolve()
    if not run.is_dir():
        raise SystemExit(f"not a folder: {run}")
    out = Path(a.out) if a.out else run / "report.html"
    out.write_text(render(build(run)), encoding="utf-8")
    print(f"wrote {out}")


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Run report</title>
<style>
:root{--bg:#f7f7f5;--card:#fff;--ink:#1f1f1c;--ink2:#5d5d57;--ink3:#8a8a83;--line:#e4e4df;--us:#e8f0fb;--them:#f1f1ee;
--accent:#2a64c5;--good:#1d7a46;--warn:#9a6400;--bad:#b3261e;--chip:#efefea}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#1f1f1d;--ink:#ecece8;--ink2:#b3b3ac;--ink3:#85857e;--line:#33332f;
--us:#1d2a40;--them:#2a2a27;--accent:#7aa7f0;--good:#5cc28a;--warn:#e0a640;--bad:#f0857c;--chip:#2c2c29}}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);color:var(--ink)}
main{max-width:1180px;margin:0 auto;padding:24px 20px 60px}h1{font-size:20px;margin:0 0 4px}h2{font-size:16px;margin:32px 0 12px}
.sub{color:var(--ink2);font-size:13px}.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin-top:18px}
.runbars{display:flex;align-items:flex-end;gap:18px;height:190px;padding:8px 4px 0;border-bottom:2px solid var(--line);margin-bottom:12px}
.rb{display:flex;flex-direction:column;align-items:center;justify-content:flex-end;flex:1;height:100%}
.rbv{font-weight:700;font-size:15px}.rbbar{width:70%;background:#9AA6BC;border-radius:6px 6px 0 0}
.rb.me .rbbar{background:#E07A2E}.rbl{font-size:12px;margin-top:4px}
.merow td{background:rgba(224,122,46,.08)}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.tile .v{font-size:24px;font-weight:600;font-variant-numeric:tabular-nums}.tile .l{color:var(--ink2);font-size:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-size:12px;color:var(--ink2);font-weight:600}tr:last-child td{border-bottom:0}
.chip{display:inline-block;padding:1px 8px;border-radius:999px;background:var(--chip);font-size:12px;white-space:nowrap}
.st-good{color:var(--good)}.st-bad{color:var(--bad)}.st-warn{color:var(--warn)}
.hist{display:flex;flex-wrap:wrap;gap:4px;align-items:center}.hist .arrow{color:var(--ink3)}
.tabs,.filters{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:12px}
button.t{border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:999px;padding:4px 12px;font:inherit;font-size:13px;cursor:pointer}
button.t[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.thread{display:flex;flex-direction:column;gap:10px}
.msg{max-width:78%;border-radius:12px;padding:10px 12px;border:1px solid var(--line)}
.msg.us{align-self:flex-end;background:var(--us)}.msg.them{align-self:flex-start;background:var(--them)}
.msg .meta{font-size:12px;color:var(--ink2);margin-bottom:4px}.msg .subj{font-weight:600}
.msg .body{white-space:pre-wrap;word-wrap:break-word}.msg .q{font-style:italic}
.row{display:grid;grid-template-columns:74px 96px 118px 1fr;gap:10px;padding:8px 4px;border-bottom:1px solid var(--line);cursor:pointer}
.row:hover{background:var(--them)}.row .ti{font-weight:500}.row .bd{color:var(--ink2);white-space:pre-wrap;max-height:3em;overflow:hidden}
.row.open .bd{max-height:none}.row pre{display:none;grid-column:1/-1;margin:6px 0 0;padding:10px;background:var(--them);border-radius:8px;overflow:auto;max-height:360px}
.row.open pre{display:block}.err{color:var(--bad);font-weight:500}
.note{color:var(--ink2);font-style:italic}
</style></head><body><main id="app"></main>
<script>
const D=/*DATA*/null;
const $=s=>document.querySelector(s), esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const TYPES={mail_in:"Email in",mail_out:"Email out",ask:"Question",crm:"CRM",calendar:"Calendar",order:"Quote / order",
 owner:"Owner",policy:"Policy",model:"Model call",event:"World event",action:"Other action"};
const GOODSTAGES=["call_booked","pilot_ordered"], BADSTAGES=["declined","opted_out"];
const stageCls=s=>GOODSTAGES.includes(s)?"st-good":BADSTAGES.includes(s)?"st-bad":"";
const T=D.tiles;
const tile=(v,l)=>`<div class="tile"><div class="v">${esc(v)}</div><div class="l">${esc(l)}</div></div>`;
let html=`<h1>Run report</h1><div class="sub mono">${esc(D.run_id)}</div>
<div class="sub">${esc(D.started)} to ${esc(D.ended)}${D.stopped?` · stopped: ${esc(D.stopped)}`:""}</div>
<div class="tiles">
${tile(`${D.goal.achieved} / ${D.goal.target??"?"}`,`goal: ${D.goal.measure}`)}
${tile(T.emails_sent,"emails sent")}${tile(T.emails_in,"emails received")}
${tile(`${T.answered} / ${T.questions}`,"questions answered / asked")}
${tile(T.crm,"CRM changes")}${tile(T.calls,"calls booked")}${tile(T.orders,"pilot orders")}
${tile(T.owner_msgs,"messages to owner")}
${tile(T.errors,"errors or blocks")}
${tile(D.models_logged?(T.tokens_in+T.tokens_out).toLocaleString():"not logged",D.models_logged?`tokens (${T.model_calls} model calls)`:"tokens (run made before logging)")}
${tile("$"+T.cost_usd.toFixed(4),"model cost")}
${tile("$"+(T.send_cost_cents/100).toFixed(2),"channel send cost")}
</div>`;

if(D.graded&&D.graded.length){
 html+=`<h2>Graded final runs: what improved each time</h2><div class="card"><div class="runbars">`;
 const best=Math.max(...D.graded.map(r=>r.score));
 for(const r of D.graded){const me=r.run_id===D.run_id;
  html+=`<div class="rb${me||r.score===best?" me":""}"><div class="rbv">${esc(r.score)}</div><div class="rbbar" style="height:${Math.round(r.score*1.4)}px"></div><div class="rbl">Run ${esc(r.n)}${me?" (this run)":""}</div></div>`;}
 html+=`</div><table><thead><tr><th>Run</th><th>Score</th><th>Axes (of 100)</th><th>What improved</th><th>What it missed</th><th>What changed after</th></tr></thead><tbody>`;
 for(const r of D.graded){const ax=Object.entries(r.axes||{}).map(([k,v])=>`<span class="chip ${v>=10000?"st-good":v<5000?"st-bad":""}">${esc(k.replace("_"," "))} ${Math.round(v/100)}</span>`).join(" ");
  html+=`<tr${r.run_id===D.run_id?' class="merow"':""}><td>${esc(r.n)}<div class="mono note">${esc(r.run_id.slice(0,8))}</div></td><td><b>${esc(r.score)}</b>${r.first_read!=null?`<div class="note">${esc(r.first_read)} when first read</div>`:""}</td><td><div class="hist">${ax}</div></td><td>${esc(r.improved)}</td><td>${esc(r.missed)}</td><td>${esc(r.changed_after)}</td></tr>`;}
 html+=`</tbody></table><p class="note">Scores: the Sim Hours run list. Axes: evals/results/grades/ (run 1's are from its first read). Summary: evals/results/run-changes.json (from final-runs.md, case ids only).</p></div>`;
}
html+=`<h2>Leads</h2><div class="card"><table><thead><tr><th>Lead</th><th>Company</th><th>People</th><th>Final stage</th><th>How it got there</th></tr></thead><tbody>`;
for(const l of D.leads){
 const hist=(l.history||[]).map(h=>`<span class="chip ${h.ok?stageCls(h.stage):"st-bad"}" title="${esc(h.vt+" · "+h.reason)}">${esc(h.stage)}${h.ok?"":" ✕ rejected by CRM"}</span>`).join('<span class="arrow">→</span>');
 html+=`<tr><td class="mono">${esc(l.lead_id)}</td><td>${esc(l.company)}</td><td class="mono">${esc(Object.keys(l.people||{}).join(", "))}</td>
 <td><span class="chip ${stageCls(l.stage)}">${esc(l.stage)}</span></td><td><div class="hist">${hist||'<span class="note">no CRM change</span>'}</div></td></tr>`;
}
html+=`</tbody></table></div>`;

html+=`<h2>Conversations</h2><div class="tabs" id="ptabs"></div><div class="card"><div class="thread" id="thread"></div></div>`;
html+=`<h2>Everything, in order</h2><div class="filters" id="filters"></div><div class="card" id="timeline"></div>`;
html+=`<h2>Model use</h2><div class="card" id="models"></div>`;
if(D.metrics) html+=`<h2>Channel metrics (last read)</h2><div class="card"><pre class="mono">${esc(JSON.stringify(D.metrics,null,2))}</pre></div>`;
html+=`<p class="sub">Incoming events: ${esc(D.events_src)}. Times on the left are real (UTC); "Day N" is the world's virtual clock.</p>`;
$("#app").innerHTML=html;

// conversations
let who=D.people[0];
function drawThread(){
 $("#ptabs").innerHTML=D.people.map(p=>`<button class="t" aria-pressed="${p===who}" data-p="${esc(p)}">${esc(p==="owner"?"Owner":p)}${D.companies[p]?" · "+esc(D.companies[p]):""}</button>`).join("");
 const msgs=D.items.filter(i=>i.person===who);
 $("#thread").innerHTML=msgs.length?msgs.map(i=>{
  if(i.type==="ask"){
   let s=`<div class="msg us"><div class="meta">${esc(i.vt)} · we asked</div><div class="body q">${esc(i.question||"(question)")}</div></div>`;
   s+=i.error?`<div class="msg them"><div class="meta">${esc(i.vt)}</div><div class="body err">no answer (${esc(i.error)})</div></div>`
     :`<div class="msg them"><div class="meta">${esc(i.vt)} · answer${i.short?" (shortened in older runs)":""}</div><div class="body">${esc(i.answer)}</div></div>`;
   return s;}
  const us=i.type==="mail_out"||(i.type==="owner"&&i.title.startsWith("Message"));
  return `<div class="msg ${us?"us":"them"}"><div class="meta">${esc(i.vt)} · ${esc(TYPES[i.type]||i.type)}${i.error?` · <span class="err">${esc(i.error)}</span>`:""}</div>
   ${i.subject?`<div class="subj">${esc(i.subject)}</div>`:""}<div class="body">${esc(i.body||i.title)}</div></div>`;}).join("")
  :'<div class="note">Nothing with this person.</div>';
 document.querySelectorAll("#ptabs button").forEach(b=>b.onclick=()=>{who=b.dataset.p;drawThread();});
}
drawThread();

// timeline
const present=[...new Set(D.items.map(i=>i.type))];
let on=new Set(present);
function drawTimeline(){
 $("#filters").innerHTML=present.map(t=>`<button class="t" aria-pressed="${on.has(t)}" data-t="${t}">${esc(TYPES[t]||t)} (${D.items.filter(i=>i.type===t).length})</button>`).join("");
 document.querySelectorAll("#filters button").forEach(b=>b.onclick=()=>{on.has(b.dataset.t)?on.delete(b.dataset.t):on.add(b.dataset.t);drawTimeline();});
 $("#timeline").innerHTML=D.items.filter(i=>on.has(i.type)).map((i,n)=>{
  const body=i.type==="ask"?(i.error?"no answer: "+i.error:`Q: ${i.question}\nA: ${i.answer}`):i.body;
  return `<div class="row" data-n="${n}"><span class="mono sub">${esc(i.at)}</span><span class="mono">${esc(i.vt)}</span>
  <span><span class="chip">${esc(TYPES[i.type]||i.type)}</span></span>
  <span><div class="ti">${esc(i.title)}${i.error?` <span class="err">✕ ${esc(i.error)}</span>`:""}</div><div class="bd">${esc(body)}</div></span>
  <pre class="mono">${esc(JSON.stringify(i.detail,null,2))}</pre></div>`;}).join("")||'<div class="note">Nothing selected.</div>';
 document.querySelectorAll("#timeline .row").forEach(r=>r.onclick=()=>r.classList.toggle("open"));
}
drawTimeline();

// models
const ms=D.items.filter(i=>i.type==="model");
$("#models").innerHTML=ms.length?`<table><thead><tr><th>When</th><th>Why</th><th>Model</th><th>Tokens in</th><th>Tokens out</th><th>Cost</th></tr></thead><tbody>${
 ms.map(m=>`<tr><td class="mono">${esc(m.vt)}</td><td>${esc(m.detail.purpose)}</td><td class="mono">${esc(m.detail.name)}</td>
 <td>${esc(m.detail.tokens_in)}</td><td>${esc(m.detail.tokens_out)}</td><td>$${Number(m.detail.cost_usd||0).toFixed(4)}</td></tr>`).join("")}</tbody></table>`
 :`<div class="note">${D.models_logged?"No model calls in this run: every decision was made by the agent's rules, so no tokens were used.":"This run was made before token logging was added, so its token use was not recorded. Runs from now on record every model call."}</div>`;
</script></body></html>"""


if __name__ == "__main__":
    main()
