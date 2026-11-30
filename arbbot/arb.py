"""Arbitrage math.

For two markets on the same event, buying YES on one venue and NO on the other
pays exactly $1 per contract at resolution whatever happens. If the combined
cost plus fees is below $1, the difference is locked-in profit (assuming both
venues resolve the same way — that is the real risk, see pairs.yaml).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from .models import Book, Ladder


def kalshi_fee(contracts: float, price: float, rate: float = 0.07) -> float:
    """Kalshi taker fee: ceil(rate * C * P * (1 - P)) to the next cent."""
    if contracts <= 0:
        return 0.0
    return math.ceil(round(rate * contracts * price * (1 - price) * 100, 6)) / 100


def effective_pm_us_rate(arb: dict, today: str | None = None) -> float:
    """Polymarket US API taker fee after its taker-rebate program (70% back through 2026-12-31).
    The rebate is paid weekly, so this is the true cost; it switches off after `rebate_until`."""
    from datetime import date
    rate = arb.get("polymarket_us_fee_rate", 0.0695)
    until = str(arb.get("polymarket_us_rebate_until") or "")
    today = today or date.today().isoformat()
    if until and today <= until:
        rate *= 1 - float(arb.get("polymarket_us_taker_rebate", 0.0))
    return rate


def with_effective_fees(arb: dict) -> dict:
    """Copy of the arb settings with the Polymarket US fee replaced by today's effective rate."""
    return dict(arb, polymarket_us_fee_rate=effective_pm_us_rate(arb))


def polymarket_fee(contracts: float, price: float, bps: float = 0.0, rate: float = 0.0) -> float:
    """International Polymarket: flat bps of notional (usually 0).
    Polymarket US: rate * C * P * (1-P) (API taker coefficient 0.0695), rounded up to the cent."""
    if contracts <= 0:
        return 0.0
    quad = math.ceil(round(rate * contracts * price * (1 - price) * 100, 6)) / 100 if rate else 0.0
    return contracts * price * bps / 10_000 + quad


@dataclass
class Opportunity:
    pm_id: str
    k_id: str
    pm_side: str            # "yes" | "no"  (side bought on Polymarket)
    k_side: str             # "yes" | "no"  (side bought on Kalshi)
    contracts: int
    pm_avg: float
    k_avg: float
    pm_limit: float         # worst price touched (use as FOK limit)
    k_limit: float
    cost: float
    fees: float
    profit: float
    edge: float             # profit per contract
    roi: float
    approved: bool = False
    match_prob: float = 1.0
    suspect: bool = False   # edge implausibly large -> likely a mismatched pair; never auto-traded
    auto: bool = False      # auto-verified by autopilot (not hand-approved)
    days: float | None = None  # days until the later market closes (money locked until then)
    event: str = ""         # Kalshi event, for concentration limits
    pm_text: str = ""
    k_text: str = ""

    def to_dict(self) -> dict:
        return {k: (round(v, 4) if isinstance(v, float) else v) for k, v in asdict(self).items()}


def walk_books(pm_asks: Ladder, k_asks: Ladder, *, min_edge: float, k_fee_rate: float,
               pm_fee_bps: float, max_contracts: int, max_usd: float, pm_fee_rate: float = 0.0) -> dict | None:
    """Greedily take liquidity from both ask ladders while each extra contract
    still clears `min_edge` after fees. Returns fill summary or None."""
    pm = [(p, math.floor(q)) for p, q in pm_asks if q >= 1 and 0 < p < 1]
    k = [(p, math.floor(q)) for p, q in k_asks if q >= 1 and 0 < p < 1]
    if not pm or not k:
        return None
    i = j = 0
    ra, rb = pm[0][1], k[0][1]
    filled = 0
    pm_cost = k_cost = est_fees = 0.0
    k_fills: list[tuple[float, int]] = []
    pm_fills: list[tuple[float, int]] = []
    pm_limit = k_limit = 0.0
    while i < len(pm) and j < len(k) and filled < max_contracts:
        pa, pb = pm[i][0], k[j][0]
        pm_unit_fee = pa * pm_fee_bps / 10_000 + pm_fee_rate * pa * (1 - pa)
        marginal = 1 - pa - pb - k_fee_rate * pb * (1 - pb) - pm_unit_fee
        if marginal < min_edge:
            break
        q = min(ra, rb, max_contracts - filled)
        # budget includes fees (+1c per Kalshi fill for fee rounding)
        unit = pa + pb + k_fee_rate * pb * (1 - pb) + pm_unit_fee
        room = max_usd - pm_cost - k_cost - est_fees - 0.01 * (len(k_fills) + 1)
        q = min(q, math.floor(room / unit))
        if q <= 0:
            break
        filled += q
        pm_cost += q * pa
        k_cost += q * pb
        k_fills.append((pb, q))
        pm_fills.append((pa, q))
        est_fees += q * (unit - pa - pb)
        pm_limit, k_limit = pa, pb
        ra -= q
        rb -= q
        if ra <= 0:
            i += 1
            ra = pm[i][1] if i < len(pm) else 0
        if rb <= 0:
            j += 1
            rb = k[j][1] if j < len(k) else 0
    if filled <= 0:
        return None
    fees = (sum(kalshi_fee(q, p, k_fee_rate) for p, q in k_fills)
            + sum(polymarket_fee(q, p, pm_fee_bps, pm_fee_rate) for p, q in pm_fills))
    cost = pm_cost + k_cost
    profit = filled - cost - fees
    return {"contracts": filled, "pm_avg": pm_cost / filled, "k_avg": k_cost / filled,
            "pm_limit": pm_limit, "k_limit": k_limit, "cost": cost, "fees": fees,
            "profit": profit, "edge": profit / filled, "roi": profit / cost if cost else 0.0}


def find_opportunities(pm_id: str, k_id: str, pm_book: Book, k_book: Book, *, invert: bool,
                       min_edge: float, k_fee_rate: float, pm_fee_bps: float,
                       max_contracts: int, max_usd: float, pm_fee_rate: float = 0.0) -> list[Opportunity]:
    """Check both directions. If invert, Polymarket YES corresponds to Kalshi NO."""
    combos = [("yes", "yes" if invert else "no"), ("no", "no" if invert else "yes")]
    out = []
    for pm_side, k_side in combos:
        pm_asks = pm_book.yes_asks if pm_side == "yes" else pm_book.no_asks
        k_asks = k_book.yes_asks if k_side == "yes" else k_book.no_asks
        r = walk_books(pm_asks, k_asks, min_edge=min_edge, k_fee_rate=k_fee_rate,
                       pm_fee_bps=pm_fee_bps, max_contracts=max_contracts, max_usd=max_usd,
                       pm_fee_rate=pm_fee_rate)
        if r and r["edge"] >= min_edge:
            out.append(Opportunity(pm_id=pm_id, k_id=k_id, pm_side=pm_side, k_side=k_side, **r))
    return out
