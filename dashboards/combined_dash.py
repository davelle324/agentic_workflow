#!/usr/bin/env python3
"""
Combined Sessions Dashboard — one local web GUI for BOTH Claude Code and opencode.

Wraps the two standalone dashboards without duplicating any parsing:

  * claude_dash.py   — JSONL transcripts under ~/.claude/projects      (parsed via claude_dash)
  * opencode_dash.py — SQLite db at ~/.local/share/opencode/opencode.db (read via opencode_dash,
                       opened read-only; the db module-level path is set here before use)

Every session gets a `source` tag ("claude" | "opencode") and a prefixed id
(`claude:<stem>` / `opencode:<ses_id>`) so ids never collide; `/api/session/<prefixed-id>`
routes to the right parser. `/api/overview?source=all|claude|opencode` filters the merged
session list server-side BEFORE aggregating, so KPIs, the daily chart, session lanes,
heatmap, tools, models, token mix, cost and the projects view all follow the filter.
Parsing stays cheap on refetch: each underlying parser caches per file / db fingerprint.

Resilient by design: if the Claude transcripts dir or the opencode db is missing (or the
db query fails), the dashboard keeps working with whatever source is available; the
overview payload's `sources` map notes which are present (with per-source session counts
and cost), and the UI shows a warning chip.

Cost: only opencode tracks real cost. The combined Cost KPI shows the combined sum with a
"opencode only" note when Claude contributes 0 (which is always, given transcript format);
the per-session Cost card is only rendered for opencode sessions.

Run:
    python3 combined_dash.py                      # http://localhost:8767
    python3 combined_dash.py --port 9000 --source claude
    python3 combined_dash.py --claude-dir ~/other/projects --db /path/to/opencode.db

Flags: --claude-dir (default ~/.claude/projects, honors $CLAUDE_CONFIG_DIR),
--db (default ~/.local/share/opencode/opencode.db), --port 8767, --host 127.0.0.1,
--source all|claude|opencode (initial filter the UI starts with).

UI: header has a segmented source filter (All / Claude / opencode) that refetches the
overview with the chosen source; sessions carry a small colored source badge in the
sidebar, the "recent" list, lane tooltips and the session detail header. Charts keep
project-based coloring.

Pure standard library — no pip installs needed.
"""
import argparse
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

import claude_dash
import opencode_dash

# Set in main(): where Claude Code transcripts live; the opencode db path is set on the
# opencode_dash module itself (opencode_dash.DB_PATH) since its helpers read that global.
CLAUDE_DIR: Path = None
DEFAULT_SOURCE = "all"

# session ids after the "source:" prefix: plain filenames / ses_-style ids only —
# no "/", "..", ":" or absolute paths may reach rglob / SQL (SQL is parameterized anyway).
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


# --------------------------------------------------------------------------- normalize

def _norm_light(s, source):
    """Copy a light session record from either source into one shared shape.

    Never mutates the input: opencode's overview returns a shared cached object and
    claude's parse cache backs its nested values, so we shallow-copy before tagging.
    """
    out = dict(s)
    out["id"] = f"{source}:{s['id']}"
    out["source"] = source
    out.setdefault("cost", 0.0)       # claude transcripts carry no cost
    out.setdefault("subagent", False)  # claude marks subagents as side events, not sessions
    out.setdefault("branch", None)
    if not isinstance(out.get("topTools"), list):
        out["topTools"] = []           # opencode light may hold {} for tool-less sessions
    return out


def _empty_totals():
    return {"sessions": 0, "active": 0, "messages": 0, "tool_calls": 0, "cost": 0.0,
            "input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}


def _empty_payload():
    return {"now": time.time(), "source": "all", "sessions": [], "projects": [],
            "daily": {}, "heat": {}, "tools": [], "models": [], "totals": _empty_totals()}


def _claude_payload():
    """claude_dash.overview with normalized (prefixed, source-tagged) light records.

    claude_dash.overview rebuilds its light/project dicts on every call (only the
    per-file parse is cached), so shallow copies here are cheap and safe.
    """
    ov = claude_dash.overview(CLAUDE_DIR)
    p = dict(ov)
    p["sessions"] = [_norm_light(s, "claude") for s in ov["sessions"]]
    tot = dict(ov["totals"])
    tot.setdefault("cost", 0.0)
    tot.setdefault("reasoning", 0)
    p["totals"] = tot
    p["source"] = "claude"
    return p


def _opencode_payload():
    """opencode_dash.overview with normalized light records.

    overview() returns its fingerprint-CACHED payload — we only read it and build new
    wrappers, so the cache is never polluted with prefixed ids.
    """
    ov = opencode_dash.overview()
    p = dict(ov)
    p["sessions"] = [_norm_light(s, "opencode") for s in ov["sessions"]]
    p["source"] = "opencode"
    return p


# --------------------------------------------------------------------------- merge

def _merge(a, b):
    """Additive merge of two normalized per-source payloads (both aggregations are
    per-session sums, so merging the aggregates equals aggregating the union)."""
    out = {"now": max(a["now"], b["now"]), "source": "all"}
    out["sessions"] = sorted(a["sessions"] + b["sessions"], key=lambda s: s["end"], reverse=True)

    daily = defaultdict(lambda: defaultdict(int))
    for src in (a, b):
        for day, counts in src["daily"].items():
            for proj, c in counts.items():
                daily[day][proj] += c
    out["daily"] = {d: dict(v) for d, v in daily.items()}

    heat = defaultdict(lambda: defaultdict(int))
    for src in (a, b):
        for wd, hours in src["heat"].items():
            for h, c in hours.items():
                heat[wd][h] += c
    out["heat"] = {w: dict(v) for w, v in heat.items()}

    tools = Counter(dict(a["tools"]))
    tools.update(dict(b["tools"]))
    out["tools"] = tools.most_common()
    models = Counter(dict(a["models"]))
    models.update(dict(b["models"]))
    out["models"] = models.most_common()

    tot = Counter(a["totals"])  # every totals key (incl. sessions/active/cost) is additive
    tot.update(b["totals"])
    out["totals"] = dict(tot)

    proj = {}
    for src in (a, b):
        for p in src["projects"]:
            q = proj.setdefault(p["project"], {"project": p["project"], "name": p["name"],
                                               "sessions": 0, "last": 0, "tokens": 0,
                                               "tools": Counter(), "titles": [],
                                               "branches": set(), "sources": set()})
            q["sessions"] += p["sessions"]
            q["last"] = max(q["last"], p["last"])
            q["tokens"] += p["tokens"]
            q["tools"].update(dict(p["tools"]))  # per-source already capped at 4 → approximation
            for t in p["titles"]:
                if len(q["titles"]) < 5:
                    q["titles"].append(t)
            q["branches"].update(p["branches"])
            q["sources"].add(src["source"])
    out["projects"] = sorted(({**q, "tools": q["tools"].most_common(4),
                               "branches": sorted(q["branches"]), "sources": sorted(q["sources"])}
                              for q in proj.values()), key=lambda p: p["last"], reverse=True)
    return out


# --------------------------------------------------------------------------- overview

def overview_combined(source):
    """Build the merged (or single-source) overview for one source filter.

    A missing/unreadable source never breaks the other one; `sources` records presence,
    session counts and cost per source, plus a note/error string when absent.
    """
    sources, built = {}, {}

    if CLAUDE_DIR is not None and CLAUDE_DIR.exists():
        try:
            p = _claude_payload()
            built["claude"] = p
            sources["claude"] = {"present": True, "sessions": len(p["sessions"]),
                                 "cost": p["totals"].get("cost", 0.0)}
        except Exception as e:
            sources["claude"] = {"present": False, "sessions": 0, "cost": 0.0,
                                 "error": str(e)}
    else:
        sources["claude"] = {"present": False, "sessions": 0, "cost": 0.0,
                             "note": f"directory not found: {CLAUDE_DIR}"}

    db = opencode_dash.DB_PATH
    if db and os.path.exists(db):
        try:
            p = _opencode_payload()
            built["opencode"] = p
            sources["opencode"] = {"present": True, "sessions": len(p["sessions"]),
                                   "cost": p["totals"].get("cost", 0.0)}
        except Exception as e:
            sources["opencode"] = {"present": False, "sessions": 0, "cost": 0.0,
                                   "error": str(e)}
    else:
        sources["opencode"] = {"present": False, "sessions": 0, "cost": 0.0,
                               "note": f"database not found: {db}"}

    if source in ("claude", "opencode"):
        payload = dict(built[source]) if source in built else _empty_payload()
    elif len(built) == 2:
        payload = _merge(built["claude"], built["opencode"])
    elif len(built) == 1:
        payload = dict(next(iter(built.values())))
    else:
        payload = _empty_payload()

    payload["source"] = source
    payload["sources"] = sources
    payload["claude_root"] = str(CLAUDE_DIR) if CLAUDE_DIR else ""
    payload["db_root"] = db or ""
    roots = []
    if sources["claude"]["present"]:
        roots.append(f"claude: {payload['claude_root']}")
    if sources["opencode"]["present"]:
        roots.append(f"opencode: {payload['db_root']}")
    payload["root"] = "  ·  ".join(roots) or "no data sources found"
    tot = dict(payload.get("totals") or _empty_totals())
    tot["cost"] = round((sources["claude"]["cost"] + sources["opencode"]["cost"]), 6)
    tot["cost_claude"] = sources["claude"]["cost"]
    tot["cost_opencode"] = sources["opencode"]["cost"]
    payload["totals"] = tot
    return payload


# --------------------------------------------------------------------------- server

class Handler(BaseHTTPRequestHandler):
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

    def _session(self, raw_id):
        """Route a prefixed session id to the right parser. Returns a shallow copy with
        id/source added (both parsers hand out cached dicts — never mutate those)."""
        prefix, _, sid = raw_id.partition(":")
        if not sid or not _SAFE_ID.fullmatch(sid):
            return None
        if prefix == "claude" and CLAUDE_DIR is not None:
            for p in CLAUDE_DIR.rglob(f"{sid}.jsonl"):
                s = dict(claude_dash.parse_session(p))
                s["id"] = raw_id
                s["source"] = "claude"
                s.setdefault("cost", 0.0)
                return s
        elif prefix == "opencode":
            s = opencode_dash.session_detail(sid)
            if s is not None:
                s = dict(s)
                s["id"] = raw_id
                s["source"] = "opencode"
                return s
        return None

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path == "/":
                page = PAGE.replace("__DEFAULT_SOURCE__", DEFAULT_SOURCE)
                return self._send(200, page, "text/html; charset=utf-8")
            if u.path == "/api/overview":
                q = parse_qs(u.query)
                source = (q.get("source", ["all"])[0] or "all").lower()
                if source not in ("all", "claude", "opencode"):
                    source = "all"
                return self._send(200, json.dumps(overview_combined(source)), "application/json")
            if u.path.startswith("/api/session/"):
                s = self._session(unquote(u.path.rsplit("/", 1)[-1]))
                if s is None:
                    return self._send(404, '{"error":"session not found"}', "application/json")
                return self._send(200, json.dumps(s), "application/json")
            return self._send(404, "not found", "text/plain")
        except Exception as e:
            return self._send(500, json.dumps({"error": str(e)}), "application/json")


def main():
    global CLAUDE_DIR, DEFAULT_SOURCE
    default_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / "projects"
    default_db = os.path.expanduser(os.path.join("~", ".local", "share", "opencode", "opencode.db"))
    ap = argparse.ArgumentParser(
        description="Combined local dashboard for Claude Code + opencode sessions")
    ap.add_argument("--claude-dir", default=str(default_dir),
                    help=f"Claude Code transcripts folder (default {default_dir})")
    ap.add_argument("--db", default=default_db, help=f"opencode sqlite db (default {default_db})")
    ap.add_argument("--port", type=int, default=8767)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--source", choices=["all", "claude", "opencode"], default="all",
                    help="initial source filter shown by the UI (default all)")
    a = ap.parse_args()
    CLAUDE_DIR = Path(os.path.expanduser(a.claude_dir))
    opencode_dash.DB_PATH = os.path.expanduser(a.db)  # its helpers read this module global
    DEFAULT_SOURCE = a.source
    if not CLAUDE_DIR.exists():
        print(f"warning: {CLAUDE_DIR} does not exist yet — Claude sessions will be unavailable",
              file=sys.stderr)
    if not os.path.exists(opencode_dash.DB_PATH):
        print(f"warning: {opencode_dash.DB_PATH} does not exist yet — opencode sessions will be unavailable",
              file=sys.stderr)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Combined dashboard → http://localhost:{a.port}   "
          f"(claude: {CLAUDE_DIR}  ·  opencode: {opencode_dash.DB_PATH})   Ctrl+C to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


# --------------------------------------------------------------------------- page
# Base: opencode_dash PAGE (the superset: cost + reasoning tokens), plus:
#   * segmented source filter in the header (refetches /api/overview?source=)
#   * colored source badges (.sb) in sidebar / recent / lane tooltips / detail header
#   * per-source session counts in meta line and Sessions KPI; cost note (opencode only)

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sessions · Claude Code + opencode</title>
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
header{display:flex;align-items:center;gap:16px;padding:14px 22px;border-bottom:1px solid var(--border);background:var(--surface);position:sticky;top:0;z-index:5;flex-wrap:wrap}
header h1{font-size:17px;margin:0;font-weight:650;letter-spacing:-.01em}
header .dot{width:9px;height:9px;border-radius:50%;background:var(--accent)}
header .meta{color:var(--muted);font-size:12px;margin-left:auto}
nav{display:flex;gap:4px}
nav button{background:none;border:0;padding:6px 12px;border-radius:7px;color:var(--text-2);font:inherit;cursor:pointer}
nav button.on{background:var(--surface-2);color:var(--text);font-weight:600}
.seg{display:flex;gap:2px;background:var(--surface-2);border:1px solid var(--border);border-radius:9px;padding:2px}
.seg button{background:none;border:0;padding:4px 11px;border-radius:7px;color:var(--text-2);font:inherit;font-size:12.5px;cursor:pointer}
.seg button.on{background:var(--surface);color:var(--text);font-weight:650;box-shadow:0 1px 3px rgba(0,0,0,.12)}
.seg button.f-claude.on{color:var(--accent)}.seg button.f-opencode.on{color:var(--s7)}
.sb{display:inline-block;padding:1px 7px;border-radius:99px;font-size:10.5px;font-weight:650;color:#fff;vertical-align:1px;letter-spacing:.02em}
.sb.claude{background:var(--accent)}.sb.opencode{background:var(--s7)}
.wrap{display:grid;grid-template-columns:320px 1fr;min-height:calc(100vh - 56px)}
aside{border-right:1px solid var(--border);background:var(--surface);overflow:auto;height:calc(100vh - 56px);position:sticky;top:56px}
aside .search{padding:12px;border-bottom:1px solid var(--border);position:sticky;top:0;background:var(--surface)}
aside input{width:100%;padding:8px 10px;border:1px solid var(--border);border-radius:8px;background:var(--bg);color:var(--text);font:inherit}
.sess{padding:11px 14px;border-bottom:1px solid var(--border);cursor:pointer}
.sess:hover{background:var(--surface-2)}.sess.sel{background:var(--surface-2);box-shadow:inset 3px 0 var(--accent)}
.sess .t{font-weight:560;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.sess .m{color:var(--muted);font-size:12px;margin-top:3px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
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
@media (max-width:860px){.wrap{grid-template-columns:1fr}aside{position:static;max-height:280px}.grid{grid-template-columns:1fr}header .meta{margin-left:0;flex-basis:100%}}
</style></head><body>
<header><span class="dot"></span><h1>All Sessions</h1>
<nav><button data-v="overview" class="on">Overview</button><button data-v="projects">Projects</button><button data-v="usage">Tokens &amp; tools</button></nav>
<nav id="src" class="seg" title="Source filter"><button data-src="all" class="on">All</button><button data-src="claude" class="f-claude">Claude</button><button data-src="opencode" class="f-opencode">opencode</button></nav>
<span class="meta" id="meta">loading…</span></header>
<div class="wrap"><aside><div class="search"><input id="q" placeholder="Filter sessions…"></div><div id="list"></div></aside>
<main id="main"><div class="empty">Loading sessions…</div></main></div>
<div id="tip"></div>
<script>
const $=s=>document.querySelector(s), esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const fmt=n=>n>=1e9?(n/1e9).toFixed(1)+"B":n>=1e6?(n/1e6).toFixed(1)+"M":n>=1e3?(n/1e3).toFixed(1)+"k":String(n||0);
const money=v=>"$"+(v>=100?Math.round(v):v>=1?v.toFixed(2):v.toFixed(3));
const ago=t=>{const s=Date.now()/1000-t;return s<60?"just now":s<3600?Math.floor(s/60)+"m ago":s<86400?Math.floor(s/3600)+"h ago":Math.floor(s/86400)+"d ago"};
const dur=s=>s<60?Math.round(s)+"s":s<3600?Math.round(s/60)+"m":(s/3600).toFixed(1)+"h";
const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const SER=[1,2,3,4,5,6,7,8].map(i=>`var(--s${i})`);
const srcBadge=s=>s?`<span class="sb ${s==="claude"?"claude":"opencode"}">${s==="claude"?"Claude":"opencode"}</span>`:"";
// same badge but single-quoted attrs, safe inside double-quoted data-tip attributes (lane tooltips)
const srcBadgeQ=s=>s?`<span class='sb ${s==="claude"?"claude":"opencode"}'>${s==="claude"?"Claude":"opencode"}</span>`:"";
let D=null, view="overview", sel=null, projColor={}, SRC="__DEFAULT_SOURCE__";
const tip=$("#tip");
function showTip(e,h){tip.innerHTML=h;tip.style.opacity=1;const x=Math.min(e.clientX+14,innerWidth-tip.offsetWidth-8);tip.style.left=x+"px";tip.style.top=(e.clientY+14)+"px"}
function hideTip(){tip.style.opacity=0}
document.addEventListener("mousemove",e=>{const el=e.target.closest("[data-tip]");el?showTip(e,el.dataset.tip):hideTip()});

function srcBits(){const sc=D&&D.sources||{};const b=[];
  if(sc.claude)b.push(sc.claude.present?`${sc.claude.sessions} claude`:`<span style="color:var(--bad)">claude unavailable</span>`);
  if(sc.opencode)b.push(sc.opencode.present?`${sc.opencode.sessions} opencode`:`<span style="color:var(--bad)">opencode unavailable</span>`);
  return b}
async function load(){
  try{const r=await fetch("/api/overview?source="+encodeURIComponent(SRC));D=await r.json()}catch(e){$("#meta").textContent="server unreachable";return}
  if(!D||D.error){$("#meta").textContent="server error";$("#main").innerHTML=`<div class="empty">Could not build the overview.<br><code>${esc((D&&D.error)||"unknown error")}</code></div>`;return}
  // stable project colors by first appearance (most recent first); >7 fold into "Other"
  const names=[...new Set(D.projects.map(p=>p.name))];
  names.forEach((n,i)=>{if(!(n in projColor))projColor[n]=Object.keys(projColor).length<7?SER[Object.keys(projColor).length]:"var(--muted)"});
  const bits=srcBits();
  $("#meta").innerHTML=`${D.totals.sessions} sessions${bits.length?` (${bits.join(" · ")})`:""} · ${D.totals.active?`<span class="live">${D.totals.active} active</span>`:"none active"} · updated ${new Date().toLocaleTimeString()}`;
  renderList(); if(!sel) render();
}
function renderList(){
  const q=$("#q").value.toLowerCase();
  const items=D.sessions.filter(s=>!q||(s.title+" "+s.project+" "+(s.branch||"")).toLowerCase().includes(q));
  $("#list").innerHTML=items.map(s=>`<div class="sess ${sel===s.id?"sel":""}" data-id="${s.id}">
   <div class="t">${srcBadge(s.source)} ${esc(s.title)}</div>
   <div class="m">${s.active?'<span class="live">live</span>':""}<span><i style="display:inline-block;width:8px;height:8px;border-radius:2px;background:${projColor[s.projectName]||"var(--muted)"}"></i> ${esc(s.projectName)}</span><span>${ago(s.end)}</span><span>${s.userMsgs} prompts · ${s.toolCalls} tools</span></div></div>`).join("")||'<div class="empty">No sessions</div>';
  document.querySelectorAll(".sess").forEach(el=>el.onclick=()=>openSession(el.dataset.id));
}
$("#q").oninput=()=>renderList();
document.querySelectorAll("nav button[data-v]").forEach(b=>b.onclick=()=>{view=b.dataset.v;sel=null;document.querySelectorAll("nav button[data-v]").forEach(x=>x.classList.toggle("on",x===b));renderList();render()});
document.querySelectorAll("#src button").forEach(b=>{if(b.dataset.src===SRC)document.querySelectorAll("#src button").forEach(x=>x.classList.toggle("on",x===b));
  b.onclick=()=>{if(SRC===b.dataset.src)return;SRC=b.dataset.src;sel=null;projColor={};document.querySelectorAll("#src button").forEach(x=>x.classList.toggle("on",x===b));load()}});

function kpis(){const t=D.totals;const bits=srcBits();return `<div class="kpis">
 <div class="kpi"><div class="l">Sessions</div><div class="v">${t.sessions}</div><div class="s">${bits.join(" · ")||"no sources"}</div></div>
 <div class="kpi"><div class="l">Messages</div><div class="v">${fmt(t.messages)}</div><div class="s">user + assistant turns</div></div>
 <div class="kpi"><div class="l">Tool calls</div><div class="v">${fmt(t.tool_calls)}</div><div class="s">${D.tools.length} distinct tools</div></div>
 <div class="kpi"><div class="l">Output tokens</div><div class="v">${fmt(t.output)}</div><div class="s">${fmt(t.reasoning)} reasoning</div></div>
 <div class="kpi"><div class="l">Cost</div><div class="v">${money(t.cost||0)}</div><div class="s">${(t.cost_claude||0)>0?"claude + opencode":"opencode only · Claude transcripts don't track cost"}</div></div>
 <div class="kpi"><div class="l">Cache reads</div><div class="v">${fmt(t.cache_read)}</div><div class="s">${fmt(t.cache_write)} written</div></div></div>`}

function render(){
  const m=$("#main");
  if(!D.sessions.length){const sc=D.sources||{};const miss=[];
    if(!sc.claude||!sc.claude.present)miss.push(`Claude: <code>${esc((sc.claude&&(sc.claude.error||sc.claude.note))||"empty")}</code>`);
    if(!sc.opencode||!sc.opencode.present)miss.push(`opencode: <code>${esc((sc.opencode&&(sc.opencode.error||sc.opencode.note))||"empty")}</code>`);
    m.innerHTML=`<div class="empty">No ${SRC==="all"?"":SRC+" "}sessions found.<br>${miss.length?miss.join("<br>")+"<br>":""}claude dir: <code>${esc(D.claude_root)}</code> · opencode db: <code>${esc(D.db_root)}</code><br>Start a session in either tool, or run with <code>--claude-dir</code> / <code>--db</code>.</div>`;return}
  if(view==="overview") m.innerHTML=kpis()+`<div class="grid">
   <div class="card full"><h2>Activity timeline</h2><div class="sub">Messages per day, last 21 days, by project</div><div id="daily"></div><div class="legend" id="dlegend"></div></div>
   <div class="card full"><h2>Session lanes</h2><div class="sub">When each recent session ran (last 48 hours) — click a bar to open it</div><div id="lanes"></div></div>
   <div class="card"><h2>When you work</h2><div class="sub">Messages by weekday and hour</div><div id="heat"></div></div>
   <div class="card"><h2>Currently working on</h2><div class="sub">Most recent sessions</div><div id="recent"></div></div></div>`;
  if(view==="projects") m.innerHTML=kpis()+`<div class="grid">${D.projects.map(p=>`<div class="proj">
   <h3><i style="display:inline-block;width:10px;height:10px;border-radius:3px;background:${projColor[p.name]};margin-right:6px"></i>${esc(p.name)}</h3>
   <div class="path">${esc(p.project)}</div>
   <div style="margin-top:6px;font-size:12.5px;color:var(--text-2)">${p.sessions} session${p.sessions>1?"s":""} · last active ${ago(p.last)} · ${fmt(p.tokens)} tokens ${p.sources?p.sources.map(srcBadge).join(" "):""}</div>
   <ul>${p.titles.map(t=>`<li>${esc(t)}</li>`).join("")}</ul>
   <div>${p.branches.map(b=>`<span class="chip">⎇ ${esc(b)}</span>`).join("")}${p.tools.map(([n,c])=>`<span class="chip">${esc(n)} ${c}</span>`).join("")}</div></div>`).join("")}</div>`;
  if(view==="usage") m.innerHTML=kpis()+`<div class="grid">
   <div class="card"><h2>Tool usage</h2><div class="sub">${SRC==="all"?"Claude + opencode, all sessions":"all sessions"}</div><div class="bars" id="tools"></div></div>
   <div class="card"><h2>Tokens by project</h2><div class="sub">Input + output + reasoning</div><div class="bars" id="ptok"></div></div>
   <div class="card"><h2>Token mix</h2><div class="sub">Where tokens went, all sessions</div><div id="mix"></div></div>
   <div class="card"><h2>Models</h2><div class="sub">Assistant turns per model</div><div class="bars" id="models"></div></div>
   <div class="card full"><h2>Heaviest sessions</h2><div class="sub">By output tokens</div><div class="bars" id="heavy"></div></div></div>`;
  draw();
}

function draw(){
  if(view==="overview"){dailyChart();lanes();heat();
    $("#recent").innerHTML=D.sessions.slice(0,6).map(s=>`<div class="sess" data-id="${s.id}" style="border:0;border-bottom:1px solid var(--border);padding:9px 0"><div class="t">${srcBadge(s.source)} ${esc(s.title)}</div><div class="m">${s.active?'<span class="live">live</span>':""}<span>${esc(s.projectName)}</span>${s.branch?`<span>⎇ ${esc(s.branch)}</span>`:""}<span>${ago(s.end)}</span>${(s.topTools||[]).map(([n])=>`<span class="chip" style="margin:0">${esc(n)}</span>`).join("")}</div></div>`).join("");
    document.querySelectorAll("#recent .sess").forEach(el=>el.onclick=()=>openSession(el.dataset.id));}
  if(view==="usage"){
    bars("#tools",D.tools.slice(0,14),"var(--s1)");
    const pt={};D.sessions.forEach(s=>pt[s.projectName]=(pt[s.projectName]||0)+(s.tokens.input||0)+(s.tokens.output||0)+(s.tokens.reasoning||0));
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
    g+=`<rect x="${x0}" y="${Y}" width="${x1-x0}" height="${rh-8}" rx="4" fill="${projColor[s.projectName]}" data-tip="<b>${esc(s.title)}</b><br>${srcBadgeQ(s.source)} ${esc(s.projectName)} · ${dur(s.end-s.start)} · ${s.toolCalls} tools" data-id="${s.id}" style="cursor:pointer"/>`;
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
function mix(){const t=D.totals;const rows=[["Cache read",t.cache_read||0,"var(--s1)"],["Cache write",t.cache_write||0,"var(--s3)"],["Fresh input",t.input||0,"var(--s4)"],["Reasoning",t.reasoning||0,"var(--think)"],["Output",t.output||0,"var(--s2)"]];
  const sum=rows.reduce((a,r)=>a+r[1],0)||1;let x=0,g="";const W=500;
  rows.forEach(([n,v,c])=>{const w=v/sum*W;if(w>0)g+=`<rect x="${x}" y="0" width="${Math.max(w-2,1)}" height="26" rx="4" fill="${c}" data-tip="${n}: ${v.toLocaleString()} (${(v/sum*100).toFixed(1)}%)"/>`;x+=w});
  $("#mix").innerHTML=`<svg viewBox="0 0 ${W} 26" width="100%" height="26" preserveAspectRatio="none">${g}</svg><div class="legend">${rows.map(([n,v,c])=>`<span><i style="background:${c}"></i>${n} ${fmt(v)} · ${(v/sum*100).toFixed(0)}%</span>`).join("")}</div>`}

async function openSession(id){
  sel=id;renderList();const m=$("#main");m.innerHTML='<div class="empty">Loading…</div>';
  const s=await (await fetch("/api/session/"+encodeURIComponent(id))).json();
  if(s.error){m.innerHTML=`<div class="empty">${esc(s.error)}</div>`;return}
  const lite=D.sessions.find(x=>x.id===id)||{};
  const tools=Object.entries(s.tools).sort((a,b)=>b[1]-a[1]);
  m.innerHTML=`<div style="display:flex;gap:10px;align-items:center;margin-bottom:10px"><button class="back" id="back">← Back</button>${lite.active?'<span class="live">live — auto-refreshing</span>':""}${srcBadge(s.source)}</div>
  <h2 style="margin:0 0 4px;font-size:20px;letter-spacing:-.01em">${esc(s.title)}</h2>
  <div style="color:var(--muted);font-size:12.5px;margin-bottom:14px">${esc(s.project)}${s.branch?" · ⎇ "+esc(s.branch):""} · ${esc(s.model||"")}${s.agent?" · agent: "+esc(s.agent):""} · ${new Date(s.start*1000).toLocaleString()} → ${ago(s.end)} (${dur(s.end-s.start)})</div>
  <div class="kpis">
   <div class="kpi"><div class="l">Prompts</div><div class="v">${s.userMsgs}</div></div>
   <div class="kpi"><div class="l">Thinking blocks</div><div class="v">${s.thinkingBlocks}</div></div>
   <div class="kpi"><div class="l">Tool calls</div><div class="v">${s.toolCalls}</div><div class="s">${s.toolErrors} errors</div></div>
   <div class="kpi"><div class="l">Output tokens</div><div class="v">${fmt(s.tokens.output)}</div><div class="s">${fmt((s.tokens.input||0)+(s.tokens.cache_read||0)+(s.tokens.cache_write||0))} context in${(s.tokens.reasoning||0)?` · ${fmt(s.tokens.reasoning)} reasoning`:""}</div></div>
   ${s.source==="opencode"?`<div class="kpi"><div class="l">Cost</div><div class="v">${money(s.cost||0)}</div><div class="s">tracked by opencode</div></div>`:`<div class="kpi"><div class="l">Cost</div><div class="v">—</div><div class="s">not tracked by Claude Code</div></div>`}</div>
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
    const label={user:"You",thinking:"Thinking",assistant:(s.source==="claude"?"Claude":"Assistant"),tool:"Tool",result:"Result"};
    $("#thread").innerHTML=s.events.filter(e=>e.k!=="usage"&&on[e.k]&&(!e.side||on.side)).map(e=>`<div class="ev ${e.k} ${e.side?"side":""} ${e.err?"err":""}"><div class="h"><b>${label[e.k]}${e.tool?" · "+esc(e.tool):""}</b>${e.side?"<span>subagent</span>":""}${e.ts?`<span>${new Date(e.ts*1000).toLocaleTimeString()}</span>`:""}${e.err?'<span style="color:var(--bad)">error</span>':""}</div><div class="body">${esc(e.text)}</div></div>`).join("")||'<div class="empty">Nothing to show</div>';
    document.querySelectorAll(".ev.thinking,.ev.result").forEach(el=>el.onclick=()=>el.classList.toggle("open"))};
  document.querySelectorAll("[data-f]").forEach(c=>c.onchange=renderThread);renderThread();
}
load();setInterval(async()=>{const was=sel;await load();if(was){const s=D.sessions.find(x=>x.id===was);if(s&&s.active&&!document.querySelector(".ev.open"))openSession(was)}},15000);
addEventListener("resize",()=>{if(!sel&&D)draw()});
</script></body></html>"""

if __name__ == "__main__":
    main()
