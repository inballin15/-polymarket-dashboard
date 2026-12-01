from datetime import datetime, timedelta, timezone

import pytest

from arbbot import convergence as quick
from arbbot.bot import Bot, TradablePair
from arbbot.config import Config
from arbbot.models import Book, Market
from arbbot.state import default_state

ARB = {"kalshi_fee_rate": 0.07, "polymarket_us_fee_rate": 0.0695, "max_edge": 0.15}
Q = {"enabled": True, "min_edge": 0.03, "max_reference_spread": 0.04, "take_profit_frac": 0.7,
     "stop_loss": 0.05, "max_hold_hours": 72, "max_usd_per_trade": 10, "max_open_exposure": 100,
     "min_profit_usd": 0.2, "promote_after_trades": 25, "promote_min_win_rate": 0.55, "demote_after_trades": 10}
SOON = datetime.now(timezone.utc) + timedelta(days=20)


def tp(invert=False):
    pm = Market("polymarket_us", "pm-1", "Will X happen?", SOON, "u", extra={"min_size": 1})
    k = Market("kalshi", "K-1", "Will X happen?", SOON, "u", extra={"event_ticker": "K"})
    return TradablePair(pm, k, invert, False, 0.99, auto=True)


def kbook(yes_bid, yes_ask, depth=500):   # Kalshi-style book from YES bid/ask
    return Book(yes_asks=[(yes_ask, depth)], no_asks=[(round(1 - yes_bid, 4), depth)],
                yes_bids=[(yes_bid, depth)], no_bids=[(round(1 - yes_ask, 4), depth)])


def test_signal_when_one_exchange_is_cheap():
    pm_book = kbook(0.40, 0.42)           # Polymarket sells YES at 42c ...
    k_book = kbook(0.51, 0.53)            # ... while Kalshi values it at 52c
    sigs = quick.find_signals(tp(), pm_book, k_book, Q, ARB)
    # the same mispricing shows up from both sides: PM YES is cheap, and so is Kalshi NO
    assert sorted((s.venue, s.side) for s in sigs) == [("kalshi", "no"), ("polymarket_us", "yes")]
    s = [x for x in sigs if x.venue == "polymarket_us"][0]
    assert s.fair == pytest.approx(0.52) and s.net_edge > 0.03


def test_no_signal_when_close_wide_reference_or_too_big():
    assert quick.find_signals(tp(), kbook(0.50, 0.52), kbook(0.51, 0.53), Q, ARB) == []   # gap too small
    assert quick.find_signals(tp(), kbook(0.40, 0.42), kbook(0.45, 0.60), Q, ARB) == []   # reference spread wide
    assert quick.find_signals(tp(), kbook(0.20, 0.22), kbook(0.51, 0.53), Q, ARB) == []   # 30c gap = suspect


def test_inverted_pair_compares_matching_sides():
    # PM YES == Kalshi NO. Kalshi NO mid = 1 - 0.47 = 0.53, PM YES ask 0.42 -> cheap PM YES
    sigs = quick.find_signals(tp(invert=True), kbook(0.40, 0.42), kbook(0.46, 0.48), Q, ARB)
    assert ("polymarket_us", "yes") in [(s.venue, s.side) for s in sigs]


def test_exit_rules():
    now = datetime.now(timezone.utc)
    p = {"opened_at": now.isoformat(), "target": 0.49, "stop": 0.37}
    assert quick.exit_reason(p, 0.50, Q) == "took profit"
    assert quick.exit_reason(p, 0.36, Q) == "stop-loss"
    assert quick.exit_reason(p, 0.45, Q) is None
    p["opened_at"] = (now - timedelta(hours=80)).isoformat()
    assert quick.exit_reason(p, 0.45, Q) == "time limit"


class PM:
    venue, can_trade, bal = "polymarket_us", True, 1000.0

    def __init__(self, m, book): self.m, self.book, self.sold, self.bought = m, book, [], []
    def list_markets(self, n): return [self.m]
    def orderbook(self, m): return self.book
    def resolution(self, s): return None
    def balance(self): return self.bal
    def buy(self, m, side, price, size): self.bought.append((side, price, size)); return {"filled": size, "avg_price": price}
    def sell(self, m, side, price, size): self.sold.append((side, price, size)); return {"filled": size, "avg_price": price}


class K:
    can_trade, bal = True, 1000.0

    def __init__(self, m, book): self.m, self.book, self.orders = m, book, []
    def list_markets(self, n): return [self.m]
    def orderbook(self, t): return self.book
    def resolution(self, t): return None
    def balance(self): return self.bal
    def place_order(self, ticker, side, action, count, price, time_in_force="fill_or_kill"):
        self.orders.append((ticker, side, action, count, price)); return {"fill_count": f"{count:.2f}"}
    @staticmethod
    def filled_count(o): return float(o["fill_count"])


def make_bot(mode="live", pm_book=None, k_book=None, positions=None):
    t = tp()
    raw = {"mode": mode, "scan": {"min_similarity": 0.0, "min_match_prob": 0.0},
           "arb": dict(ARB, min_edge=0.5, min_profit_usd=0.5), "quick": dict(Q),
           "autopilot": {"enabled": False},
           "risk": {"max_usd_per_trade": 50, "max_usd_per_day": 1000, "max_open_exposure": 1000,
                    "max_usd_per_pair": 100, "max_usd_per_event": 1000, "max_weekly_loss": 1000}}
    pm, k = PM(t.pm, pm_book or kbook(0.40, 0.42)), K(t.k, k_book or kbook(0.51, 0.53))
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


def test_practice_first_then_take_profit():
    bot, pm, k = make_bot()
    bot.cycle()
    q = [p for p in bot.state["positions"] if p.get("strategy") == "quick"]
    assert len(q) == 1 and q[0]["mode"] == "paper" and not pm.bought     # one per pair; unproven -> pretend money
    assert q[0]["cost"] + q[0]["fees"] <= 10.01
    pm.book = kbook(0.50, 0.51)                                          # price recovers toward 52c
    bot.cycle()
    assert q[0]["status"] == "closed" and q[0]["close_reason"] == "took profit" and q[0]["realized_pnl"] > 0
    assert bot.state["stats"]["quick_pnl"] > 0


def test_stop_loss_limits_damage():
    bot, pm, k = make_bot()
    bot.cycle()
    pm.book = kbook(0.30, 0.32)                                          # price keeps falling
    bot.cycle()
    q = [p for p in bot.state["positions"] if p.get("strategy") == "quick"][0]
    assert q["close_reason"] == "stop-loss" and q["realized_pnl"] < 0
    assert -10.5 < q["realized_pnl"] < 0          # a gap down can skip past the stop; never more than the trade size


def _history(n, pnl, mode="paper"):
    t = datetime.now(timezone.utc).isoformat()
    return [{"strategy": "quick", "mode": mode, "status": "closed", "realized_pnl": pnl, "closed_at": t,
             "cost": 1, "fees": 0, "pm_id": "x", "k_id": "y", "id": str(i)} for i in range(n)]


def test_goes_live_only_after_proving_itself():
    bot, pm, k = make_bot(positions=_history(24, 0.3))
    bot.cycle()
    assert not pm.bought and not k.orders                               # 24 trades: not proven yet
    bot, pm, k = make_bot(positions=_history(25, 0.3))
    bot.cycle()
    assert (pm.bought or k.orders) and bot.state["quick"]["live"] is True   # proven -> real order


def test_drops_back_to_practice_after_live_losses():
    bot, pm, k = make_bot(positions=_history(25, 0.3) + _history(10, -0.5, mode="live"))
    bot.cycle()
    assert not pm.bought and not k.orders and bot.state["quick"]["live"] is False and bot.state["quick"]["since"]


def test_practice_mode_never_sends_real_orders():
    bot, pm, k = make_bot(mode="paper", positions=_history(40, 0.5))
    bot.cycle()
    assert not pm.bought and not k.orders


def test_paused_still_exits_but_no_new_trades(monkeypatch):
    bot, pm, k = make_bot()
    bot.cycle()
    monkeypatch.setenv("BOT_HALT", "1")
    pm.book = kbook(0.50, 0.51)
    bot.cycle()
    q = [p for p in bot.state["positions"] if p.get("strategy") == "quick"]
    assert q[0]["status"] == "closed" and len(q) == 1


def _mixed(wins, win_pnl, losses, loss_pnl):
    t = datetime.now(timezone.utc).isoformat()
    vals = [win_pnl] * wins + [loss_pnl] * losses
    return [{"strategy": "quick", "mode": "paper", "status": "closed", "realized_pnl": v, "closed_at": t,
             "cost": 1, "fees": 0, "pm_id": "x", "k_id": "y", "id": str(i)} for i, v in enumerate(vals)]


GATE = {"promote_after_trades": 100, "promote_min_win_rate": 0.5, "promote_min_confidence": 1.65}


def test_lucky_streak_is_not_proof():
    # 120 trades, positive total, 55% wins -- but tiny average vs big swings: could easily be luck
    ps = _mixed(66, 1.0, 54, -1.15)
    r = quick.track_record(ps, "paper")
    assert r["pnl"] > 0 and r["win_rate"] > 0.5 and r["t_stat"] < 1.65
    assert not quick.proven(ps, GATE)


def test_consistent_edge_is_proof_but_only_after_100_trades():
    assert not quick.proven(_mixed(60, 0.5, 30, -0.4), GATE)          # 90 trades: not enough yet
    ps = _mixed(70, 0.5, 40, -0.4)                                     # 110 trades, steady edge
    assert quick.track_record(ps, "paper")["t_stat"] >= 1.65 and quick.proven(ps, GATE)
    pr = quick.progress(ps, GATE)
    assert pr["proven"] and pr["trades"] == 110 and pr["need_trades"] == 100
