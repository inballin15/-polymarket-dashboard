from datetime import timedelta

from arbbot import longshot
from arbbot.models import Book, Market, now_utc

CFG = {"min_yes": 0.03, "max_yes": 0.12, "max_spread": 0.03, "min_edge": 0.01, "min_hours_left": 2,
       "max_days_left": 14, "min_volume": 500, "categories": ["Sports", "Politics"],
       "yes_rate_table": [[0.06, 0.02], [0.12, 0.05]]}
fee = lambda n, p: 0.0


def mk(yes=0.06, cat="Sports", hours=48, vol=1000, tid="KXA-1"):
    return Market("kalshi", tid, "Will the long shot win?", now_utc() + timedelta(hours=hours), "", yes_ask=yes,
                  volume=vol, extra={"event_ticker": "EV", "category": cat})


def test_candidates_filter_category_time_volume_price():
    ok = mk()
    bad = [mk(cat="Crypto"), mk(hours=1), mk(hours=24 * 30), mk(vol=10), mk(yes=0.4), mk(tid="KXMVE-1")]
    assert longshot.candidates([ok] + bad, CFG) == [ok]


def test_signal_buys_no_when_long_shot_is_overpriced():
    book = Book(yes_asks=[(0.09, 50)], no_asks=[(0.92, 50)], yes_bids=[(0.07, 50)], no_bids=[(0.91, 50)])
    s = longshot.signal(mk(), book, fee, CFG)
    assert s and s.no_ask == 0.92 and abs(s.yes_bid - 0.08) < 1e-9 and abs(s.edge - (1 - 0.05 - 0.92)) < 1e-9
    pos = longshot.new_position(s, 10, 0.925, 0.06, "paper", CFG)
    assert pos["side"] == "no" and pos["target"] > 1 and pos["stop"] == 0 and pos["strategy"] == "longshot"


def test_no_signal_when_fairly_priced_or_thin():
    fair = dict(CFG, yes_rate_table=[[0.12, 0.08]])
    book = Book(yes_asks=[(0.09, 50)], no_asks=[(0.92, 50)], yes_bids=[(0.07, 50)], no_bids=[(0.91, 50)])
    assert longshot.signal(mk(), book, fee, fair) is None
    thin = Book(yes_asks=[(0.09, 50)], no_asks=[(0.92, 50)], yes_bids=[(0.01, 50)], no_bids=[(0.85, 50)])
    assert longshot.signal(mk(), thin, fee, CFG) is None
