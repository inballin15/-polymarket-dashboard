from datetime import datetime, timedelta, timezone

import pytest

from arbbot import maker
from arbbot.bot import Bot, TradablePair
from arbbot.config import Config
from arbbot.models import Book, Market
from arbbot.state import default_state

ARB = {"kalshi_fee_rate": 0.07, "polymarket_us_fee_rate": 0.0695, "max_edge": 0.15}
MK = {"enabled": True, "live": "auto", "practice_fills": 2, "max_unwind_share": 0.3, "min_edge": 0.02,
      "max_usd_per_quote": 10, "max_quotes": 4, "max_open_quote_usd": 40, "ttl_seconds": 180,
      "kalshi_maker_fee_rate": 0.0175}
SOON = datetime.now(timezone.utc) + timedelta(days=20)


def book(yes_bid, yes_ask, depth=500):
    return Book(yes_asks=[(yes_ask, depth)], no_asks=[(round(1 - yes_bid, 4), depth)],
                yes_bids=[(yes_bid, depth)], no_bids=[(round(1 - yes_ask, 4), depth)])


def tp():
    pm = Market("polymarket_us", "pm-1", "Will X?", SOON, "u", extra={"min_size": 1, "tick_size": 0.01})
    k = Market("kalshi", "K-1", "Will X?", SOON, "u", extra={"event_ticker": "K"})
    return TradablePair(pm, k, False, False, 0.99, auto=True)


def test_quote_priced_to_lock_profit_after_fees():
    # PM YES 0.40/0.46 (wide spread). Kalshi NO ask 0.52 -> buying PM YES at <= ~0.44 locks >= 2c
    plan = maker.plan_quote(tp(), book(0.40, 0.46), book(0.48, 0.50), MK, ARB)
    assert plan and plan["venue"] == "polymarket_us" and plan["side"] == "yes"
    assert plan["price"] == pytest.approx(0.41)            # improves the best bid by one tick
    q = plan["hedge_ref"]
    profit = 1 - plan["price"] - q - maker.taker_fee("kalshi", 1, q, ARB)
    assert profit >= 0.02 and plan["edge"] >= 0.02


def test_no_quote_when_markets_agree():
    assert maker.plan_quote(tp(), book(0.50, 0.51), book(0.50, 0.51), MK, ARB) is None


class PM:
    venue, can_trade, bal = "polymarket_us", True, 1000.0

    def __init__(self, m, b): self.m, self.book, self.posted, self.cancelled, self.bought, self.sold = m, b, [], [], [], []
    def list_markets(self, n): return [self.m]
    def orderbook(self, m): return self.book
    def resolution(self, s): return None
    def balance(self): return self.bal
    def place_resting(self, m, side, price, size, ttl): self.posted.append((side, price, size)); return {"order_id": f"o{len(self.posted)}", "filled": 0}
    def order_filled(self, oid): return self.fill, self.fill < 10   # resting until fully filled
    def cancel(self, oid, slug): self.cancelled.append(oid)
    def buy(self, m, side, price, size): self.bought.append((side, price, size)); return {"filled": size, "avg_price": price}
    def sell(self, m, side, price, size): self.sold.append((side, price, size)); return {"filled": size, "avg_price": price}
    fill = 0.0


class K:
    can_trade, bal = True, 1000.0

    def __init__(self, m, b): self.m, self.book, self.orders = m, b, []
    def list_markets(self, n): return [self.m]
    def orderbook(self, t): return self.book
    def resolution(self, t): return None
    def balance(self): return self.bal
    def place_order(self, ticker, side, action, count, price, time_in_force="fill_or_kill"):
        self.orders.append((side, action, count, price)); return {"fill_count": f"{count:.2f}"}
    @staticmethod
    def filled_count(o): return float(o["fill_count"])


def make(mode="live", positions=None, mk=None):
    t = tp()
    raw = {"mode": mode, "scan": {"min_similarity": 0.0, "min_match_prob": 0.0},
           "arb": dict(ARB, min_edge=0.5, min_profit_usd=0.5),     # isolate from arbitrage
           "quick": {"enabled": False}, "maker": dict(MK, **(mk or {})), "autopilot": {"enabled": False},
           "risk": {"max_usd_per_trade": 50, "max_usd_per_day": 1000, "max_open_exposure": 1000,
                    "max_usd_per_pair": 100, "max_usd_per_event": 1000, "max_weekly_loss": 1000}}
    pm, k = PM(t.pm, book(0.40, 0.46)), K(t.k, book(0.48, 0.50))
    bot = Bot(Config(raw=raw, pairs=[]), pm, k, state=default_state(1000), persist=False)
    bot.refresh_markets = lambda run: (setattr(bot, "pairs", [t]), setattr(bot, "pm_by", {t.pm.id: t.pm}),
                                       setattr(bot, "markets_refreshed_at", 1e18))
    if positions:
        bot.state["positions"] = positions
    return bot, pm, k


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("BOT_HALT", raising=False)
    monkeypatch.delenv("LIVE_TRADING", raising=False)


def test_practice_offer_fills_and_hedges_into_locked_profit():
    bot, pm, k = make()
    bot.cycle()
    assert len(bot.state["quotes"]) == 1 and bot.state["quotes"][0]["mode"] == "paper" and not pm.posted
    pm.book = book(0.38, 0.41)               # someone sells down to our 41c offer
    bot.cycle()
    pos = [p for p in bot.state["positions"] if p.get("strategy") == "maker"]
    assert len(pos) == 1 and pos[0]["status"] == "open"
    assert pos[0]["pm_side"] == "yes" and pos[0]["k_side"] == "no"
    assert pos[0]["expected_profit"] >= 0.02 * pos[0]["contracts"] - 0.01
    assert not k.orders                       # practice: no real orders


def test_hedge_gone_means_sell_back_small_loss():
    bot, pm, k = make()
    bot.cycle()
    pm.book = book(0.39, 0.41)
    k.book = book(0.40, 0.42)                 # Kalshi NO now 0.60: hedge no longer profitable
    bot.cycle()
    pos = [p for p in bot.state["positions"] if p.get("strategy") == "maker"][0]
    assert pos["close_reason"] == "hedge failed: sold back" and pos["status"] == "closed"
    assert -1.0 < pos["realized_pnl"] < 0     # sold one tick lower: a small, bounded loss


def _fills(n):
    t = datetime.now(timezone.utc).isoformat()
    return [{"strategy": "maker", "mode": "paper", "status": "open", "opened_at": t, "cost": 1, "fees": 0,
             "expected_profit": 0.1, "pm_id": "z", "k_id": "z", "id": str(i)} for i in range(n)]


def test_real_offers_only_after_practice_and_cancelled_when_paused(monkeypatch):
    bot, pm, k = make(positions=_fills(1))
    bot.cycle()
    assert not pm.posted                      # 1 practice fill < 2 needed
    bot, pm, k = make(positions=_fills(2))
    bot.cycle()
    assert pm.posted and bot.state["quotes"][0]["mode"] == "live"
    monkeypatch.setenv("BOT_HALT", "1")
    bot.cycle()
    assert pm.cancelled and bot.state["quotes"] == []


def test_live_fill_is_hedged_with_real_order():
    bot, pm, k = make(positions=_fills(2))
    bot.cycle()
    pm.fill = 10.0                            # exchange reports our offer filled
    bot.cycle()
    assert k.orders and k.orders[0][:2] == ("no", "buy")
    live = [p for p in bot.state["positions"] if p.get("strategy") == "maker" and p["mode"] == "live"]
    assert live and live[0]["expected_profit"] > 0


def test_offer_moves_when_prices_move_and_loop_end_cancels():
    bot, pm, k = make(positions=_fills(2))
    bot.cycle()
    first = pm.posted[-1]
    pm.book = book(0.42, 0.47)                # best bid moved up -> reprice
    bot.cycle()
    assert pm.cancelled and pm.posted[-1] != first
    bot.cancel_all_quotes()
    assert bot.state["quotes"] == [] and len(pm.cancelled) >= 2
