"""Read-only dashboard served by the worker itself.

Shows the live paper-trading state straight from the volume: heartbeat,
equity + curve, open position, strategy in force, goal progress and score,
recent trades, and the reflection log. Stdlib-only HTTP server on a daemon
thread; binds 0.0.0.0:$PORT (Railway injects PORT and routes the public
domain to it).

Endpoints: / (dashboard page) · /api/status · /api/trades ·
/api/hypotheses · /api/history
"""

from __future__ import annotations

import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

from . import score as score_mod
from .loop import read_trades

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"


def _read_json(name, default):
    try:
        return json.loads((STATE / name).read_text())
    except (OSError, json.JSONDecodeError):
        return default


def _read_jsonl(name, limit=50):
    p = STATE / name
    out = []
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return out
    for line in reversed(lines):
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        if len(out) >= limit:
            break
    return out


def _load_yaml(name):
    try:
        with open(STATE / name) as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _fmt_ts(ts):
    if not ts:
        return ""
    from .engines import to_ny
    return to_ny(float(ts)).strftime("%m-%d %H:%M")


def status_payload():
    hb = _read_json("heartbeat.json", {})
    goal = _load_yaml("goal.yaml")
    strategy = _load_yaml("strategy.yaml")
    trades = read_trades()
    stats = {
        "realized_return": round(score_mod.realized_return(trades), 6),
        "max_drawdown": round(score_mod.max_drawdown(trades), 6),
        "sharpe": round(score_mod.sharpe(trades), 4),
        "score": round(score_mod.score(trades, goal), 4),
        "n_trades": len(trades),
    }
    indicator = (strategy.get("entry") or {}).get("indicator", "rsi")
    engine_cfg = strategy.get(indicator) or {}
    history = []
    hdir = STATE / "history"
    if hdir.exists():
        for f in sorted(hdir.glob("v*.yaml")):
            m = re.match(r"v(\d+)", f.name)
            if not m:
                continue
            try:
                data = yaml.safe_load(f.read_text()) or {}
            except yaml.YAMLError:
                data = {}
            history.append({
                "version": data.get("version", m.group(1)),
                "indicator": (data.get("entry") or {}).get("indicator", "?"),
            })
    return {
        "heartbeat": hb,
        "goal": goal,
        "strategy": {
            "version": strategy.get("version", "?"),
            "indicator": indicator,
            "direction": (strategy.get("entry") or {}).get("direction", ""),
            "stop_loss_pct": strategy.get("stop_loss_pct"),
            "position_size_r": strategy.get("position_size_r"),
            "engine": engine_cfg,
            "options": strategy.get("options") or {},
        },
        "stats": stats,
        "equity_curve": _equity_curve(trades),
        "history": history,
        "reflection": {
            "due": hb.get("reflection_due", False),
            "trades_since": hb.get("trades_since_reflection", 0),
            "every": goal.get("reflection_every", 5),
        },
    }


def _equity_curve(trades):
    start = _read_json("equity.json", {}).get("equity", 500.0)
    curve = [start]
    # reconstruct forward from the trades' recorded equity_after (newest last)
    eq = []
    for t in trades:
        eq.append(t.get("equity_after"))
    return [start] + [e for e in eq if e is not None]


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>hermes-trading</title>
<style>
:root{--bg:#0b0e14;--card:#121722;--border:#1f2735;--fg:#e6edf3;--muted:#8b98a9;
--green:#3fb950;--red:#f85149;--blue:#58a6ff;--accent:#d29922}
*{box-sizing:border-box;margin:0}
body{background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,'Segoe UI',Roboto,sans-serif;padding:24px}
h1{font-size:18px;font-weight:600}h1 span{color:var(--muted);font-weight:400}
.grid{display:grid;gap:14px;margin-top:18px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr))}
.card{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px}
.card h2{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin-bottom:10px}
.big{font-size:30px;font-weight:700}
.sub{color:var(--muted);font-size:12px;margin-top:4px}
.kv{display:flex;justify-content:space-between;padding:3px 0;font-size:13px}
.kv b{color:var(--muted);font-weight:400}
.pos{font-size:16px;font-weight:600}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th{color:var(--muted);text-align:left;font-weight:400;padding:4px 6px;border-bottom:1px solid var(--border)}
td{padding:4px 6px;border-bottom:1px solid var(--border)}
.g{color:var(--green)}.r{color:var(--red)}
.bar{height:6px;background:var(--border);border-radius:3px;margin-top:8px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--accent)}
.pill{display:inline-block;padding:1px 8px;border:1px solid var(--border);border-radius:99px;font-size:11px;color:var(--muted)}
.spark{width:100%;height:56px;margin-top:6px}
footer{color:var(--muted);font-size:11px;margin-top:18px}
</style></head><body>
<h1>hermes-trading <span id="subtitle">- loading</span></h1>
<div class="grid">
 <div class="card"><h2>paper equity</h2><div class="big" id="equity">-</div>
  <div class="sub" id="eqsub">-</div><div class="bar"><i id="goalbar" style="width:0%"></i></div>
  <div class="sub" id="goalsub">-</div></div>
 <div class="card"><h2>score vs goal</h2><div class="big" id="score">-</div>
  <div class="kv"><b>return / target</b><span id="k-ret">-</span></div>
  <div class="kv"><b>drawdown / max</b><span id="k-dd">-</span></div>
  <div class="kv"><b>sharpe / min</b><span id="k-sh">-</span></div></div>
 <div class="card"><h2>position</h2><div class="pos" id="pos">flat</div>
  <div id="posdetail" class="sub"></div></div>
 <div class="card"><h2>strategy</h2><div class="pos" id="engine">-</div>
  <div id="stratdetail" class="sub"></div></div>
</div>
<div class="grid" style="grid-template-columns:1fr 1fr;margin-top:14px">
 <div class="card"><h2>equity curve</h2><svg class="spark" id="curve" preserveAspectRatio="none" viewBox="0 0 100 40"></svg></div>
 <div class="card"><h2>reflection loop</h2><div id="reflect" class="sub">-</div>
  <div id="hypo" style="margin-top:8px"></div></div>
</div>
<div class="card" style="margin-top:14px"><h2>recent trades</h2>
<table><thead><tr><th>closed</th><th>side</th><th>instrument</th><th>entry&rarr;exit</th><th>reason</th><th>r</th><th>pnl</th></tr></thead>
<tbody id="trades"><tr><td colspan="7" class="sub">none yet</td></tr></tbody></table></div>
<footer>paper trading only - no real orders - data ~15min delayed (free feeds) - auto-refresh 15s</footer>
<script>
const $=id=>document.getElementById(id);
const fmt=(x,d=2)=>x==null?'-':Number(x).toFixed(d);
const usd=x=>x==null?'-':(x<0?'-$':'$')+Math.abs(x).toFixed(2);
function spark(el,vals){
 if(!vals||vals.length<2){el.innerHTML='';return}
 const mn=Math.min(...vals),mx=Math.max(...vals),rg=(mx-mn)||1;
 const pts=vals.map((v,i)=>`${(i/(vals.length-1)*100).toFixed(2)},${(38-((v-mn)/rg)*36).toFixed(2)}`).join(' ');
 const up=vals[vals.length-1]>=vals[0];
 el.innerHTML=`<polyline points="${pts}" fill="none" stroke="${up?'#3fb950':'#f85149'}" stroke-width="1.6"/>`;}
async function jget(u){const r=await fetch(u);return r.json()}
async function tick(){
 try{
  const s=await jget('/api/status'), hb=s.heartbeat||{};
  $('subtitle').textContent=`- ${hb.asset||''} ${hb.instrument||''} options - ${hb.mode||''} - ${hb.ts||''}`;
  $('equity').textContent=usd(hb.equity);
  const eq0=500, tgt=0.10;
  const ret=(s.stats.realized_return*100);
  $('eqsub').textContent=`${s.stats.n_trades} closed trades - realized ${ret>=0?'+':''}${ret.toFixed(2)}%`;
  $('goalbar').style.width=Math.max(0,Math.min(100,ret/(tgt*100)*100))+'%';
  $('goalsub').textContent=`target +${tgt*100}% / 30d - ${Math.max(0,ret/(tgt*100)*100).toFixed(0)}% of the way`;
  const sc=s.stats.score;
  $('score').innerHTML=`<span class="${sc>=0?'g':'r'}">${sc>=0?'+':''}${sc.toFixed(2)}</span>`;
  $('k-ret').textContent=`${(s.stats.realized_return*100).toFixed(2)}% / +10%`;
  $('k-dd').textContent=`${(s.stats.max_drawdown*100).toFixed(2)}% / 8%`;
  $('k-sh').textContent=`${fmt(s.stats.sharpe)} / ${s.goal.min_sharpe}`;
  const p=hb.position;
  if(p){$('pos').innerHTML=`<span class="${p.side==='long'?'g':'r'}">${p.side.toUpperCase()}</span>`;
   const o=p.option||{};
   $('posdetail').innerHTML=`${o.symbol||''}<br>${fmt(p.qty,3)}ct @ ${fmt(p.entry_px)} | SL ${fmt(p.stop_px)}${p.limit_px?' | TP '+fmt(p.limit_px):''}`;}
  else{$('pos').textContent='flat';$('posdetail').textContent='no open paper position';}
  $('engine').textContent=`${s.strategy.indicator} v${s.strategy.version}`;
  const e=s.strategy.engine||{}, o=s.strategy.options||{};
  $('stratdetail').innerHTML=
   (e.lookback?`lookback ${e.lookback}, roc ${e.roc_pct}%, vwap ${e.use_vwap?'on':'off'}<br>`:'')+
   (e.ema_len?`ema${e.ema_len} / htf${e.htf_len}, vwap ${e.use_vwap?'on':'off'}<br>`:'')+
   `stop ${s.strategy.stop_loss_pct}% of premium - tp ${e.take_profit_rr||2}R - spend ${s.strategy.position_size_r*100}%<br>`+
   `~${o.moneyness_otm_pct}% OTM, min ${o.min_dte} DTE`;
  spark($('curve'),s.equity_curve);
  $('reflect').textContent=s.reflection.due?'DUE - next brain cycle will reflect':
   `${s.reflection.trades_since}/${s.reflection.every} trades since last reflection`;
  const hy=await jget('/api/hypotheses');
  $('hypo').innerHTML=hy.length?hy.slice(0,4).map(h=>`<div class="sub">${h.variable?h.variable+' '+h.old+'→'+h.new+' ('+(h.expected||h.reason||'')+')':h.reason||''}</div>`).join(''):'<div class="sub">no reflections yet</div>';
  const tr=await jget('/api/trades');
  $('trades').innerHTML=tr.length?tr.slice(0,15).map(t=>{
   const o=t.option||{};
   return `<tr><td>${new Date((t.closed||0)*1000).toLocaleString()}</td>
   <td class="${t.side==='long'?'g':'r'}">${t.side}</td>
   <td>${o.symbol||t.instrument||''}</td>
   <td>${fmt(t.entry_px)}→${fmt(t.exit_px)}</td><td>${t.reason||''}</td>
   <td class="${(t.r||0)>=0?'g':'r'}">${fmt(t.r)}</td>
   <td class="${(t.pnl||0)>=0?'g':'r'}">${usd(t.pnl)}</td></tr>`}).join(''):
   '<tr><td colspan="7" class="sub">no closed trades yet</td></tr>';
 }catch(e){$('subtitle').textContent='- dashboard error: '+e.message}
}
tick();setInterval(tick,15000);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        route = self.path.split("?")[0].rstrip("/") or "/"
        try:
            if route == "/":
                self._send(200, PAGE, "text/html; charset=utf-8")
            elif route == "/api/status":
                self._send(200, json.dumps(status_payload()))
            elif route == "/api/trades":
                self._send(200, json.dumps(_read_jsonl("trades.jsonl", 50)))
            elif route == "/api/hypotheses":
                self._send(200, json.dumps(_read_jsonl("hypotheses.jsonl", 20)))
            else:
                self._send(404, {"error": "not found"})
        except Exception as e:  # dashboard must never kill the worker
            try:
                self._send(500, {"error": str(e)})
            except Exception:
                pass

    def log_message(self, *args):
        pass  # keep Railway logs clean


def start(port=None):
    port = int(port or os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True,
                     name="dashboard").start()
    print(f"[dashboard] serving http://0.0.0.0:{port}/", flush=True)
    return server
