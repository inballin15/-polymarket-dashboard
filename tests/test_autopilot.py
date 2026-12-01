from datetime import datetime, timedelta, timezone

import pytest

from arbbot.autopilot import kalshi_rule_sentence, rules_agree, verify
from arbbot.bot import Bot
from arbbot.config import Config
from arbbot.matcher import MatchModel
from arbbot.models import Book, Market
from arbbot.state import default_state

SOON = datetime.now(timezone.utc) + timedelta(days=20)
PM_RULES = "This market will settle to Yes if Sam Altman is TIME Person of the Year in 2026. Outcome verified by TIME."
K_RULES = "If Sam Altman is Time Person of the Year for 2026, then the market resolves to Yes."


def prior():
    m = MatchModel.__new__(MatchModel)
    m.clf, m.source = None, "prior"
    return m


def test_rule_sentences_and_agreement():
    assert kalshi_rule_sentence(K_RULES) == "If Sam Altman is Time Person of the Year for 2026"
    ok, _ = rules_agree("Sam Altman is TIME Person of the Year in 2026", "If Sam Altman is Time Person of the Year for 2026")
    assert ok
    for a, b in [("Sam Altman is TIME Person of the Year in 2026", "If Elon Musk is Time Person of the Year for 2026"),
                 ("Sam Altman is TIME Person of the Year in 2026", "If Sam Altman is Time Person of the Year for 2027"),
                 ("Chuba Hubbard records 10 or more receiving yards", "If Chuba Hubbard records 20+ receiving yards"),
                 ("Donald Trump is TIME Person of the Year in 2026", "If Donald Trump Jr. is Time Person of the Year for 2026"),
                 ("X records 50 or more rushing yards", "If X records 50+ receiving yards")]:
        assert not rules_agree(a, b)[0], (a, b)


def _mk(close=SOON, pm_rules=PM_RULES, k_rules=K_RULES):
    pm = Market("polymarket_us", "tpoy-altman", "If Sam Altman is TIME Person of the Year in 2026", close, "u",
                extra={"rules": pm_rules, "min_size": 1})
    k = Market("kalshi", "KXTIME-26-SALT", "Will Sam Altman be Time Person of the Year in 2026?", close, "u",
               extra={"rules": k_rules, "event_ticker": "KXTIME-26"})
    return pm, k


def test_verify_gates():
    ap = {"min_match_prob": 0.97, "max_close_gap_days": 21, "max_days_to_close": 120}
    pm, k = _mk()
    assert verify(pm, k, 0.99, ap, prior())[0]
    assert not verify(pm, k, 0.9, ap, prior())[0]                                       # weak title match
    assert "rules" in verify(*_mk(k_rules=K_RULES.replace("Sam", "Tom")), 0.99, ap, prior())[1]
    assert "locked" in verify(*_mk(close=SOON + timedelta(days=200)), 0.99, ap, prior())[1]


class PM:
    venue, can_trade, bal = "polymarket_us", True, 1000.0

    def __init__(self, market, ask=0.40):
        self.m, self.ask, self.res = market, ask, None

    def list_markets(self, n): return [self.m]
    def orderbook(self, m): return Book(yes_asks=[(self.ask, 500)], no_asks=[(0.62, 500)])
    def resolution(self, slug): return self.res
    def balance(self): return self.bal
    def buy(self, market, side, price, size): return {"filled": size, "avg_price": price, "raw": {}}


class K:
    can_trade, bal = True, 1000.0

    def __init__(self, market):
        self.m, self.res, self.orders = market, None, []

    def list_markets(self, n): return [self.m]
    def orderbook(self, t): return Book(yes_asks=[(0.60, 500)], no_asks=[(0.52, 500)])
    def resolution(self, t): return self.res
    def balance(self): return self.bal
    def place_order(self, ticker, side, action, count, price, time_in_force="fill_or_kill"):
        self.orders.append((side, action, count)); return {"fill_count": f"{count:.2f}"}
    @staticmethod
    def filled_count(o): return float(o["fill_count"])


def cfg(mode="live", **risk):
    return Config(raw={"mode": mode, "scan": {"min_similarity": 0.05, "min_match_prob": 0.85},
                       "arb": {"min_edge": 0.02, "min_profit_usd": 0.5},
                       "autopilot": {"enabled": True, "min_match_prob": 0.97, "max_usd_per_trade": 20,
                                     "max_close_gap_days": 21, "max_days_to_close": 120},
                       "risk": {"max_usd_per_trade": 50, "max_usd_per_day": 1000, "max_usd_per_pair": 45,
                                "max_usd_per_event": 1000, "max_open_exposure": 1000, "max_weekly_loss": 30, **risk}},
                  pairs=[])


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("BOT_HALT", raising=False)
    monkeypatch.delenv("LIVE_TRADING", raising=False)


def test_autopilot_trades_verified_pair_live_without_approval():
    pm_m, k_m = _mk()
    k = K(k_m)
    bot = Bot(cfg(), PM(pm_m), k, state=default_state(1000), persist=False)
    run = bot.cycle()
    assert run["verified"] == 1 and run["trades"] == 1
    pos = bot.state["positions"][0]
    assert pos["mode"] == "live" and pos["auto"] and k.orders
    assert pos["cost"] + pos["fees"] <= 20.01          # autopilot's smaller per-trade cap
    assert bot.state["proposed_pairs"][0]["auto"] is True


def test_unverified_pair_never_trades():
    pm_m, k_m = _mk(k_rules="If Tom Altman is Time Person of the Year for 2026, then the market resolves to Yes.")
    k = K(k_m)
    bot = Bot(cfg(), PM(pm_m), k, state=default_state(1000), persist=False)
    run = bot.cycle()
    assert run["trades"] == 0 and not k.orders
    assert bot.state["proposed_pairs"][0]["auto"] is False


@pytest.mark.parametrize("limits,cap", [({"max_usd_per_pair": 45}, 45), ({"max_open_exposure": 30}, 30),
                                        ({"max_usd_per_event": 25}, 25)])
def test_repeat_trades_stop_at_each_limit(limits, cap):
    pm_m, k_m = _mk()
    bot = Bot(cfg(**limits), PM(pm_m), K(k_m), state=default_state(1000), persist=False)
    for _ in range(6):
        bot.cycle()
    total = sum(p["cost"] + p["fees"] for p in bot.state["positions"])
    assert bot.state["positions"] and total <= cap + 0.01
    if cap >= 40:
        assert len(bot.state["positions"]) >= 2   # it does add again while there is room


def test_mismatch_blocks_pair_and_pauses_live():
    pm_m, k_m = _mk()
    pm, k = PM(pm_m), K(k_m)
    bot = Bot(cfg(), pm, k, state=default_state(1000), persist=False)
    bot.cycle()
    pm.res, k.res = "yes", "yes"            # bought PM YES + Kalshi NO -> both resolved YES is fine...
    pm.res, k.res = "no", "yes"             # ...but PM NO / Kalshi YES means both legs lost
    run = bot.cycle()
    assert bot.state["halted"] and ["tpoy-altman", "KXTIME-26-SALT"] in bot.state["blocked_pairs"]
    assert run["trades"] == 0
    assert all(t.pm.id != "tpoy-altman" for t in bot.pairs)


def test_weekly_loss_limit_pauses():
    pm_m, k_m = _mk()
    bot = Bot(cfg(), PM(pm_m), K(k_m), state=default_state(1000), persist=False)
    bot.state["positions"] = [{"status": "settled", "mode": "live", "realized_pnl": -31.0, "cost": 1, "fees": 0,
                               "settled_at": datetime.now(timezone.utc).isoformat(), "pm_id": "a", "k_id": "b"}]
    run = bot.cycle()
    assert run["trades"] == 0 and bot.state["halted"] and "weekly" in " ".join(run["notes"])


def test_practice_losses_never_pause_the_bot():
    pm_m, k_m = _mk()
    bot = Bot(cfg(mode="paper"), PM(pm_m), K(k_m), state=default_state(1000), persist=False)
    bot.state["positions"] = [{"status": "settled", "mode": "paper", "realized_pnl": -500.0, "cost": 1, "fees": 0,
                               "settled_at": datetime.now(timezone.utc).isoformat(), "pm_id": "a", "k_id": "b"}]
    run = bot.cycle()
    assert not bot.state["halted"] and run["trades"] >= 1


def test_practice_keeps_trading_when_pretend_money_runs_out():
    pm_m, k_m = _mk()
    bot = Bot(cfg(mode="paper"), PM(pm_m), K(k_m), state=default_state(5), persist=False)   # only $5 left
    run = bot.cycle()
    assert run["trades"] >= 1 and bot.state["paper"]["cash"] < 5


def test_old_practice_loss_stop_is_lifted_but_real_one_stays():
    pm_m, k_m = _mk()
    bot = Bot(cfg(mode="paper"), PM(pm_m), K(k_m), state=default_state(1000), persist=False)
    bot.state.update(halted=True, halt_reason="Losses this week ($30.31) passed your $30 limit. Tap Resume to continue.")
    bot.cycle()
    assert not bot.state["halted"]
    bot2 = Bot(cfg(mode="paper"), PM(pm_m), K(k_m), state=default_state(1000), persist=False)
    bot2.state.update(halted=True, halt_reason="Losses this week ($40) passed your $30 limit.")
    bot2.state["positions"] = [{"status": "settled", "mode": "live", "realized_pnl": -40.0, "cost": 1, "fees": 0,
                                "settled_at": datetime.now(timezone.utc).isoformat(), "pm_id": "a", "k_id": "b"}]
    bot2.cycle()
    assert bot2.state["halted"]                      # real-money losses: waits for you
