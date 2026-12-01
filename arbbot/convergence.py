"""Quick trades ("convergence"): small, repeatable profits on one exchange.

Both exchanges list the same event (only auto-checked or approved pairs are used). When one
exchange sells a side clearly below what the other exchange's market says it is worth, buy
it there, then sell as soon as the price recovers part of the gap. Unlike arbitrage this is
NOT locked-in: it can lose, so every trade has
  * a take-profit (sell once the bid recovers `take_profit_frac` of the gap),
  * a stop-loss (sell if the bid falls `stop_loss` below the entry),
  * a time limit (sell after `max_hold_hours`),
and the strategy trades pretend money until its own track record proves it works
(`promote_*`), dropping back to practice if live results turn negative (`demote_*`).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from .arb import kalshi_fee, polymarket_fee
from .models import Book, now_utc


def _mid(book: Book, side: str, max_spread: float) -> float | None:
    """Fair value of `side` on the reference exchange: midpoint of its best bid/ask."""
    asks = book.yes_asks if side == "yes" else book.no_asks
    bids = book.yes_bids if side == "yes" else book.no_bids
    if not asks or not bids:
        return None
    ask, bid = asks[0][0], bids[0][0]
    if ask - bid > max_spread or ask <= bid:
        return None
    return (ask + bid) / 2


def fee(venue: str, contracts: float, price: float, cfg: dict) -> float:
    if venue == "kalshi":
        return kalshi_fee(contracts, price, cfg.get("kalshi_fee_rate", 0.07))
    return polymarket_fee(contracts, price, rate=cfg.get("polymarket_us_fee_rate", 0.0695))


@dataclass
class Signal:
    venue: str            # where to buy: "kalshi" | "polymarket_us"
    market_id: str
    side: str             # side bought on that venue
    ask: float
    depth: float
    fair: float           # value implied by the other exchange
    net_edge: float       # per contract after entry+exit fees, if it converges to fair
    pm_id: str
    k_id: str
    event: str
    bid: float = 0.0      # what it could be sold for at entry (stop-loss baseline)
    feat: dict | None = None


def find_signals(tp, pm_book: Book, k_book: Book, conv: dict, arb: dict) -> list[Signal]:
    """Look for a side that is cheap on one exchange relative to the other's midpoint."""
    out = []
    max_spread = conv.get("max_reference_spread", 0.04)
    for side in ("yes", "no"):
        # same side on the other venue (pairs can be inverted: PM YES == Kalshi NO)
        k_side = side if not tp.invert else ("no" if side == "yes" else "yes")
        for venue, book, ref_book, ref_side, mid_id in (
            ("polymarket_us", pm_book, k_book, k_side, tp.pm.id),
            ("kalshi", k_book, pm_book, side, tp.k.id),
        ):
            buy_side = side if venue == "polymarket_us" else k_side
            asks = book.yes_asks if buy_side == "yes" else book.no_asks
            if not asks:
                continue
            fair = _mid(ref_book, ref_side, max_spread)
            if fair is None or not (0.05 <= fair <= 0.95):
                continue
            ask, depth = asks[0]
            bids = book.yes_bids if buy_side == "yes" else book.no_bids
            if not bids or ask - bids[0][0] > conv.get("max_entry_spread", 0.06):
                continue  # thin market: it would show a big "loss" the moment we buy
            gap = fair - ask
            if gap <= 0 or gap > arb.get("max_edge", 0.15):
                continue  # too big a gap usually means the markets aren't really the same
            net = gap - fee(venue, 1, ask, arb) - fee(venue, 1, fair, arb)
            if net >= conv.get("min_edge", 0.03):
                out.append(Signal(venue, mid_id, buy_side, ask, depth, fair, net, tp.pm.id, tp.k.id,
                                  tp.k.extra.get("event_ticker") or tp.k.id, bids[0][0]))
    return out


def open_position(sig: Signal, contracts: int, fill_price: float, mode: str, tp, conv: dict, arb: dict) -> dict:
    gap = sig.fair - fill_price
    target = round(fill_price + max(0.01, gap * conv.get("take_profit_frac", 0.7)), 4)
    entry_fee = fee(sig.venue, contracts, fill_price, arb)
    return {
        "id": uuid.uuid4().hex[:10], "strategy": "quick", "mode": mode, "status": "open", "edge": round(sig.net_edge, 4),
        "opened_at": now_utc().isoformat(), "venue": sig.venue, "market_id": sig.market_id,
        "side": sig.side, "contracts": contracts, "entry": round(fill_price, 4),
        # stop measured from what it could be sold for at entry, not the (higher) buying price
        "target": target, "stop": round(max(0.01, min(fill_price, sig.bid or fill_price) - conv.get("stop_loss", 0.05)), 4),
        "fair_at_entry": round(sig.fair, 4), "cost": round(contracts * fill_price, 4), "fees": round(entry_fee, 4),
        "expected_profit": round(contracts * (target - fill_price) - entry_fee - fee(sig.venue, contracts, target, arb), 4),
        "pm_id": sig.pm_id, "k_id": sig.k_id, "k_event": sig.event,
        "pm_text": tp.pm.text, "k_text": tp.k.text, "pm_url": tp.pm.url, "k_url": tp.k.url,
        "pm_side": sig.side if sig.venue == "polymarket_us" else "-",
        "k_side": sig.side if sig.venue == "kalshi" else "-",
        "pm_avg": round(fill_price, 4) if sig.venue == "polymarket_us" else 0,
        "k_avg": round(fill_price, 4) if sig.venue == "kalshi" else 0,
        "feat": {**(sig.feat or {}), "spread": round(sig.ask - sig.bid, 3) if sig.bid else None},
    }


def exit_reason(pos: dict, bid: float | None, conv: dict, now: datetime | None = None) -> str | None:
    now = now or now_utc()
    if bid is not None and bid >= pos["target"]:
        return "took profit"
    if bid is not None and bid <= pos["stop"]:
        return "stop-loss"
    if pos.get("exit_by") and now >= datetime.fromisoformat(pos["exit_by"]):
        return "sold before the event"
    held = now - datetime.fromisoformat(pos["opened_at"])
    if held > timedelta(hours=conv.get("max_hold_hours", 72)):
        return "time limit"
    return None


def close_position(pos: dict, exit_price: float, sold: float, reason: str, arb: dict) -> dict:
    exit_fee = fee(pos["venue"], sold, exit_price, arb)
    share = sold / pos["contracts"] if pos["contracts"] else 1.0
    pnl = sold * exit_price - exit_fee - (pos["cost"] + pos["fees"]) * share
    pos.update(status="closed", closed_at=now_utc().isoformat(), exit_price=round(exit_price, 4),
               close_reason=reason, realized_pnl=round(pnl, 4))
    return pos


def track_record(positions: list[dict], mode: str, since: str = "", strategy: str = "quick") -> dict:
    done = [p for p in positions if p.get("strategy") == strategy and p["mode"] == mode
            and p["status"] in ("closed", "settled") and str(p.get("closed_at") or p.get("settled_at") or "") >= since]
    wins = sum(1 for p in done if p.get("realized_pnl", 0) > 0)
    vals = [p.get("realized_pnl", 0.0) for p in done]
    n = len(vals)
    if n >= 2:
        mean = sum(vals) / n
        sd = (sum((v - mean) ** 2 for v in vals) / (n - 1)) ** 0.5
        t = mean / (sd / n ** 0.5) if sd > 0 else (99.0 if mean > 0 else 0.0)
    else:
        t = 0.0
    return {"trades": n, "wins": wins, "win_rate": wins / n if n else 0.0, "t_stat": round(t, 2),
            "pnl": round(sum(p.get("realized_pnl", 0) for p in done), 4),
            "last": [p.get("realized_pnl", 0) for p in sorted(done, key=lambda p: p.get("closed_at") or "")][-20:]}


def proven(positions: list[dict], conv: dict, since: str = "", strategy: str = "quick") -> bool:
    """Practice record good enough to risk real money?"""
    r = track_record(positions, "paper", since, strategy)
    return (r["trades"] >= conv.get("promote_after_trades", 100) and r["pnl"] > 0
            and r["win_rate"] >= conv.get("promote_min_win_rate", 0.55)
            # profit per trade clearly above zero, not luck (one-sided ~95% confidence)
            and r["t_stat"] >= conv.get("promote_min_confidence", 1.65))


def progress(positions: list[dict], conv: dict, since: str = "", strategy: str = "quick") -> dict:
    """How close a strategy is to earning real money (for the app)."""
    r = track_record(positions, "paper", since, strategy)
    return {"trades": r["trades"], "need_trades": conv.get("promote_after_trades", 100), "pnl": r["pnl"],
            "win_rate": round(r["win_rate"], 3), "need_win_rate": conv.get("promote_min_win_rate", 0.55),
            "confidence": r["t_stat"], "need_confidence": conv.get("promote_min_confidence", 1.65),
            "proven": proven(positions, conv, since, strategy)}
