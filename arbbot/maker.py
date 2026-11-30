"""Market making with an instant hedge ("maker" strategy).

Instead of paying to take prices, the bot posts its own buy offer on one exchange, priced so that
if someone sells to it, buying the opposite side on the other exchange right away locks in a profit:

    offer price p  +  other exchange's ask q for the opposite side  +  fees  <=  $1 - min_edge

Posting (maker) is free on Polymarket US and cheap on Kalshi, and the bot earns the spread instead
of paying it, which is how most cross-exchange traders actually make money.
Safety: offers are post-only (never take liquidity), small, and expire by themselves after
`ttl_seconds`; if the hedge can't be bought at a profitable price, the bot sells back what it just
bought (small loss) rather than holding an unhedged bet; if even that fails, it stops trading.
"""
from __future__ import annotations

import math
import uuid

from .arb import kalshi_fee, polymarket_fee
from .models import Book, now_utc


def opposite(side: str) -> str:
    return "no" if side == "yes" else "yes"


def taker_fee(venue: str, n: float, price: float, arb: dict) -> float:
    if venue == "kalshi":
        return kalshi_fee(n, price, arb.get("kalshi_fee_rate", 0.07))
    return polymarket_fee(n, price, rate=arb.get("polymarket_us_fee_rate", 0.0695))


def maker_fee(venue: str, n: float, price: float, mk: dict) -> float:
    if venue == "kalshi":  # some Kalshi series charge makers; assume they all do, to be safe
        return kalshi_fee(n, price, mk.get("kalshi_maker_fee_rate", 0.0175))
    return 0.0  # Polymarket US makers pay nothing (and may earn a rebate)


def _floor_tick(x: float, tick: float) -> float:
    return math.floor(round(x / tick, 6)) * tick


def plan_quote(tp, pm_book: Book, k_book: Book, mk: dict, arb: dict) -> dict | None:
    """Best offer to post for this pair (on either exchange, either side), or None."""
    best = None
    for venue, book, hedge_venue, hedge_book, tick in (
        ("polymarket_us", pm_book, "kalshi", k_book, tp.pm.extra.get("tick_size", 0.01)),
        ("kalshi", k_book, "polymarket_us", pm_book, 0.01),
    ):
        tick = max(tick, 0.01) if venue == "kalshi" else max(tick, 0.001)
        for side in ("yes", "no"):
            # the hedge is the opposite outcome on the other exchange (inverted pairs flip it back)
            hedge_side = opposite(side) if not tp.invert else side
            h_asks = hedge_book.yes_asks if hedge_side == "yes" else hedge_book.no_asks
            bids = book.yes_bids if side == "yes" else book.no_bids
            asks = book.yes_asks if side == "yes" else book.no_asks
            if not h_asks or not bids or not asks:
                continue
            q, q_depth = h_asks[0]
            b, a = bids[0][0], asks[0][0]
            # highest price we can pay and still lock in min_edge after both fees (per contract)
            ceiling = 1 - q - taker_fee(hedge_venue, 1, q, {**arb, "kalshi_fee_rate": arb.get("kalshi_fee_rate", 0.07)}) \
                - mk.get("min_edge", 0.02)
            ceiling -= maker_fee(venue, 1, max(min(ceiling, 0.99), 0.01), mk)
            p = min(_floor_tick(ceiling, tick), round(b + tick, 4))  # join or improve the best bid
            if p < b - 1e-9 or p >= a - 1e-9 or not (0.02 <= p <= 0.98):
                continue  # can't be at the top of the book without crossing or losing the edge
            size = int(min(q_depth, mk.get("max_usd_per_quote", 10) / p))
            if size < 1:
                continue
            edge = 1 - p - q - (taker_fee(hedge_venue, size, q, arb) + maker_fee(venue, size, p, mk)) / size
            if edge < mk.get("min_edge", 0.02) - 1e-9:
                continue
            cand = {"venue": venue, "market_id": tp.pm.id if venue == "polymarket_us" else tp.k.id,
                    "side": side, "price": round(p, 4), "size": size, "edge": round(edge, 4),
                    "hedge_venue": hedge_venue, "hedge_market": tp.k.id if venue == "polymarket_us" else tp.pm.id,
                    "hedge_side": hedge_side, "hedge_ref": q, "pm_id": tp.pm.id, "k_id": tp.k.id,
                    "k_event": tp.k.extra.get("event_ticker") or tp.k.id,
                    "pm_text": tp.pm.text, "k_text": tp.k.text, "pm_url": tp.pm.url, "k_url": tp.k.url}
            if best is None or cand["edge"] * cand["size"] > best["edge"] * best["size"]:
                best = cand
    return best


def new_quote(plan: dict, mode: str, order_id: str | None = None) -> dict:
    return dict(plan, id=uuid.uuid4().hex[:10], mode=mode, filled=0.0, hedged=0.0,
                order_id=order_id, placed_at=now_utc().isoformat())


def hedge_limit(quote: dict, n: float, arb: dict, mk: dict) -> float:
    """Most we can pay per contract for the hedge and still break even on this fill."""
    p = quote["price"]
    lim = 1 - p - maker_fee(quote["venue"], n, p, mk) / max(n, 1)
    # leave room for the hedge's own taker fee (evaluate at the limit itself, conservative)
    return lim - taker_fee(quote["hedge_venue"], n, max(min(lim, 0.99), 0.01), arb) / max(n, 1)


def position_from_fill(quote: dict, n: float, hedge_price: float, mode: str, arb: dict, mk: dict) -> dict:
    """A filled + hedged offer is a locked-in arbitrage position (settles like one)."""
    p = quote["price"]
    fees = maker_fee(quote["venue"], n, p, mk) + taker_fee(quote["hedge_venue"], n, hedge_price, arb)
    cost = n * (p + hedge_price)
    on_pm = quote["venue"] == "polymarket_us"
    return {
        "id": uuid.uuid4().hex[:10], "strategy": "maker", "mode": mode, "status": "open",
        "opened_at": now_utc().isoformat(), "pm_id": quote["pm_id"], "k_id": quote["k_id"],
        "pm_side": quote["side"] if on_pm else quote["hedge_side"],
        "k_side": quote["hedge_side"] if on_pm else quote["side"],
        "pm_avg": round(p if on_pm else hedge_price, 4), "k_avg": round(hedge_price if on_pm else p, 4),
        "contracts": n, "cost": round(cost, 4), "fees": round(fees, 4),
        "expected_profit": round(n - cost - fees, 4), "k_event": quote["k_event"],
        "pm_text": quote["pm_text"], "k_text": quote["k_text"], "pm_url": quote["pm_url"], "k_url": quote["k_url"],
        "approved_pair": False, "auto": True, "notes": [f"offer filled on {quote['venue']}, hedged on {quote['hedge_venue']}"],
    }
