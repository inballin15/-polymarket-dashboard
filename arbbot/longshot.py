"""Long-shot fade: buy NO on markets where YES is priced as a long shot, and hold to settlement.

Why it can work: buyers overpay for lottery-ticket outcomes (the "favorite-long-shot bias"), so
contracts priced at a few cents win less often than their price implies. The NO side of those
markets has historically returned more than it costs. We measured this ourselves on settled Kalshi
markets before trading it (see config `longshot`), and only trade the price range and categories
where it held up.

Risk: each position usually wins a little (the NO price is 85-97c) and occasionally loses the whole
stake when the long shot comes in. So: many small positions, at most one per event, spread across
categories, held to settlement (no stop-loss: stops would sell exactly when the price is noisiest).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta

from .models import now_utc


@dataclass
class LongshotSignal:
    market_id: str
    event: str
    category: str
    title: str
    yes_bid: float        # what YES buyers pay (the long-shot price)
    no_ask: float         # what we pay for NO
    depth: float
    est_yes: float        # how often such long shots actually come in (from research)
    edge: float           # expected profit per NO contract after fees
    close_time: str


def candidates(markets, cfg: dict, now=None) -> list:
    """Kalshi markets worth fetching a book for: cheap YES, closing soon enough, liquid, allowed category."""
    now = now or now_utc()
    lo, hi = cfg.get("min_yes", 0.03), cfg.get("max_yes", 0.12)
    cats = set(cfg.get("categories") or [])
    skip = set(cfg.get("skip_series_prefixes") or [])
    out = []
    for m in markets:
        if m.venue != "kalshi" or not m.close_time or m.yes_ask is None:
            continue
        ex = m.extra or {}
        if cats and ex.get("category") not in cats:
            continue
        if any(m.id.startswith(p) for p in skip) or m.id.startswith("KXMVE"):
            continue
        hours = (m.close_time - now).total_seconds() / 3600
        if not (cfg.get("min_hours_left", 2) <= hours <= cfg.get("max_days_left", 14) * 24):
            continue
        if m.volume < cfg.get("min_volume", 500):
            continue
        # listed prices are a quick screen; the real check uses the order book
        if not (lo - 0.02 <= m.yes_ask <= hi + 0.03):
            continue
        out.append(m)
    return out


def est_yes_rate(yes_price: float, cfg: dict) -> float:
    """How often a long shot at this price actually wins, from our research table (conservative)."""
    table = cfg.get("yes_rate_table") or []          # [[max_price, actual_yes_rate], ...]
    for max_p, rate in sorted(table):
        if yes_price < max_p:
            return max(rate, yes_price * cfg.get("min_rate_vs_price", 0.5))
    return yes_price


def signal(m, book, fee_fn, cfg: dict) -> LongshotSignal | None:
    if not book or not book.no_asks or not book.yes_bids:
        return None
    no_ask, depth = book.no_asks[0]
    yes_bid = book.yes_bids[0][0]
    yes_implied = 1 - no_ask                       # what we are effectively betting against
    if not (cfg.get("min_yes", 0.03) <= yes_implied <= cfg.get("max_yes", 0.12)):
        return None
    if (1 - yes_bid) - no_ask > cfg.get("max_spread", 0.03) + 1e-9:
        return None                                # thin book
    est = est_yes_rate(yes_implied, cfg)
    edge = (1 - est) - no_ask - fee_fn(1, no_ask)  # held to settlement: one fee
    if edge < cfg.get("min_edge", 0.01):
        return None
    ex = m.extra or {}
    return LongshotSignal(m.id, ex.get("event_ticker") or m.id, ex.get("category", ""), m.text,
                          yes_implied, no_ask, depth, est, edge, m.close_time.isoformat())


def new_position(sig: LongshotSignal, n: int, fill: float, fee: float, mode: str, cfg: dict) -> dict:
    hold = timedelta(days=cfg.get("max_days_left", 14) + 7)
    return {
        "id": uuid.uuid4().hex[:10], "strategy": "longshot", "source": sig.category or "other", "mode": mode,
        "edge": round(sig.edge, 4), "status": "open", "opened_at": now_utc().isoformat(), "venue": "kalshi",
        "market_id": sig.market_id, "side": "no", "contracts": n, "entry": round(fill, 4),
        # held to settlement: no profit target, no stop (target above $1, stop at 0 never trigger)
        "target": 1.01, "stop": 0.0, "exit_by": None,
        "hold_until": (now_utc() + hold).isoformat(), "close_time": sig.close_time,
        "fair_at_entry": round(1 - sig.est_yes, 4),
        "cost": round(n * fill, 4), "fees": round(fee, 4),
        "expected_profit": round(n * (1 - sig.est_yes - fill) - fee, 4),
        "pm_id": sig.market_id, "k_id": sig.market_id, "k_event": sig.event,
        "pm_text": sig.title, "k_text": sig.title, "pm_url": "", "k_url": "https://kalshi.com/markets",
        "pm_side": "-", "k_side": "no", "pm_avg": 0, "k_avg": round(fill, 4),
        "feat": {"price": round(sig.yes_bid, 3), "category": sig.category},
    }
