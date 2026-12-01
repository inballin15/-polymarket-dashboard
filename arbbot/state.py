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
        json.dump(obj, f, indent=1, default=str)
    os.replace(tmp, path)


def save_state(state: dict, path: Path = STATE_PATH):
    state["updated_at"] = now_utc().isoformat()
    state["runs"] = state["runs"][-200:]
    state["positions"] = state["positions"][-1000:]
    save_json(state, path)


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
    arb = [p for p in settled if p.get("strategy") not in ("quick", "maker")]
    mk_all = [p for p in pos if p.get("strategy") == "maker"]
    return {
        "value_trades": sum(1 for p in pos if p.get("strategy") == "value"),
        "value_pnl": round(sum(p.get("realized_pnl", 0.0) for p in settled if p.get("strategy") == "value"), 2),
        "maker_trades": len(mk_all),
        "maker_pnl": round(sum(p.get("realized_pnl", 0.0) for p in mk_all if p["status"] in ("settled", "closed"))
                           + sum(p["expected_profit"] for p in mk_all if p["status"] == "open"), 2),
        "maker_sold_back": sum(1 for p in mk_all if p.get("close_reason") == "hedge failed: sold back"),
        "offers": len(state.get("quotes") or []),
        "arb_trades": sum(1 for p in pos if p.get("strategy") not in ("quick", "maker")),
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
