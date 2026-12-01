"""Order execution: paper simulation and live two-leg execution with leg-risk handling."""
from __future__ import annotations

import logging
import uuid

from .arb import Opportunity
from .models import Market, now_utc

log = logging.getLogger("arbbot")


def _position(opp: Opportunity, mode: str, pm: Market, k: Market) -> dict:
    return {
        "id": uuid.uuid4().hex[:10], "mode": mode, "status": "open", "pm_venue": pm.venue,
        "opened_at": now_utc().isoformat(),
        "pm_id": opp.pm_id, "pm_side": opp.pm_side, "pm_text": pm.text, "pm_url": pm.url,
        "k_id": opp.k_id, "k_side": opp.k_side, "k_text": k.text, "k_url": k.url,
        "contracts": opp.contracts, "pm_avg": round(opp.pm_avg, 4), "k_avg": round(opp.k_avg, 4),
        "cost": round(opp.cost, 4), "fees": round(opp.fees, 4),
        "expected_profit": round(opp.profit, 4), "approved_pair": opp.approved, "auto": opp.auto,
        "k_event": k.extra.get("event_ticker") or opp.event,
        "match_prob": round(opp.match_prob, 3), "notes": [],
    }


class PaperExecutor:
    mode = "paper"

    def __init__(self, state: dict):
        self.state = state

    def execute(self, opp: Opportunity, pm: Market, k: Market) -> dict | None:
        total = opp.cost + opp.fees
        if self.state["paper"]["cash"] < total and not self.state.get("practice_unlimited", True):
            log.info("paper: not enough cash for %s", opp.pm_id)
            return None
        self.state["paper"]["cash"] -= total
        return _position(opp, "paper", pm, k)


class LiveExecutor:
    """Leg 1 = Kalshi FOK. Leg 2 = Polymarket FOK. If leg 2 fails, retry once at the
    worst price that still breaks even; if that fails, try to unwind leg 1; if the
    unwind fails too, record an UNHEDGED position and halt the bot for human review."""
    mode = "live"

    def __init__(self, state: dict, pm_client, k_client):
        self.state = state
        self.pm = pm_client
        self.k = k_client

    def execute(self, opp: Opportunity, pm: Market, k: Market) -> dict | None:
        # ---- leg 1: Kalshi ----
        try:
            order = self.k.place_order(opp.k_id, side=opp.k_side, action="buy",
                                       count=opp.contracts, price=opp.k_limit)
        except Exception as e:
            log.warning("kalshi leg failed: %s", e)
            return None
        filled = self.k.filled_count(order)
        if filled <= 0:
            log.info("kalshi FOK not filled for %s", opp.k_id)
            return None
        if filled < opp.contracts:  # shouldn't happen with FOK, but be safe
            opp.contracts = filled

        # ---- leg 2: Polymarket ----
        breakeven = round(1 - opp.k_limit - 0.005, 3)
        notes = []
        for attempt, price in enumerate([opp.pm_limit, min(breakeven, opp.pm_limit + 0.02)]):
            if price <= 0 or (attempt == 1 and price <= opp.pm_limit):
                continue
            try:
                res = self.pm.buy(pm, opp.pm_side, price, filled)
                if res["filled"] >= filled:
                    pos = _position(opp, "live", pm, k)
                    avg = res.get("avg_price") or price
                    if attempt == 1 or abs(avg - opp.pm_avg) > 1e-9:
                        pos["pm_avg"] = round(avg, 4)
                        pos["expected_profit"] = round(filled * (1 - avg - opp.k_avg) - opp.fees, 4)
                    if attempt == 1:
                        notes.append("leg 2 filled on retry at worse price")
                    pos["notes"] = notes
                    return pos
                notes.append(f"pm attempt {attempt + 1} not filled: {res['raw']}")
            except Exception as e:
                notes.append(f"pm attempt {attempt + 1} error: {e}")

        # ---- unwind leg 1 ----
        log.error("Polymarket leg failed; unwinding Kalshi leg. %s", notes)
        try:
            book = self.k.orderbook(opp.k_id)
            bids = book.yes_bids if opp.k_side == "yes" else book.no_bids
            if bids:
                order = self.k.place_order(opp.k_id, side=opp.k_side, action="sell", count=filled,
                                           price=bids[0][0], time_in_force="immediate_or_cancel")
                sold = self.k.filled_count(order)
                if sold >= filled:
                    log.warning("unwound kalshi leg, loss approx %.2f", filled * (opp.k_avg - bids[0][0]))
                    return None
                notes.append(f"unwind partial: sold {sold}/{filled}")
        except Exception as e:
            notes.append(f"unwind error: {e}")

        pos = _position(opp, "live", pm, k)
        pos["status"] = "unhedged"
        pos["notes"] = notes
        self.state["halted"] = True
        self.state["halted_at"] = now_utc().isoformat()
        self.state["halt_reason"] = f"UNHEDGED Kalshi position {opp.k_id} x{filled}. Fix manually, then set halted=false."
        return pos
