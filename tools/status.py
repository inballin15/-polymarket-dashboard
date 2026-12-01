#!/usr/bin/env python3
"""One-screen bot summary from the published state (stdlib only, ~1 request).
Usage: python3 tools/status.py [--since-hours N]"""
import json, sys, urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone

URL = "https://raw.githubusercontent.com/inballin15/-polymarket-dashboard/bot-state/state.json"
hours = float(sys.argv[sys.argv.index("--since-hours") + 1]) if "--since-hours" in sys.argv else None
s = json.load(urllib.request.urlopen(URL, timeout=60))
now = datetime.now(timezone.utc)
since = (now - timedelta(hours=hours)).isoformat() if hours else ""
pos = s.get("positions", [])
done = [p for p in pos if p.get("status") in ("closed", "settled") and str(p.get("closed_at") or p.get("settled_at") or "") >= since]
opn = [p for p in pos if p.get("status") == "open"]
age = (now - datetime.fromisoformat(s["updated_at"])).total_seconds() / 60
print(f"updated {age:.0f}m ago | mode {s.get('mode')} | host {s.get('host')} | halted {s.get('halted')} paused {s.get('paused')}")
pp = s.get("paper", {})
real = sum(p.get("realized_pnl", 0) for p in pos if p.get("mode") != "live" and p.get("status") in ("closed", "settled"))
unr = sum(p.get("unrealized_pnl") or 0 for p in opn if p.get("mode") != "live")
print(f"practice: start ${pp.get('starting_bankroll')} reset {pp.get('reset_at', '-')[:16]} | balance ${pp.get('starting_bankroll', 0) + real + unr:.2f} | open {len(opn)} (${unr:+.2f})")
g = defaultdict(lambda: [0, 0, 0.0])
for p in done:
    k = p.get("strategy", "arb") + (":" + p["source"] if p.get("source") else "") + (":15m" if "15M" in str(p.get("market_id", "")) else "")
    g[k][0] += 1; g[k][1] += (p.get("realized_pnl") or 0) > 0; g[k][2] += p.get("realized_pnl") or 0
print(f"closed{' last %gh' % hours if hours else ''}:")
for k, (n, w, pl) in sorted(g.items()):
    print(f"  {k:22s} {n:4d} trades  {w / n:5.0%} won  ${pl:+8.2f}")
reasons = defaultdict(int)
for p in done:
    reasons[p.get("close_reason", "?")] += 1
print("exits:", dict(reasons))
for k, x in ((s.get("learning") or {}).get("by_strategy") or {}).items():
    if x.get("trades"):
        av = ", ".join(f"{a['feature']}={a['value']}" for a in x.get("avoid", []))
        print(f"learn {k}: edge {x['min_edge']} from {x['trades']} ({x.get('replayed', 0)} replayed) | avoid: {av or '-'}")
sh = s.get("shadow") or []
print(f"shadow (skipped chances followed): {sum(x['status']=='open' for x in sh)} open, {sum(x['status']=='closed' for x in sh)} closed, "
      f"${sum(x.get('realized_pnl') or 0 for x in sh if x['status']=='closed'):+.2f} if all taken")
for name in ("quick", "value"):
    pr = (s.get(name) or {}).get("progress") or {}
    if pr:
        print(f"{name} promotion: {pr.get('trades')}/{pr.get('need_trades')} trades, conf {pr.get('confidence')}, live {(s.get(name) or {}).get('live')}")
runs = s.get("runs", [])[-20:]
errs = [e for r in runs for e in r.get("errors", [])]
print(f"last {len(runs)} scans: errors {len(errs)}" + (f" | latest: {errs[-1][:120]}" if errs else ""))
notes = [n for r in runs for n in r.get("notes", [])]
if notes:
    print("notes:", notes[-3:])
