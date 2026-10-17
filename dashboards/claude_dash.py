#!/usr/bin/env python3
"""
Claude Session Dashboard — a local web GUI for your Claude Code sessions.

Reads the transcripts Claude Code writes to ~/.claude/projects/**/*.jsonl and
serves a live dashboard: activity timeline, per-session thinking/tool view,
projects & topics, token & tool usage.

Run inside WSL:
    python3 claude_dash.py                # http://localhost:8765
    python3 claude_dash.py --port 9000 --dir ~/.claude/projects

Then open http://localhost:8765 in your Windows browser (WSL forwards localhost).
Pure standard library — no pip installs needed.
"""
import argparse
import json
import os
import re
import sys
import threading
from collections import Counter, defaultdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

ACTIVE_MINUTES = 10  # a session counts as "active now" if written to within this window

# --------------------------------------------------------------------------- parsing

_cache = {}  # path -> (mtime, size, parsed)
_lock = threading.Lock()


def _ts(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def _text_of(content):
    """Flatten message content (str or list of blocks) to plain text."""
    if isinstance(content, str):
        return content
    out = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    out.append(b.get("text", ""))
                elif b.get("type") == "tool_result":
                    out.append(_text_of(b.get("content")))
            elif isinstance(b, str):
                out.append(b)
    return "\n".join(x for x in out if x)


def _clip(s, n):
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def _tool_brief(name, inp):
    if not isinstance(inp, dict):
        return ""
    for k in ("description", "command", "file_path", "path", "pattern", "url", "query", "prompt", "skill"):
        if inp.get(k):
            return _clip(str(inp[k]).replace("\n", " "), 160)
    try:
        return _clip(json.dumps(inp), 160)
    except Exception:
        return ""


_NOISE = re.compile(r"^\s*<(command-|local-command|system-reminder|user-memory)", re.I)


def parse_session(path: Path):
    st = path.stat()
    key = str(path)
    with _lock:
        c = _cache.get(key)
        if c and c[0] == st.st_mtime and c[1] == st.st_size:
            return c[2]

    events = []          # timeline for detail view
    summaries = []
    cwd = branch = model = title = None
    first_prompt = None
    times = []
    tokens = Counter()
    tools = Counter()
    models = Counter()
    n_user = n_asst = n_thinking = 0
    tool_names_by_id = {}
    errors = 0

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                t = o.get("type")
                if t == "summary":
                    if o.get("summary"):
                        summaries.append(o["summary"])
                    continue
                if t in ("ai-title", "custom-title") and (o.get("title") or o.get("aiTitle") or o.get("customTitle")):
                    title = o.get("customTitle") or o.get("title") or o.get("aiTitle")
                    continue
                if t not in ("user", "assistant"):
                    continue
                ts = _ts(o.get("timestamp"))
                if ts:
                    times.append(ts)
                cwd = o.get("cwd") or cwd
                branch = o.get("gitBranch") or branch
                side = bool(o.get("isSidechain"))
                msg = o.get("message") or {}
                content = msg.get("content")

                if t == "user":
                    blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
                    for b in blocks:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") == "tool_result":
                            txt = _text_of(b.get("content"))
                            err = bool(b.get("is_error"))
                            errors += err
                            events.append({"k": "result", "ts": ts, "side": side, "err": err,
                                           "tool": tool_names_by_id.get(b.get("tool_use_id"), ""),
                                           "text": _clip(txt, 1500)})
                        elif b.get("type") == "text":
                            txt = b.get("text") or ""
                            if not txt.strip() or _NOISE.match(txt) or o.get("isMeta"):
                                continue
                            n_user += 1
                            if first_prompt is None and not side:
                                first_prompt = txt
                            events.append({"k": "user", "ts": ts, "side": side, "text": _clip(txt, 4000)})
                else:
                    n_asst += 1
                    m = msg.get("model")
                    if m and m != "<synthetic>":
                        model = m
                        models[m] += 1
                    u = msg.get("usage") or {}
                    tin = int(u.get("input_tokens") or 0)
                    tout = int(u.get("output_tokens") or 0)
                    tcw = int(u.get("cache_creation_input_tokens") or 0)
                    tcr = int(u.get("cache_read_input_tokens") or 0)
                    tokens["input"] += tin
                    tokens["output"] += tout
                    tokens["cache_write"] += tcw
                    tokens["cache_read"] += tcr
                    blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
                    for b in blocks:
                        if not isinstance(b, dict):
                            continue
                        bt = b.get("type")
                        if bt == "thinking":
                            n_thinking += 1
                            th = b.get("thinking") or ""
                            if th.strip():
                                events.append({"k": "thinking", "ts": ts, "side": side, "text": _clip(th, 8000)})
                        elif bt == "redacted_thinking":
                            n_thinking += 1
                            events.append({"k": "thinking", "ts": ts, "side": side, "text": "(redacted thinking)"})
                        elif bt == "text" and (b.get("text") or "").strip():
                            events.append({"k": "assistant", "ts": ts, "side": side, "text": _clip(b["text"], 6000)})
                        elif bt == "tool_use":
                            name = b.get("name") or "tool"
                            tools[name] += 1
                            tool_names_by_id[b.get("id")] = name
                            events.append({"k": "tool", "ts": ts, "side": side, "tool": name,
                                           "text": _tool_brief(name, b.get("input"))})
                    if tout or tin:
                        events.append({"k": "usage", "ts": ts, "in": tin + tcw + tcr, "out": tout})
    except OSError:
        pass

    project = cwd or _decode_project_dir(path.parent.name)
    name = title or (summaries[-1] if summaries else None) or _clip((first_prompt or "").strip().replace("\n", " "), 90) or path.stem[:8]
    parsed = {
        "id": path.stem,
        "file": str(path),
        "project": project,
        "projectName": Path(project).name or project,
        "branch": branch,
        "model": model,
        "title": name,
        "summaries": summaries,
        "firstPrompt": _clip(first_prompt or "", 600),
        "start": min(times) if times else st.st_mtime,
        "end": max(times) if times else st.st_mtime,
        "mtime": st.st_mtime,
        "userMsgs": n_user,
        "assistantMsgs": n_asst,
        "thinkingBlocks": n_thinking,
        "toolCalls": sum(tools.values()),
        "toolErrors": errors,
        "tools": dict(tools),
        "models": dict(models),
        "tokens": dict(tokens),
        "events": events,
        "times": sorted(times),
    }
    with _lock:
        _cache[key] = (st.st_mtime, st.st_size, parsed)
    return parsed


def _decode_project_dir(name):
    # Claude Code encodes "/home/me/proj" as "-home-me-proj" (lossy; best effort)
    return "/" + name.lstrip("-").replace("-", "/") if name.startswith("-") else name


def all_sessions(root: Path):
    out = []
    if not root.exists():
        return out
    for p in root.rglob("*.jsonl"):
        try:
            s = parse_session(p)
        except Exception as e:  # never let one bad file break the dashboard
            print(f"skip {p}: {e}", file=sys.stderr)
            continue
        if s["userMsgs"] or s["assistantMsgs"]:
            out.append(s)
    out.sort(key=lambda s: s["end"], reverse=True)
    return out


def overview(root: Path):
    import time
    now = time.time()
    sess = all_sessions(root)
    light = []
    hourly = defaultdict(lambda: defaultdict(int))  # day -> hour -> count
    daily = defaultdict(lambda: defaultdict(int))   # day -> project -> msgs
    tools = Counter()
    models = Counter()
    proj = {}
    tot = Counter()
    for s in sess:
        active = (now - s["mtime"]) < ACTIVE_MINUTES * 60
        light.append({k: s[k] for k in ("id", "project", "projectName", "branch", "model", "title", "start", "end",
                                         "userMsgs", "assistantMsgs", "thinkingBlocks", "toolCalls", "toolErrors",
                                         "tokens", "firstPrompt")} | {"active": active,
                                                                      "topTools": Counter(s["tools"]).most_common(3)})
        for t in s["times"]:
            d = datetime.fromtimestamp(t)
            day = d.strftime("%Y-%m-%d")
            daily[day][s["projectName"]] += 1
            hourly[d.weekday()][d.hour] += 1
        tools.update(s["tools"])
        models.update(s["models"])
        for k, v in s["tokens"].items():
            tot[k] += v
        tot["tool_calls"] += s["toolCalls"]
        tot["messages"] += s["userMsgs"] + s["assistantMsgs"]
        p = proj.setdefault(s["project"], {"project": s["project"], "name": s["projectName"], "sessions": 0,
                                           "last": 0, "tokens": 0, "tools": Counter(), "titles": [], "branches": set()})
        p["sessions"] += 1
        p["last"] = max(p["last"], s["end"])
        p["tokens"] += s["tokens"].get("output", 0) + s["tokens"].get("input", 0)
        p["tools"].update(s["tools"])
        if len(p["titles"]) < 5:
            p["titles"].append(s["title"])
        if s["branch"]:
            p["branches"].add(s["branch"])
    projects = sorted(({**p, "tools": p["tools"].most_common(4), "branches": sorted(p["branches"])}
                       for p in proj.values()), key=lambda p: p["last"], reverse=True)
    return {
        "now": now,
        "root": str(root),
        "sessions": light,
        "projects": projects,
        "daily": {d: dict(v) for d, v in daily.items()},
        "heat": {str(k): dict(v) for k, v in hourly.items()},
        "tools": tools.most_common(),
        "models": models.most_common(),
        "totals": dict(tot) | {"sessions": len(sess), "active": sum(1 for x in light if x["active"])},
    }


# --------------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
    root: Path = None

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path == "/":
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if u.path == "/api/overview":
                return self._send(200, json.dumps(overview(self.root)), "application/json")
            if u.path.startswith("/api/session/"):
                sid = unquote(u.path.rsplit("/", 1)[-1])
                for p in self.root.rglob(f"{sid}.jsonl"):
                    s = parse_session(p)
                    return self._send(200, json.dumps(s), "application/json")
                return self._send(404, '{"error":"not found"}', "application/json")
            return self._send(404, "not found", "text/plain")
        except Exception as e:
            return self._send(500, json.dumps({"error": str(e)}), "application/json")


def main():
    default_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "projects"
    ap = argparse.ArgumentParser(description="Local dashboard for Claude Code sessions")
    ap.add_argument("--dir", default=str(default_dir), help=f"transcripts folder (default {default_dir})")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    root = Path(os.path.expanduser(a.dir))
    if not root.exists():
        print(f"warning: {root} does not exist yet — start a Claude Code session or pass --dir", file=sys.stderr)
    Handler.root = root
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Claude dashboard → http://localhost:{a.port}   (reading {root})   Ctrl+C to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


# --------------------------------------------------------------------------- page

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Claude Sessions</title>
<style>
:root{color-scheme:light;
 --bg:#f4f3ef;--surface:#fcfcfb;--surface-2:#efeee9;--border:#e2e0d8;
 --text:#0b0b0b;--text-2:#52514e;--muted:#8a887f;--accent:#c96442;
 --s1:#2a78d6;--s2:#eb6834;--s3:#1baf7a;--s4:#eda100;--s5:#e87ba4;--s6:#008300;--s7:#6250d6;--s8:#e34948;
 --think:#6250d6;--tool:#2a78d6;--good:#008300;--bad:#e34948;--grid:#e8e6df}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;
 --bg:#121211;--surface:#1a1a19;--surface-2:#232321;--border:#2f2f2c;
 --text:#f0efec;--text-2:#c3c2b7;--muted:#8d8c84;--accent:#d97757;
 --s1:#3987e5;--s2:#d95926;--s3:#199e70;--s4:#c98500;--s5:#d55181;--s6:#008300;--s7:#9085e9;--s8:#e66767;
 --think:#9085e9;--tool:#3987e5;--good:#2fa52f;--bad:#e66767;--grid:#2a2a27}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.45 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
header{display:flex;align-items:center;gap:16px;padding:14px 22px;border-bottom:1px solid var(--border);background:var(--surface);position:sticky;top:0;z-index:5}
header h1{font-size:17px;margin:0;font-weight:650;letter-spacing:-.01em}
header .dot{width:9px;height:9px;border-radius:50%;background:var(--accent)}
header .meta{color:var(--muted);font-size:12px;margin-left:auto}
nav{display:flex;gap:4px}
nav button{background:none;border:0;padding:6px 12px;border-radius:7px;color:var(--text-2);font:inherit;cursor:pointer}
nav button.on{background:var(--surface-2);color:var(--text);font-weight:600}
.wrap{display:grid;grid-template-columns:320px 1fr;min-height:calc(100vh - 56px)}
aside{border-right:1px solid var(--border);background:var(--surface);overflow:auto;height:calc(100vh - 56px);position:sticky;top:56px}
aside .search{padding:12px;border-bottom:1px solid var(--border);position:sticky;top:0;background:var(--surface)}
aside input{width:100%;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--bg);color:var(--text);font:inherit}
.sess{padding:11px 14px;border-bottom:1px solid var(--border);cursor:pointer}
.sess:hover{background:var(--surface-2)}.sess.sel{background:var(--surface-2);box-shadow:inset 3px 0 var(--accent)}
.sess .t{font-weight:560;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.sess .m{color:var(--muted);font-size:12px;margin-top:3px;display:flex;gap:8px;flex-wrap:wrap}
.live{display:inline-flex;align-items:center;gap:5px;color:var(--good);font-weight:600;font-size:11px}
.live:before{content:"";width:7px;height:7px;border-radius:50%;background:var(--good);animation:p 1.6s infinite}
@keyframes p{50%{opacity:.3}}
main{padding:22px;min-width:0}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:18px}
.kpi{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:14px 16px}
.kpi .l{color:var(--text-2);font-size:12px}.kpi .v{font-size:26px;font-weight:650;letter-spacing:-.02em;margin-top:2px}
.kpi .s{color:var(--muted);font-size:12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:16px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:16px 18px;min-width:0}
.card h2{font-size:14px;margin:0 0 2px;font-weight:620}.card .sub{color:var(--muted);font-size:12px;margin-bottom:12px}
.full{grid-column:1/-1}
svg text{fill:var(--text-2);font-size:11px}
.legend{display:flex;flex-wrap:wrap;gap:12px;font-size:12px;color:var(--text-2);margin-top:8px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:5px;vertical-align:-1px}
#tip{position:fixed;pointer-events:none;background:var(--text);color:var(--bg);padding:6px 9px;border-radius:7px;font-size:12px;opacity:0;transition:opacity .1s;z-index:20;max-width:320px}
.bars .row{display:grid;grid-template-columns:130px 1fr 60px;align-items:center;gap:10px;margin:5px 0;font-size:12.5px}
.bars .track{height:12px;background:var(--surface-2);border-radius:4px;overflow:hidden}
.bars .fill{height:100%;border-radius:0 4px 4px 0;background:var(--s1)}
.bars .n{text-align:right;color:var(--text-2);font-variant-numeric:tabular-nums}
.bars .lbl{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.proj{border:1px solid var(--border);border-radius:12px;padding:14px 16px;background:var(--surface)}
.proj h3{margin:0;font-size:15px}.proj .path{color:var(--muted);font-size:11.5px;word-break:break-all}
.proj ul{margin:8px 0 0;padding-left:18px;color:var(--text-2);font-size:12.5px}
.chip{display:inline-block;padding:2px 8px;border-radius:99px;background:var(--surface-2);font-size:11.5px;color:var(--text-2);margin:6px 4px 0 0}
.thread{display:flex;flex-direction:column;gap:8px}
.ev{border-radius:10px;padding:10px 12px;border:1px solid var(--border);background:var(--surface);white-space:pre-wrap;word-break:break-word;font-size:13px}
.ev .h{font-size:11px;color:var(--muted);margin-bottom:4px;display:flex;gap:8px;white-space:normal}
.ev.user{background:var(--surface-2);border-color:transparent}
.ev.thinking{border-left:3px solid var(--think);color:var(--text-2);font-style:italic}
.ev.thinking .body{max-height:4.5em;overflow:hidden;cursor:pointer}.ev.thinking.open .body{max-height:none}
.ev.tool{border-left:3px solid var(--tool);font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;padding:7px 12px}
.ev.result{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:11.5px;color:var(--text-2);padding:7px 12px}
.ev.result .body{max-height:3.2em;overflow:hidden;cursor:pointer}.ev.result.open .body{max-height:none}
.ev.result.err{border-color:var(--bad)}
.ev.side{margin-left:28px;opacity:.85}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 12px}
.filters label{font-size:12px;color:var(--text-2);display:flex;gap:5px;align-items:center;cursor:pointer}
.empty{color:var(--muted);padding:40px;text-align:center}
.back{background:none;border:1px solid var(--border);color:var(--text-2);border-radius:7px;padding:4px 10px;cursor:pointer;font:inherit;font-size:12px}
@media (max-width:860px){.wrap{grid-template-columns:1fr}aside{position:static;max-height:280px}.grid{grid-template-columns:1fr}}
</style></head><body>
<header><span class="dot"></span><h1>Claude Sessions</h1>
<nav><button data-v="overview" class="on">Overview</button><button data-v="projects">Projects</button><button data-v="usage">Tokens &amp; tools</button></nav>
<span class="meta" id="meta">loading…</span></header>
<div class="wrap"><aside><div class="search"><input id="q" placeholder="Filter sessions…"></div><div id="list"></div></aside>
<main id="main"><div class="empty">Loading sessions…</div></main></div>
<div id="tip"></div>
<script>
const $=s=>document.querySelector(s), esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmt=n=>n>=1e9?(n/1e9).toFixed(1)+"B":n>=1e6?(n/1e6).toFixed(1)+"M":n>=1e3?(n/1e3).toFixed(1)+"k":String(n||0);
const ago=t=>{const s=Date.now()/1000-t;return s<60?"just now":s<3600?Math.floor(s/60)+"m ago":s<86400?Math.floor(s/3600)+"h ago":Math.floor(s/86400)+"d ago"};
const dur=s=>s<60?Math.round(s)+"s":s<3600?Math.round(s/60)+"m":(s/3600).toFixed(1)+"h";
const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const SER=[1,2,3,4,5,6,7,8].map(i=>`var(--s${i})`);
let D=null, view="overview", sel=null, projColor={};
const tip=$("#tip");
function showTip(e,h){tip.innerHTML=h;tip.style.opacity=1;const x=Math.min(e.clientX+14,innerWidth-tip.offsetWidth-8);tip.style.left=x+"px";tip.style.top=(e.clientY+14)+"px"}
function hideTip(){tip.style.opacity=0}
document.addEventListener("mousemove",e=>{const el=e.target.closest("[data-tip]");el?showTip(e,el.dataset.tip):hideTip()});

async function load(){
  try{const r=await fetch("/api/overview");D=await r.json()}catch(e){$("#meta").textContent="server unreachable";return}
  // stable project colors by first appearance (most recent first); >7 fold into "Other"
  const names=[...new Set(D.projects.map(p=>p.name))];
  names.forEach((n,i)=>{if(!(n in projColor))projColor[n]=Object.keys(projColor).length<7?SER[Object.keys(projColor).length]:"var(--muted)"});
  $("#meta").innerHTML=`${D.totals.sessions} sessions · ${D.totals.active?`<span class="live">${D.totals.active} active</span>`:"none active"} · updated ${new Date().toLocaleTimeString()}`;
  renderList(); if(!sel) render();
}
function renderList(){
  const q=$("#q").value.toLowerCase();
  const items=D.sessions.filter(s=>!q||(s.title+" "+s.project+" "+(s.branch||"")).toLowerCase().includes(q));
  $("#list").innerHTML=items.map(s=>`<div class="sess ${sel===s.id?"sel":""}" data-id="${s.id}">
   <div class="t">${esc(s.title)}</div>
   <div class="m">${s.active?'<span class="live">live</span>':""}<span><i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${projColor[s.projectName]||"var(--muted)"}"></i> ${esc(s.projectName)}</span><span>${ago(s.end)}</span><span>${s.userMsgs} prompts · ${s.toolCalls} tools</span></div></div>`).join("")||'<div class="empty">No sessions</div>';
  document.querySelectorAll(".sess").forEach(el=>el.onclick=()=>openSession(el.dataset.id));
}
$("#q").oninput=()=>renderList();
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>{view=b.dataset.v;sel=null;document.querySelectorAll("nav button").forEach(x=>x.classList.toggle("on",x===b));renderList();render()});

function kpis(){const t=D.totals;return `<div class="kpis">
 <div class="kpi"><div class="l">Sessions</div><div class="v">${t.sessions}</div><div class="s">${t.active} active in last 10 min</div></div>
 <div class="kpi"><div class="l">Messages</div><div class="v">${fmt(t.messages)}</div><div class="s">user + assistant turns</div></div>
 <div class="kpi"><div class="l">Tool calls</div><div class="v">${fmt(t.tool_calls)}</div><div class="s">${D.tools.length} distinct tools</div></div>
 <div class="kpi"><div class="l">Output tokens</div><div class="v">${fmt(t.output)}</div><div class="s">${fmt(t.input)} fresh input</div></div>
 <div class="kpi"><div class="l">Cache reads</div><div class="v">${fmt(t.cache_read)}</div><div class="s">${fmt(t.cache_write)} written</div></div></div>`}

function render(){
  const m=$("#main");
  if(!D.sessions.length){m.innerHTML=`<div class="empty">No transcripts found in <code>${esc(D.root)}</code>.<br>Start a Claude Code session, or run with <code>--dir</code>.</div>`;return}
  if(view==="overview") m.innerHTML=kpis()+`<div class="grid">
   <div class="card full"><h2>Activity timeline</h2><div class="sub">Messages per day, last 21 days, by project</div><div id="daily"></div><div class="legend" id="dlegend"></div></div>
   <div class="card full"><h2>Session lanes</h2><div class="sub">When each recent session ran (last 48 hours) — click a bar to open it</div><div id="lanes"></div></div>
   <div class="card"><h2>When you work</h2><div class="sub">Messages by weekday and hour</div><div id="heat"></div></div>
   <div class="card"><h2>Currently working on</h2><div class="sub">Most recent sessions</div><div id="recent"></div></div></div>`;
  if(view==="projects") m.innerHTML=kpis()+`<div class="grid">${D.projects.map(p=>`<div class="proj">
   <h3><i style="display:inline-block;width:10px;height:10px;border-radius:3px;background:${projColor[p.name]};margin-right:6px"></i>${esc(p.name)}</h3>
   <div class="path">${esc(p.project)}</div>
   <div style="margin-top:6px;font-size:12.5px;color:var(--text-2)">${p.sessions} session${p.sessions>1?"s":""} · last active ${ago(p.last)} · ${fmt(p.tokens)} tokens</div>
   <ul>${p.titles.map(t=>`<li>${esc(t)}</li>`).join("")}</ul>
   <div>${p.branches.map(b=>`<span class="chip">⎇ ${esc(b)}</span>`).join("")}${p.tools.map(([n,c])=>`<span class="chip">${esc(n)} ${c}</span>`).join("")}</div></div>`).join("")}</div>`;
  if(view==="usage") m.innerHTML=kpis()+`<div class="grid">
   <div class="card"><h2>Tool usage</h2><div class="sub">All sessions</div><div class="bars" id="tools"></div></div>
   <div class="card"><h2>Tokens by project</h2><div class="sub">Input + output (excl. cache)</div><div class="bars" id="ptok"></div></div>
   <div class="card"><h2>Token mix</h2><div class="sub">Where tokens went, all sessions</div><div id="mix"></div></div>
   <div class="card"><h2>Models</h2><div class="sub">Assistant turns per model</div><div class="bars" id="models"></div></div>
   <div class="card full"><h2>Heaviest sessions</h2><div class="sub">By output tokens</div><div class="bars" id="heavy"></div></div></div>`;
  draw();
}

function draw(){
  if(view==="overview"){dailyChart();lanes();heat();
    $("#recent").innerHTML=D.sessions.slice(0,6).map(s=>`<div class="sess" data-id="${s.id}" style="border:0;border-bottom:1px solid var(--border);padding:9px 0"><div class="t">${esc(s.title)}</div><div class="m">${s.active?'<span class="live">live</span>':""}<span>${esc(s.projectName)}</span>${s.branch?`<span>⎇ ${esc(s.branch)}</span>`:""}<span>${ago(s.end)}</span>${s.topTools.map(([n])=>`<span class="chip" style="margin:0">${esc(n)}</span>`).join("")}</div></div>`).join("");
    document.querySelectorAll("#recent .sess").forEach(el=>el.onclick=()=>openSession(el.dataset.id));}
  if(view==="usage"){
    bars("#tools",D.tools.slice(0,14),"var(--s1)");
    const pt={};D.sessions.forEach(s=>pt[s.projectName]=(pt[s.projectName]||0)+(s.tokens.input||0)+(s.tokens.output||0));
    bars("#ptok",Object.entries(pt).sort((a,b)=>b[1]-a[1]).slice(0,10),n=>projColor[n],fmt);
    bars("#models",D.models,"var(--s7)");
    bars("#heavy",D.sessions.slice().sort((a,b)=>(b.tokens.output||0)-(a.tokens.output||0)).slice(0,10).map(s=>[s.title,s.tokens.output||0,s.id]),"var(--s3)",fmt,true);
    mix();}
}
function bars(sel,rows,color,f=fmt,click){const max=Math.max(1,...rows.map(r=>r[1]));
  $(sel).innerHTML=rows.map(r=>`<div class="row" ${click?`data-id="${r[2]}" style="cursor:pointer"`:""} data-tip="${esc(r[0])}: ${(r[1]).toLocaleString()}"><div class="lbl">${esc(r[0])}</div><div class="track"><div class="fill" style="width:${r[1]/max*100}%;background:${typeof color==="function"?color(r[0]):color}"></div></div><div class="n">${f(r[1])}</div></div>`).join("")||'<div class="empty">none</div>';
  if(click)document.querySelectorAll(sel+" .row").forEach(el=>el.onclick=()=>openSession(el.dataset.id));}

function dailyChart(){
  const days=[];for(let i=20;i>=0;i--){const d=new Date();d.setDate(d.getDate()-i);days.push(d.toLocaleDateString("en-CA"))}
  const projs=Object.keys(projColor);
  const W=Math.max(560,$("#daily").clientWidth),H=200,pl=36,pb=22,pt=8,bw=(W-pl)/days.length;
  const tot=days.map(d=>Object.values(D.daily[d]||{}).reduce((a,b)=>a+b,0));const max=Math.max(4,...tot);
  const y=v=>H-pb-(v/max)*(H-pb-pt);
  let g="";[0,.5,1].forEach(f=>{const v=Math.round(max*f);g+=`<line x1="${pl}" x2="${W}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)"/><text x="${pl-6}" y="${y(v)+4}" text-anchor="end">${v}</text>`});
  days.forEach((d,i)=>{let acc=0;const x=pl+i*bw+3,w=Math.max(2,bw-6);const parts=Object.entries(D.daily[d]||{}).sort((a,b)=>projs.indexOf(a[0])-projs.indexOf(b[0]));
    const tipH=`<b>${d}</b><br>`+(parts.map(([p,c])=>`${esc(p)}: ${c}`).join("<br>")||"no activity");
    g+=`<rect x="${pl+i*bw}" y="${pt}" width="${bw}" height="${H-pb-pt}" fill="transparent" data-tip="${esc(tipH)}"/>`;
    parts.forEach(([p,c],j)=>{const y0=y(acc),y1=y(acc+c);acc+=c;const top=j===parts.length-1;
      g+=`<path d="${top?`M${x},${y0}V${y1+4}q0,-4 4,-4h${w-8}q4,0 4,4V${y0}Z`:`M${x},${y0}V${y1}h${w}V${y0}Z`}" fill="${projColor[p]}" stroke="var(--surface)" stroke-width="2" pointer-events="none"/>`});
    if(i%3===0||i===days.length-1)g+=`<text x="${x+w/2}" y="${H-6}" text-anchor="middle">${d.slice(5)}</text>`});
  $("#daily").innerHTML=`<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}">${g}</svg>`;
  $("#dlegend").innerHTML=projs.slice(0,8).map(p=>`<span><i style="background:${projColor[p]}"></i>${esc(p)}</span>`).join("");
}
function lanes(){
  const now=D.now,from=now-48*3600;const ss=D.sessions.filter(s=>s.end>from).slice(0,14);
  if(!ss.length){$("#lanes").innerHTML='<div class="empty">No sessions in the last 48 hours</div>';return}
  const W=Math.max(560,$("#lanes").clientWidth),rh=22,pl=0,H=ss.length*rh+24;const x=t=>pl+(Math.max(t,from)-from)/(now-from)*(W-pl);
  let g="";for(let h=0;h<=48;h+=6){const t=from+h*3600,X=x(t);g+=`<line x1="${X}" x2="${X}" y1="0" y2="${H-18}" stroke="var(--grid)"/><text x="${Math.min(Math.max(X,14),W-20)}" y="${H-4}" text-anchor="middle">${h===48?"now":"-"+(48-h)+"h"}</text>`}
  ss.forEach((s,i)=>{const x0=x(s.start),x1=Math.max(x0+6,x(s.end)),Y=i*rh+4;
    g+=`<rect x="${x0}" y="${Y}" width="${x1-x0}" height="${rh-8}" rx="4" fill="${projColor[s.projectName]}" data-tip="<b>${esc(s.title)}</b><br>${esc(s.projectName)} · ${dur(s.end-s.start)} · ${s.toolCalls} tools" data-id="${s.id}" style="cursor:pointer"/>`;
    const lx=x1+6<W-160?x1+6:x0-6, anchor=x1+6<W-160?"start":"end";
    g+=`<text x="${lx}" y="${Y+11}" text-anchor="${anchor}" pointer-events="none">${esc(s.title.slice(0,46))}</text>`});
  $("#lanes").innerHTML=`<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}">${g}</svg>`;
  document.querySelectorAll("#lanes rect[data-id]").forEach(r=>r.onclick=()=>openSession(r.dataset.id));
}
function heat(){
  const days=["Mon","Tue","Wed","Thu","Fri","Sat","Sun"];let max=1;for(const d in D.heat)for(const h in D.heat[d])max=Math.max(max,D.heat[d][h]);
  const cw=17,ch=17,pl=34,pt=4;let g="";
  days.forEach((dn,d)=>{g+=`<text x="${pl-6}" y="${pt+d*(ch+2)+12}" text-anchor="end">${dn}</text>`;
    for(let h=0;h<24;h++){const v=(D.heat[d]||{})[h]||0;const o=v?0.15+0.85*(v/max):0;
      g+=`<rect x="${pl+h*(cw+2)}" y="${pt+d*(ch+2)}" width="${cw}" height="${ch}" rx="3" fill="${v?"var(--s1)":"var(--surface-2)"}" fill-opacity="${v?o:1}" data-tip="${dn} ${h}:00 — ${v} msgs"/>`}});
  [0,6,12,18,23].forEach(h=>g+=`<text x="${pl+h*(cw+2)+cw/2}" y="${pt+7*(ch+2)+12}" text-anchor="middle">${h}</text>`);
  $("#heat").innerHTML=`<svg viewBox="0 0 ${pl+24*(cw+2)} ${pt+7*(ch+2)+18}" width="100%">${g}</svg>`;
}
function mix(){const t=D.totals;const rows=[["Cache read",t.cache_read||0,"var(--s1)"],["Cache write",t.cache_write||0,"var(--s3)"],["Fresh input",t.input||0,"var(--s4)"],["Output",t.output||0,"var(--s2)"]];
  const sum=rows.reduce((a,r)=>a+r[1],0)||1;let x=0,g="";const W=500;
  rows.forEach(([n,v,c])=>{const w=v/sum*W;if(w>0)g+=`<rect x="${x}" y="0" width="${Math.max(w-2,1)}" height="26" rx="4" fill="${c}" data-tip="${n}: ${v.toLocaleString()} (${(v/sum*100).toFixed(1)}%)"/>`;x+=w});
  $("#mix").innerHTML=`<svg viewBox="0 0 ${W} 26" width="100%" height="26" preserveAspectRatio="none">${g}</svg><div class="legend">${rows.map(([n,v,c])=>`<span><i style="background:${c}"></i>${n} ${fmt(v)} · ${(v/sum*100).toFixed(0)}%</span>`).join("")}</div>`}

async function openSession(id){
  sel=id;renderList();const m=$("#main");m.innerHTML='<div class="empty">Loading…</div>';
  const s=await (await fetch("/api/session/"+encodeURIComponent(id))).json();
  if(s.error){m.innerHTML=`<div class="empty">${esc(s.error)}</div>`;return}
  const lite=D.sessions.find(x=>x.id===id)||{};
  const tools=Object.entries(s.tools).sort((a,b)=>b[1]-a[1]);
  m.innerHTML=`<div style="display:flex;gap:10px;align-items:center;margin-bottom:10px"><button class="back" id="back">← Back</button>${lite.active?'<span class="live">live — auto-refreshing</span>':""}</div>
  <h2 style="margin:0 0 4px;font-size:20px;letter-spacing:-.01em">${esc(s.title)}</h2>
  <div style="color:var(--muted);font-size:12.5px;margin-bottom:14px">${esc(s.project)}${s.branch?" · ⎇ "+esc(s.branch):""} · ${esc(s.model||"")} · ${new Date(s.start*1000).toLocaleString()} → ${ago(s.end)} (${dur(s.end-s.start)})</div>
  <div class="kpis">
   <div class="kpi"><div class="l">Prompts</div><div class="v">${s.userMsgs}</div></div>
   <div class="kpi"><div class="l">Thinking blocks</div><div class="v">${s.thinkingBlocks}</div></div>
   <div class="kpi"><div class="l">Tool calls</div><div class="v">${s.toolCalls}</div><div class="s">${s.toolErrors} errors</div></div>
   <div class="kpi"><div class="l">Output tokens</div><div class="v">${fmt(s.tokens.output)}</div><div class="s">${fmt((s.tokens.input||0)+(s.tokens.cache_read||0)+(s.tokens.cache_write||0))} context in</div></div></div>
  <div class="grid" style="margin-bottom:16px">
   <div class="card"><h2>Thought process flow</h2><div class="sub">Each step in order — <span style="color:var(--think)">■</span> thinking <span style="color:var(--tool)">■</span> tool <span style="color:var(--s3)">■</span> reply <span style="color:var(--s4)">■</span> your prompt</div><div id="flow"></div></div>
   <div class="card"><h2>Context growth</h2><div class="sub">Context tokens per assistant turn</div><div id="ctx"></div></div>
   <div class="card"><h2>Tools in this session</h2><div class="sub">Calls per tool</div><div class="bars" id="stools"></div></div></div>
  <div class="card"><h2>Transcript</h2><div class="sub">Click thinking or results to expand</div>
   <div class="filters">${[["user","Prompts"],["thinking","Thinking"],["assistant","Replies"],["tool","Tool calls"],["result","Tool results"],["side","Subagents"]].map(([k,l])=>`<label><input type="checkbox" data-f="${k}" ${k==="result"?"":"checked"}>${l}</label>`).join("")}</div>
   <div class="thread" id="thread"></div></div>`;
  $("#back").onclick=()=>{sel=null;renderList();render()};
  bars("#stools",tools,"var(--s1)");
  // flow strip
  const steps=s.events.filter(e=>["thinking","tool","assistant","user"].includes(e.k));
  const col={thinking:"var(--think)",tool:"var(--tool)",assistant:"var(--s3)",user:"var(--s4)"};
  const W=Math.max(400,$("#flow").clientWidth),cols=Math.max(1,Math.floor(W/12)),rows=Math.ceil(steps.length/cols)||1;let g="";
  steps.forEach((e,i)=>{const x=(i%cols)*12,y=Math.floor(i/cols)*12;g+=`<rect x="${x}" y="${y}" width="10" height="10" rx="2" fill="${col[e.k]}" data-tip="${esc(e.k+(e.tool?": "+e.tool:"")+" — "+(e.text||"").slice(0,140))}"/>`});
  $("#flow").innerHTML=steps.length?`<svg viewBox="0 0 ${W} ${rows*12}" width="100%" height="${rows*12}">${g}</svg>`:'<div class="empty">no steps</div>';
  // context line
  const u=s.events.filter(e=>e.k==="usage");const CW=Math.max(400,$("#ctx").clientWidth),CH=150,pl=40;const mx=Math.max(1,...u.map(e=>e.in));
  if(u.length>1){const pts=u.map((e,i)=>[pl+i/(u.length-1)*(CW-pl-6),CH-18-(e.in/mx)*(CH-28)]);
    let c=[0,.5,1].map(f=>`<line x1="${pl}" x2="${CW}" y1="${CH-18-f*(CH-28)}" y2="${CH-18-f*(CH-28)}" stroke="var(--grid)"/><text x="${pl-6}" y="${CH-14-f*(CH-28)}" text-anchor="end">${fmt(mx*f)}</text>`).join("");
    c+=`<path d="M${pts.map(p=>p.join(",")).join("L")}" fill="none" stroke="var(--s7)" stroke-width="2"/>`;
    c+=pts.map((p,i)=>`<circle cx="${p[0]}" cy="${p[1]}" r="6" fill="transparent" data-tip="turn ${i+1}: ${u[i].in.toLocaleString()} in · ${u[i].out.toLocaleString()} out"/>`).join("");
    c+=`<text x="${pl}" y="${CH-2}">turn 1</text><text x="${CW-6}" y="${CH-2}" text-anchor="end">turn ${u.length}</text>`;
    $("#ctx").innerHTML=`<svg viewBox="0 0 ${CW} ${CH}" width="100%" height="${CH}">${c}</svg>`}else $("#ctx").innerHTML='<div class="empty">not enough turns</div>';
  const renderThread=()=>{const on=Object.fromEntries([...document.querySelectorAll("[data-f]")].map(c=>[c.dataset.f,c.checked]));
    const label={user:"You",thinking:"Thinking",assistant:"Claude",tool:"Tool",result:"Result"};
    $("#thread").innerHTML=s.events.filter(e=>e.k!=="usage"&&on[e.k]&&(!e.side||on.side)).map(e=>`<div class="ev ${e.k} ${e.side?"side":""} ${e.err?"err":""}"><div class="h"><b>${label[e.k]}${e.tool?" · "+esc(e.tool):""}</b>${e.side?"<span>subagent</span>":""}${e.ts?`<span>${new Date(e.ts*1000).toLocaleTimeString()}</span>`:""}${e.err?'<span style="color:var(--bad)">error</span>':""}</div><div class="body">${esc(e.text)}</div></div>`).join("")||'<div class="empty">Nothing to show</div>';
    document.querySelectorAll(".ev.thinking,.ev.result").forEach(el=>el.onclick=()=>el.classList.toggle("open"))};
  document.querySelectorAll("[data-f]").forEach(c=>c.onchange=renderThread);renderThread();
}
load();setInterval(async()=>{const was=sel;await load();if(was){const s=D.sessions.find(x=>x.id===was);if(s&&s.active&&!document.querySelector(".ev.open"))openSession(was)}},15000);
addEventListener("resize",()=>{if(!sel&&D)draw()});
</script></body></html>"""

if __name__ == "__main__":
    main()
