"""Persistent bot state, stored as JSON in docs/data so GitHub Pages can show it."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .config import STATE_PATH
from .models import now_utc


def default_state(bankroll: float) -> dict:
    return {
        "version": 1,
        "mode": "paper",
        "updated_at": None,
        "halted": False,
        "halt_reason": "",
        "paper": {"starting_bankroll": bankroll, "cash": bankroll},
        "positions": [],         # open + settled hedged positions
        "daily": {"date": "", "usd": 0.0},
        "opportunities": [],     # last scan
        "proposed_pairs": [],    # ML proposals for human review
        "runs": [],              # recent run log
        "stats": {},
    }


def load_state(bankroll: float, path: Path = STATE_PATH) -> dict:
    if path.exists():
        try:
            s = json.loads(path.read_text())
            base = default_state(bankroll)
            base.update(s)
            return base
        except ValueError:
            pass
    return default_state(bankroll)


def save_json(obj, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, separators=(",", ":"), default=str)  # compact: the phone downloads this
    os.replace(tmp, path)


def save_state(state: dict, path: Path = STATE_PATH):
    state["updated_at"] = now_utc().isoformat()
    state["runs"] = state["runs"][-200:]
    state["positions"] = state["positions"][-1000:]
    # lessons from earlier practice runs: keep only what the learner uses
    keep = ("strategy", "source", "mode", "status", "edge", "entry", "k_avg", "pm_avg", "feat", "opened_at",
            "closed_at", "settled_at", "cost", "fees", "realized_pnl", "close_reason", "market_id")
    state["learned_history"] = [{k: p[k] for k in keep if k in p} for p in state.get("learned_history") or []][-3000:]
    for p in state["positions"]:
        if p.get("status") != "open" and len(p.get("marks") or []) > 60:
            p["marks"] = p["marks"][-60:]
    save_json(state, path)


def daily_report(state: dict, now=None) -> dict:
    """Last 24 hours: closed profit by strategy, fees, open positions, failed orders."""
    from datetime import datetime, timedelta, timezone
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(hours=24)).isoformat()
    pos = state["positions"]
    closed = [p for p in pos if p["status"] in ("closed", "settled")
              and str(p.get("closed_at") or p.get("settled_at") or "") >= since]
    opened = [p for p in pos if str(p.get("opened_at", "")) >= since]
    open_ = [p for p in pos if p["status"] == "open"]
    names = {"quick": "Quick trades", "maker": "Market making", "value": "Value trades"}
    by: dict = {}
    for p in closed:
        k = names.get(p.get("strategy"), "Locked-in trades")
        b = by.setdefault(k, {"closed": 0, "pnl": 0.0, "wins": 0})
        b["closed"] += 1
        b["pnl"] = round(b["pnl"] + p.get("realized_pnl", 0.0), 2)
        b["wins"] += p.get("realized_pnl", 0) > 0
    runs = [r for r in state.get("runs", []) if str(r.get("at", "")) >= since]
    failed = sum(1 for r in runs for e in r.get("errors", [])
                 if any(w in e for w in ("entry", "hedge", "order", "exit", "sell back", "offer")))
    return {
        "date": now.date().isoformat(), "generated_at": now.isoformat(),
        "closed_trades": len(closed), "closed_pnl": round(sum(p.get("realized_pnl", 0.0) for p in closed), 2),
        "fees": round(sum(p.get("fees", 0.0) for p in opened), 2), "new_trades": len(opened),
        "open_positions": len(open_), "open_at_stake": round(sum(p["cost"] + p["fees"] for p in open_), 2),
        "locked_in_waiting": round(sum(p["expected_profit"] for p in open_ if p.get("strategy") not in ("quick", "value")), 2),
        "failed_orders": failed, "scans": len(runs), "by_strategy": by,
        "real_money": any(p["mode"] == "live" for p in opened),
    }


def compute_stats(state: dict) -> dict:
    pos = state["positions"]
    open_ = [p for p in pos if p["status"] == "open"]
    settled = [p for p in pos if p["status"] in ("settled", "closed")]
    realized = sum(p.get("realized_pnl", 0.0) for p in settled)
    # only arbitrage profit is locked in; quick trades count when they close
    locked = sum(p["expected_profit"] for p in open_ if p.get("strategy") != "quick")
    exposure = sum(p["cost"] + p["fees"] for p in open_)
    paper = state["paper"]
    quick = [p for p in settled if p.get("strategy") == "quick"]
    arb = [p for p in settled if p.get("strategy") in (None, "arb")]
    mk_all = [p for p in pos if p.get("strategy") == "maker"]
    return {
        "value_trades": sum(1 for p in pos if p.get("strategy") == "value"),
        "value_pnl": round(sum(p.get("realized_pnl", 0.0) for p in settled if p.get("strategy") == "value"), 2),
        "maker_trades": len(mk_all),
        "maker_pnl": round(sum(p.get("realized_pnl", 0.0) for p in mk_all if p["status"] in ("settled", "closed"))
                           + sum(p["expected_profit"] for p in mk_all if p["status"] == "open"), 2),
        "maker_sold_back": sum(1 for p in mk_all if p.get("close_reason") == "hedge failed: sold back"),
        "offers": len(state.get("quotes") or []),
        "arb_trades": sum(1 for p in pos if p.get("strategy") in (None, "arb")),
        "longshot_trades": sum(1 for p in pos if p.get("strategy") == "longshot"),
        "longshot_pnl": round(sum(p.get("realized_pnl", 0.0) for p in settled if p.get("strategy") == "longshot"), 2),
        "arb_pnl": round(sum(p.get("realized_pnl", 0.0) for p in arb), 2),
        "quick_trades": sum(1 for p in pos if p.get("strategy") == "quick"),
        "quick_open": sum(1 for p in open_ if p.get("strategy") == "quick"),
        "quick_pnl": round(sum(p.get("realized_pnl", 0.0) for p in quick), 2),
        "quick_win_rate": round(sum(1 for p in quick if p.get("realized_pnl", 0) > 0) / len(quick), 3) if quick else None,
        "open_positions": len(open_),
        "settled_positions": len(settled),
        "unhedged": sum(1 for p in pos if p["status"] == "unhedged"),
        "realized_pnl": round(realized, 2),
        "locked_profit_pending": round(locked, 2),
        "open_exposure": round(exposure, 2),
        "paper_cash": round(paper["cash"], 2),
        "paper_equity": round(paper["cash"] + exposure + locked, 2),
        "mismatched_resolutions": sum(1 for p in settled if p.get("resolution_mismatch")),
    }
