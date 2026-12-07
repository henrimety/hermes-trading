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
    eq = []
    for t in trades:
        eq.append(t.get("equity_after"))
    return [start] + [e for e in eq if e is not None]


# ---------------------------------------------------------------------------
# Chat: instant deterministic answers from the bot's own state; anything
# unmatched is queued for the Hermes brain (monitor-gated cron cycle).
# ---------------------------------------------------------------------------

_CHAT_LOG = STATE / "chat.jsonl"
_recent_posts = []  # simple in-process rate limit: epochs of accepted posts


def _chat_messages(limit=100):
    out = []
    try:
        lines = _CHAT_LOG.read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out[-limit:]


def _chat_append(msg):
    with open(_CHAT_LOG, "a") as f:
        f.write(json.dumps(msg) + "\n")


def _pending_brain_count():
    msgs = _chat_messages()
    replied = {m.get("reply_to") for m in msgs if m.get("reply_to")}
    return sum(1 for m in msgs
               if m.get("role") == "user" and m.get("id") not in replied)


def _answer(text):
    """Deterministic answers from live state. None = queue for the brain."""
    t = " ".join(text.lower().split())
    s = status_payload()
    hb = s["heartbeat"]
    stats = s["stats"]

    def hits(*words):
        # word-boundary match - substring matching lets 'hi' hide in 'think'
        return sum(1 for w in words if re.search(r"\b" + re.escape(w) + r"\b", t))

    rules = [
        (("help", "what can you", "commands"), _ans_help),
        (("hi", "hello", "hey", "yo"), _ans_help),
        (("status", "heartbeat", "how is", "how's", "alive", "running"), _ans_status),
        (("position", "holding", "open trade", "current trade"), _ans_position),
        (("trades", "trade history", "pnl", "profit", "loss", "losses"), _ans_trades),
        (("score", "sharpe", "drawdown", "performance", "return"), _ans_score),
        (("goal", "target"), _ans_goal),
        (("why", "reason", "picked", "chose", "chosen", "best"), _ans_why),
        (("strategy", "engine", "momentum", "rsi", "ema", "indicator"), _ans_strategy),
        (("reflect", "hypothesis", "learn", "evolve", "version"), _ans_reflect),
        (("risk", "sizing", "size", "stop", "position size"), _ans_risk),
        (("real", "broker", "live", "money", "api key"), _ans_paper),
        (("who", "what are you", "your name"), _ans_who),
    ]
    best = None
    best_score = 0
    for words, fn in rules:
        sc = hits(*words)
        if sc > best_score:
            best, best_score = fn, sc
    if best is None or best_score == 0:
        return None
    return best(s, hb, stats)


def _ans_help(s, hb, stats):
    return ("I'm this bot's console - I answer instantly from the live state.\n"
            "Try: 'status' - 'position' - 'trades' - 'score' - 'strategy' - "
            "'why momentum' - 'goal' - 'risk' - 'reflection'.\n"
            "Anything else gets queued for the Hermes brain, which replies on "
            "its next cycle (about every 30 minutes).")


def _ans_status(s, hb, stats):
    pos = "flat" if hb.get("position") is None else hb["position"]["side"]
    return (f"alive - last tick {hb.get('ts')}\n"
            f"asset {hb.get('asset')} {hb.get('instrument')} (paper) - "
            f"engine {hb.get('indicator')} on {hb.get('interval')} bars\n"
            f"price {round(hb.get('last_price') or 0, 2)} - RSI {hb.get('rsi')}\n"
            f"position: {pos} - equity ${hb.get('equity')}\n"
            f"{stats['n_trades']} closed trades - reflection in "
            f"{s['reflection']['trades_since']}/{s['reflection']['every']}")


def _ans_position(s, hb, stats):
    p = hb.get("position")
    if p is None:
        return "flat - no open paper position."
    o = p.get("option") or {}
    tp = f" - TP {round(p['limit_px'], 2)}" if p.get("limit_px") else ""
    return (f"{p['side']} {o.get('symbol', '')} - {round(p['qty'], 3)} contracts "
            f"@ {round(p['entry_px'], 2)}\nSL {round(p['stop_px'], 2)}{tp} - "
            f"entered {_fmt_ts(p.get('entry_ts'))}")


def _ans_trades(s, hb, stats):
    trades = _read_jsonl("trades.jsonl", 100)[::-1]
    if not trades:
        return "no closed trades yet - the market is closed; entries resume at the next RTH session."
    net = sum(t.get("pnl", 0) for t in trades)
    lines = [f"{stats['n_trades']} closed trades - net ${round(net, 2)} - "
             f"WR {stats and round(100 * sum(1 for t in trades if t.get('pnl', 0) > 0) / len(trades), 1)}%"]
    for t in trades[:3]:
        o = t.get("option") or {}
        lines.append(f"  {t['side']} {o.get('symbol', t.get('instrument', ''))} - "
                     f"{t.get('reason')} - r {t.get('r')} - pnl ${t.get('pnl')}")
    return "\n".join(lines)


def _ans_score(s, hb, stats):
    return (f"score {stats['score']:+.2f} in [-1, +1]\n"
            f"return {stats['realized_return'] * 100:+.2f}% vs target "
            f"{s['goal'].get('target_return_30d', 0.10) * 100:+.0f}%\n"
            f"drawdown {stats['max_drawdown'] * 100:.2f}% vs max "
            f"{s['goal'].get('max_drawdown', 0.08) * 100:.0f}%\n"
            f"sharpe {stats['sharpe']:.2f} vs min {s['goal'].get('min_sharpe', 1.2)}")


def _ans_goal(s, hb, stats):
    g = s["goal"]
    return (f"goal: +{g.get('target_return_30d', 0.10) * 100:.0f}% per 30d with "
            f"Sharpe >= {g.get('min_sharpe', 1.2)}\nfailure: "
            f"{g.get('max_drawdown', 0.08) * 100:.0f}% drawdown\n"
            f"every {g.get('reflection_every', 5)} closed trades the brain "
            f"changes exactly ONE variable\nprogress: {stats['realized_return'] * 100:+.2f}% "
            f"realized on {stats['n_trades']} trades")


def _ans_strategy(s, hb, stats):
    st = s["strategy"]
    e = st.get("engine") or {}
    extra = ""
    if e.get("lookback"):
        extra = f" - lookback {e['lookback']}, roc {e.get('roc_pct')}%, vwap filter {'on' if e.get('use_vwap') else 'off'}"
    elif e.get("ema_len"):
        extra = f" - ema{e['ema_len']}, htf{e.get('htf_len')}, vwap {'on' if e.get('use_vwap') else 'off'}"
    return (f"v{st['version']} - {st['indicator']} engine ({st.get('direction') or 'both'} directions){extra}\n"
            f"stop {st.get('stop_loss_pct')}% of premium - TP "
            f"{(e.get('take_profit_rr') or 2)}R - spend "
            f"{(st.get('position_size_r') or 0) * 100:.0f}% of equity\n"
            f"options: ~{s['strategy']['options'].get('moneyness_otm_pct', 2.5)}% OTM "
            f"(~25 delta), min {s['strategy']['options'].get('min_dte', 21)} DTE")


def _ans_why(s, hb, stats):
    return ("momentum won an empirical battery: 12 strategy families tested on "
            "QQQ 5m bars (59 days, 60/40 train/test split on a day boundary, "
            "2bps/side commission + slippage).\n"
            "momentum (ROC-12 continuation with VWAP side): train +0.12R, test "
            "+0.27R, net +$217 on both splits after costs.\n"
            "the original 9-EMA cross from the Pine script: train +0.16R but test "
            "-0.40R - rejected out-of-sample.\n"
            "honest caveats: 49 test trades (~2 sigma from zero), and the edge did "
            "not transfer to SPY - it is QQQ-specific. the reflection loop exists "
            "to falsify it with live data.")


def _ans_reflect(s, hb, stats):
    hyps = _read_jsonl("hypotheses.jsonl", 5)
    if not hyps:
        return ("no reflections yet - the first happens after "
                f"{s['reflection']['every']} closed trades. current count: "
                f"{s['reflection']['trades_since']}.")
    h = hyps[0]
    if h.get("variable"):
        return (f"latest hypothesis: {h['variable']} {h.get('old')} -> {h.get('new')} "
                f"({h.get('expected', '')})\nmode {h.get('mode')} - "
                f"{len(hyps)} logged in state/hypotheses.jsonl")
    return f"latest reflection: {h.get('reason', 'no change')} - {len(hyps)} logged."


def _ans_risk(s, hb, stats):
    st = s["strategy"]
    return (f"spend {(st.get('position_size_r') or 0) * 100:.0f}% of the $500 paper "
            f"equity on premium per trade\nstop at {st.get('stop_loss_pct')}% of "
            f"premium -> about 10% of equity risked per trade\n"
            f"single-leg long options only (defined risk), TP 2R, flatten at "
            f"session close\nno overnight holds, no real orders - paper only")


def _ans_paper(s, hb, stats):
    return ("no broker anywhere - this is pure paper trading.\nno API keys, no "
            "order routing; fills are simulated at the option mid on ~15-min "
            "delayed free data.\nlive mode refuses to start and has no "
            "execution code - going real would be a deliberate build.")


def _ans_who(s, hb, stats):
    return ("the console of a self-improving paper-trading worker deployed on "
            "Railway.\nthe 'brain' - a Hermes agent on a cron cycle - reflects on "
            "outcomes and evolves the strategy one variable at a time.\n"
            "instant answers here come from the live state; open questions "
            "queue for the brain.")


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
<div class="card" style="margin-top:14px"><h2>chat</h2>
<div id="chatlog" style="max-height:280px;overflow-y:auto;display:flex;flex-direction:column;gap:8px;margin-bottom:8px"></div>
<div style="display:flex;gap:6px;flex-wrap:wrap" id="chips"></div>
<div style="display:flex;gap:8px;margin-top:8px">
<input id="chatin" placeholder="ask the bot anything..." style="flex:1;background:var(--bg);border:1px solid var(--border);border-radius:8px;color:var(--fg);padding:8px 10px">
<button id="send" style="background:var(--accent);border:0;border-radius:8px;padding:8px 16px;color:#111;font-weight:600;cursor:pointer">send</button>
</div>
<div class="sub" style="margin-top:6px">instant answers from live state - anything else queues for the Hermes brain (replies on its next cycle, about every 30 minutes)</div>
</div>
<footer>paper trading only - no real orders - data ~15min delayed (free feeds) - auto-refresh 15s</footer>
<script>
const $=id=>document.getElementById(id);
const fmt=(x,d=2)=>x==null?'-':Number(x).toFixed(d);
const usd=x=>x==null?'-':(x<0?'-$':'$')+Math.abs(x).toFixed(2);
const CHIPS=['status','position','trades','score','strategy','why momentum?','risk','help'];
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function renderChat(msgs){
 const log=$('chatlog');if(!log)return;
 log.innerHTML=(msgs||[]).map(m=>{
  const role=m.role||'user';
  const tag=role==='brain'?'<span style="color:var(--blue)">[brain]</span>':role==='bot'?'<span style="color:var(--muted)">[console]</span>':'';
  const align=role==='user'?'margin-left:auto;background:var(--border)':'background:var(--card);border:1px solid var(--border)';
  return `<div style="max-width:80%;border-radius:10px;padding:8px 12px;white-space:pre-wrap;font-size:13px;${align}">${tag}${tag?' ':''}${esc(m.text||'')}</div>`;
 }).join('')||'<div class="sub">no messages yet - say hi</div>';
 log.scrollTop=log.scrollHeight;}
async function refreshChat(){try{renderChat(await jget('/api/chat'))}catch(e){}}
async function sendChat(t){
 t=(t||$('chatin').value).trim();if(!t)return;
 $('chatin').value='';
 try{const r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t})});
  const j=await r.json();
  if(j.error){alert(j.error);return}
  refreshChat();
 }catch(e){alert('send failed: '+e.message)}}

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
$('chips').innerHTML=CHIPS.map(c=>`<span class="pill" style="cursor:pointer" onclick="sendChat('${c.replace(/'/g,"\\'")}')">${c}</span>`).join('');
$('send').onclick=()=>sendChat();
$('chatin').addEventListener('keydown',e=>{if(e.key==='Enter')sendChat()});
refreshChat();setInterval(refreshChat,10000);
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
            elif route == "/api/chat":
                self._send(200, json.dumps(_chat_messages(100)))
            else:
                self._send(404, {"error": "not found"})
        except Exception as e:  # dashboard must never kill the worker
            try:
                self._send(500, {"error": str(e)})
            except Exception:
                pass

    def do_POST(self):
        if self.path.split("?")[0].rstrip("/") != "/api/chat":
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 2000:
                self._send(413, {"error": "too large"})
                return
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            text = str(body.get("text", "")).strip()[:500]
            if not text:
                self._send(400, {"error": "empty message"})
                return
            import time as _time
            now = _time.time()
            while _recent_posts and now - _recent_posts[0] > 60:
                _recent_posts.pop(0)
            if len(_recent_posts) >= 20:
                self._send(429, {"error": "rate limit - try again in a minute"})
                return
            _recent_posts.append(now)

            mid = f"{int(now * 1000)}"
            _chat_append({"id": mid, "ts": int(now), "role": "user", "text": text})
            answer = _answer(text)
            if answer is not None:
                _chat_append({"id": mid + "b", "ts": int(now), "role": "bot",
                              "reply_to": mid, "text": answer})
                self._send(200, {"queued": False})
            else:
                self._send(200, {"queued": True})
        except Exception as e:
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
