from datetime import datetime, timedelta, timezone

import pytest

from arbbot import backtest
from arbbot.state import daily_report, default_state

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


def test_daily_report_splits_profit_fees_open_and_failures():
    s = default_state(1000)
    t = lambda h: (NOW - timedelta(hours=h)).isoformat()
    s["positions"] = [
        {"strategy": "value", "mode": "paper", "status": "closed", "realized_pnl": 1.5, "closed_at": t(2), "opened_at": t(5), "fees": 0.2, "cost": 9, "expected_profit": 1},
        {"strategy": "quick", "mode": "paper", "status": "closed", "realized_pnl": -0.7, "closed_at": t(3), "opened_at": t(4), "fees": 0.1, "cost": 9, "expected_profit": 1},
        {"mode": "paper", "status": "open", "opened_at": t(1), "fees": 0.3, "cost": 20, "expected_profit": 0.8},
        {"strategy": "value", "mode": "paper", "status": "closed", "realized_pnl": 9, "closed_at": t(30), "opened_at": t(31), "fees": 0, "cost": 1, "expected_profit": 0},
    ]
    s["runs"] = [{"at": t(1), "errors": ["value entry KX: 400", "crypto pricing: timeout"]}]
    r = daily_report(s, now=NOW)
    assert r["closed_trades"] == 2 and r["closed_pnl"] == pytest.approx(0.8)      # 30h-old trade excluded
    assert r["by_strategy"]["Value trades"]["pnl"] == 1.5 and r["by_strategy"]["Quick trades"]["closed"] == 1
    assert r["fees"] == pytest.approx(0.6) and r["open_positions"] == 1 and r["open_at_stake"] == pytest.approx(20.3)
    assert r["locked_in_waiting"] == pytest.approx(0.8) and r["failed_orders"] == 1 and not r["real_money"]


def test_realized_vol_has_floor():
    flat = {h * 3600: 100.0 for h in range(100)}
    assert backtest.realized_vol(flat, 99 * 3600, 0.35) == 0.35


class FakeSession:
    def __init__(self, routes): self.routes, self.calls = routes, []
    def get(self, url, params=None, timeout=None):
        self.calls.append(url)
        for key, data in self.routes.items():
            if key in url:
                return type("R", (), {"status_code": 200, "json": lambda s, d=data: d, "raise_for_status": lambda s: None})()
        raise AssertionError(url)


def test_backtest_scores_by_settlement(monkeypatch):
    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    close = end - timedelta(days=1)
    at = int((close - timedelta(hours=3)).timestamp())
    prices = {h: 60000.0 for h in range(at - 80 * 3600, at + 3600, 3600)}
    monkeypatch.setattr(backtest, "coin_hourly", lambda s, a, st, en: prices)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    market = {"ticker": "KXBTCD-T60000", "event_ticker": "E", "close_time": close.isoformat(), "result": "yes",
              "floor_strike": 59800, "strike_type": "greater"}   # spot $200 above with 3h left -> fair YES ~0.7
    session = FakeSession({"/candlesticks": {"candlesticks": [{"yes_ask": {"close_dollars": "0.60"},
                                                                "yes_bid": {"close_dollars": "0.58"}}]}})
    k = type("K", (), {"session": session, "base_url": "https://k",
                       "_request": lambda self, m, p, params=None: {"markets": [market]}})()
    cfg = {"value": {"min_edge": 0.05, "max_gap": 0.25, "min_fair": 0.1, "max_fair": 0.9, "max_usd_per_trade": 10,
                     "max_per_event": 2, "crypto": {"assets": ["BTC"], "series": ["KXBTCD"], "min_vol": 0.35}},
           "arb": {"kalshi_fee_rate": 0.07}}
    res = backtest.run(k, cfg, days=3, hours_before=(3,), progress=lambda *_: None)
    assert res["trades"] == 1 and res["win_rate"] == 1.0
    t = res["recent"][0]
    assert t["side"] == "yes" and t["ask"] == 0.60 and t["pnl"] > 0      # bought YES cheap, it settled YES
