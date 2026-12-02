from datetime import datetime, timedelta, timezone

import pytest

from arbbot import value
from arbbot.convergence import exit_reason
from arbbot.models import Book

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def test_crypto_fair_prices():
    close = (NOW + timedelta(hours=5)).isoformat()
    above = {"close_time": close, "floor_strike": 60000, "strike_type": "greater"}
    assert value.crypto_fair_yes(above, 60000, 0.5, NOW) == pytest.approx(0.5, abs=0.01)   # at the money
    assert value.crypto_fair_yes(dict(above, floor_strike=55000), 60000, 0.5, NOW) > 0.99  # far below spot
    below = {"close_time": close, "cap_strike": 60000, "strike_type": "less"}
    assert value.crypto_fair_yes(below, 60000, 0.5, NOW) == pytest.approx(0.5, abs=0.01)
    band = {"close_time": close, "floor_strike": 59900, "cap_strike": 60100, "strike_type": "between"}
    assert 0 < value.crypto_fair_yes(band, 60000, 0.5, NOW) < 0.3


def test_devig_and_pinnacle_preferred():
    p = value.devig({"A": 1.8, "B": 2.1})
    assert sum(p.values()) == pytest.approx(1) and p["A"] > p["B"]
    game = {"bookmakers": [
        {"key": "dk", "markets": [{"key": "h2h", "outcomes": [{"name": "A", "price": 1.5}, {"name": "B", "price": 2.6}]}]},
        {"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [{"name": "A", "price": 1.4}, {"name": "B", "price": 3.0}]}]}]}
    assert value.consensus(game) == value.devig({"A": 1.4, "B": 3.0})


@pytest.mark.parametrize("label,full,ok", [
    ("Milwaukee", "Milwaukee Bucks", True), ("San Antonio", "San Antonio Spurs", True),
    ("Los Angeles R", "Los Angeles Rams", True), ("Los Angeles R", "Los Angeles Chargers", False),
    ("New York J", "New York Jets", True), ("New York J", "New York Giants", False), ("Milwaukee", "Miami Heat", False)])
def test_team_matching(label, full, ok):
    assert value.team_matches(label, full) is ok


def book(yes_ask, no_ask, depth=100):
    return Book(yes_asks=[(yes_ask, depth)], no_asks=[(no_ask, depth)],
                yes_bids=[(round(yes_ask - 0.01, 2), depth)], no_bids=[(round(no_ask - 0.01, 2), depth)])


def test_signals_when_cheap_vs_fair_only():
    fee = lambda n, p: 0.07 * n * p * (1 - p)
    cfg = {"min_edge": 0.05, "max_gap": 0.25, "min_fair": 0.1, "max_fair": 0.9}
    # sportsbooks: Bucks 60% after the star is ruled out; Kalshi still sells Bucks at 50c
    s = value.side_signals("sports", "KX-MIL", 0.60, book(0.50, 0.52), fee, cfg, "MIL at SAS", None, "ev")
    assert [(x.side, x.ask) for x in s] == [("yes", 0.50)] and s[0].edge > 0.05
    assert value.side_signals("sports", "KX", 0.52, book(0.50, 0.52), fee, cfg, "", None, "") == []       # too small
    assert value.side_signals("sports", "KX", 0.95, book(0.70, 0.06), fee, cfg, "", None, "") == []       # near-certain: skip
    assert value.side_signals("sports", "KX", 0.80, book(0.40, 0.62), fee, cfg, "", None, "") == []       # 40c gap: suspect


def test_sports_positions_sell_before_the_game():
    pos = {"opened_at": NOW.isoformat(), "target": 0.6, "stop": 0.4,
           "exit_by": (NOW + timedelta(hours=1)).isoformat()}
    assert exit_reason(pos, 0.5, {}, now=NOW) is None
    assert exit_reason(pos, 0.5, {}, now=NOW + timedelta(hours=1, minutes=1)) == "sold before the event"


def test_asset_for_tickers():
    assert value.asset_for("KXBTCD-26DEC0117-T68749.99") == "BTC"
    assert value.asset_for("KXETH-26DEC0110-B997") == "ETH"
    assert value.asset_for("KXSOLD-26DEC01-T200") == "SOL"
    assert value.asset_for("KXDOGE-26DEC01-T0.2") == "DOGE"
    assert value.asset_for("KXNBAGAME-26DEC01INDCLE-IND") is None


def test_fifteen_minute_up_down_markets_priced():
    close = (NOW + timedelta(minutes=10)).isoformat()
    m = {"close_time": close, "floor_strike": 60000, "strike_type": "greater_or_equal"}
    assert value.crypto_fair_yes(m, 60000, 0.5, NOW) == pytest.approx(0.5, abs=0.01)
    assert value.crypto_fair_yes(m, 60300, 0.5, NOW) > 0.9          # already $300 up with 10 min left


def test_thin_markets_are_skipped_and_stop_uses_entry_bid():
    fee = lambda n, p: 0.0
    cfg = {"min_edge": 0.05, "max_gap": 0.25, "min_fair": 0.1, "max_fair": 0.9, "stop_loss": 0.12}
    thin = Book(yes_asks=[(0.50, 10)], no_asks=[(0.52, 10)], yes_bids=[(0.30, 10)], no_bids=[])
    assert value.side_signals("crypto", "KX", 0.60, thin, fee, cfg, "", None, "") == []
    ok = Book(yes_asks=[(0.50, 10)], no_asks=[(0.52, 10)], yes_bids=[(0.46, 10)], no_bids=[(0.48, 10)])
    s = value.side_signals("crypto", "KX", 0.60, ok, fee, cfg, "", None, "")[0]
    assert s.bid == 0.46 and value.new_position(s, 5, 0.50, 0, "paper", cfg)["stop"] == 0.34


def test_fat_tails_make_far_strikes_more_likely():
    import math
    plain = 1 - value.norm_cdf(math.log(1.10) / (0.5 * math.sqrt(1 / 365)))
    assert value.prob_above(100, 110, 0.5, 1 / 365) > plain


def test_spot_is_median_of_exchanges_and_ignores_broken_quotes():
    pr = value.CryptoPricer.__new__(value.CryptoPricer)
    pr.sources = {}
    pr._coinbase = lambda a: 100.0
    pr._kraken = lambda a: 100.4
    pr._bitstamp = lambda a: 250.0          # broken quote
    def boom(a):
        raise OSError("down")
    pr._gemini = boom
    assert pr.spot("BTC") == 100.2 and pr.sources["BTC"] == 2


def test_odds_credits_are_spread_over_the_month():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
    last = now - timedelta(hours=3)
    # 490 credits, 3 sports, ~29.5 days left -> ~5.5 polls/day -> every ~4.3h
    assert not value.poll_due(last, now, 490, 3, 60)
    assert value.poll_due(now - timedelta(hours=5), now, 490, 3, 60)
    assert not value.poll_due(now - timedelta(days=3), now, 6, 3, 60)      # out of credits
    assert value.poll_due(None, now, 490, 3, 60)


def test_history_rows_keep_every_bookmaker_price():
    g = {"id": "g1", "commence_time": "2026-12-03T00:00:00Z", "home_team": "A", "away_team": "B",
         "bookmakers": [{"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [{"name": "A", "price": 1.8}, {"name": "B", "price": 2.1}]}]}]}
    r = value.history_rows("basketball_nba", [g], "now")[0]
    assert r["books"]["pinnacle"] == {"A": 1.8, "B": 2.1} and abs(sum(r["fair"].values()) - 1) < 1e-6
