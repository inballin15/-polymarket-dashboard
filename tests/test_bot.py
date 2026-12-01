import base64
import json
from datetime import datetime, timedelta, timezone

import pytest

from arbbot.arb import find_opportunities, kalshi_fee, walk_books
from arbbot.bot import Bot
from arbbot.config import Config, Pair
from arbbot.kalshi import KalshiClient, parse_orderbook
from arbbot.matcher import MatchModel, find_candidates, pair_features
from arbbot.models import Book, Market
from arbbot.polymarket import parse_book, to_market
from arbbot.state import default_state

T = datetime(2026, 12, 31, tzinfo=timezone.utc)


# ---------------------------------------------------------------- fees / arb math
def test_kalshi_fee_rounds_up():
    assert kalshi_fee(100, 0.5) == 1.75          # 0.07*100*.25 = 1.75
    assert kalshi_fee(1, 0.5) == 0.02            # 0.0175 -> 0.02
    assert kalshi_fee(0, 0.5) == 0.0


def test_walk_books_locks_profit_and_respects_limits():
    pm = [(0.40, 50), (0.45, 100)]
    k = [(0.50, 30), (0.52, 200)]
    r = walk_books(pm, k, min_edge=0.02, k_fee_rate=0.07, pm_fee_bps=0, max_contracts=1000, max_usd=1000)
    # level1: .40+.50 -> marginal 1-.9-.0175 = .0825 ok (30)
    # .40+.52 -> 1-.92-.0175 = .0625 ok (20 more, PM level1 exhausted)
    # .45+.52 -> 1-.97-.0175 = .0125 < .02 stop
    assert r["contracts"] == 50
    assert r["pm_limit"] == 0.40 and r["k_limit"] == 0.52
    assert r["profit"] == pytest.approx(50 - (50 * .40 + 30 * .50 + 20 * .52) - r["fees"])
    assert r["edge"] >= 0.02
    capped = walk_books(pm, k, min_edge=0.02, k_fee_rate=0.07, pm_fee_bps=0, max_contracts=1000, max_usd=9.0)
    assert capped["cost"] + capped["fees"] <= 9.0 and capped["contracts"] == 9


def test_no_arb_when_prices_sum_over_one():
    book_pm = Book(yes_asks=[(0.55, 100)], no_asks=[(0.47, 100)])
    book_k = Book(yes_asks=[(0.54, 100)], no_asks=[(0.47, 100)])
    assert find_opportunities("a", "b", book_pm, book_k, invert=False, min_edge=0.01, k_fee_rate=0.07,
                              pm_fee_bps=0, max_contracts=100, max_usd=100) == []


def test_directions_and_invert():
    pm = Book(yes_asks=[(0.40, 100)], no_asks=[(0.62, 100)])
    k = Book(yes_asks=[(0.60, 100)], no_asks=[(0.50, 100)])
    opps = find_opportunities("a", "b", pm, k, invert=False, min_edge=0.02, k_fee_rate=0.07,
                              pm_fee_bps=0, max_contracts=100, max_usd=1000)
    assert [(o.pm_side, o.k_side) for o in opps] == [("yes", "no")]
    inv = find_opportunities("a", "b", pm, k, invert=True, min_edge=0.02, k_fee_rate=0.07,
                             pm_fee_bps=0, max_contracts=100, max_usd=1000)
    assert all(o.pm_side == o.k_side for o in inv)


# ---------------------------------------------------------------- parsers
def test_kalshi_orderbook_derives_asks_from_opposite_bids():
    b = parse_orderbook({"orderbook": {"yes": [[40, 10], [42, 5]], "no": [[55, 7]]}})
    assert b.yes_asks == [(0.45, 7)]
    assert b.no_asks == [(0.58, 5), (0.60, 10)]
    b2 = parse_orderbook({"orderbook": {"yes_dollars": [["0.4200", 5]], "no": None}})
    assert b2.no_asks == [(0.58, 5)] and b2.yes_asks == []


def test_polymarket_parsers():
    asks, bids = parse_book({"asks": [{"price": "0.6", "size": "10"}, {"price": "0.55", "size": "3"}],
                             "bids": [{"price": "0.5", "size": "1"}]})
    assert asks[0] == (0.55, 3.0) and bids == [(0.5, 1.0)]
    m = to_market({"slug": "s", "question": "Q?", "outcomes": '["Yes","No"]', "clobTokenIds": '["1","2"]',
                   "outcomePrices": '["0.3","0.7"]', "endDate": "2026-12-31T00:00:00Z"})
    assert m.extra["yes_token"] == "1" and m.yes_ask == 0.3
    assert to_market({"slug": "x", "outcomes": '["A","B","C"]', "clobTokenIds": "[]"}) is None


def test_kalshi_signature_verifies():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    c = KalshiClient(key_id="kid", private_key_pem=pem)
    h = c.sign_headers("POST", "/trade-api/v2/portfolio/orders?x=1", timestamp_ms=1700000000000)
    key.public_key().verify(
        base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), b"1700000000000POST/trade-api/v2/portfolio/orders",
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    assert h["KALSHI-ACCESS-KEY"] == "kid"


# ---------------------------------------------------------------- matcher
def test_matcher_prefers_true_match():
    model = MatchModel.__new__(MatchModel)
    model.clf, model.source = None, "prior"
    pm = [Market("polymarket", "fed-dec", "Will the Fed cut interest rates in December 2026?", T, "u"),
          Market("polymarket", "btc-100k", "Will Bitcoin reach $150k by December 31, 2026?", T, "u")]
    k = [Market("kalshi", "K-FED", "Fed rate cut in December 2026?", T, "u"),
         Market("kalshi", "K-FED-HIKE", "Fed rate hike in December 2026?", T, "u"),
         Market("kalshi", "K-BTC", "Bitcoin above 150,000 on December 31, 2026?", T, "u"),
         Market("kalshi", "K-BTC2", "Bitcoin above 90,000 on December 31, 2026?", T, "u")]
    cands = find_candidates(pm, k, min_similarity=0.05, per_market=3, model=model)
    best = {}
    for c in cands:
        if c.pm.id not in best or c.prob > best[c.pm.id].prob:
            best[c.pm.id] = c
    assert best["fed-dec"].k.id == "K-FED"
    assert best["btc-100k"].k.id == "K-BTC"
    f_conflict = pair_features("Bitcoin above $150k Dec 2026", "Bitcoin above 90,000 Dec 2026", T, T)
    assert f_conflict[4] == 1.0  # number conflict flagged


def test_date_gap_feature():
    f = pair_features("x", "x", T, T + timedelta(days=30))
    assert f[6] > 3


# ---------------------------------------------------------------- bot end-to-end (fakes)
class FakePM:
    def __init__(self):
        self.m = Market("polymarket", "fed-cut-dec", "Will the Fed cut rates in December 2026?", T, "u",
                        extra={"yes_token": "1", "no_token": "2", "min_size": 5})
        self.res = None

    def list_markets(self, limit):
        return [self.m]

    def orderbook(self, m):
        return Book(yes_asks=[(0.40, 200)], no_asks=[(0.62, 200)])

    def resolution(self, slug):
        return self.res


class FakeK:
    def __init__(self):
        self.m = Market("kalshi", "KXFED-26DEC-CUT", "Fed cut rates in December 2026?", T, "u")
        self.res = None

    def list_markets(self, pages):
        return [self.m]

    def orderbook(self, t):
        return Book(yes_asks=[(0.60, 200)], no_asks=[(0.52, 200)])

    def resolution(self, t):
        return self.res


def make_cfg(**risk):
    raw = {"mode": "paper", "scan": {"min_similarity": 0.05, "min_match_prob": 0.99},
           "arb": {"min_edge": 0.02, "min_profit_usd": 0.5},
           "risk": {"max_usd_per_trade": 50, "max_usd_per_day": 250, **risk}, "paper": {"starting_bankroll": 1000}}
    return Config(raw=raw, pairs=[Pair(kalshi="KXFED-26DEC-CUT", polymarket="fed-cut-dec", approved=True)])


def test_bot_paper_trade_and_settle(monkeypatch):
    monkeypatch.delenv("LIVE_TRADING", raising=False)
    pm, k = FakePM(), FakeK()
    cfg = make_cfg(max_usd_per_pair=60)
    cfg.raw["learning"] = {"practice_limits": {"max_usd_per_pair": 60}}
    bot = Bot(cfg, pm, k, state=default_state(1000), persist=False)
    run = bot.cycle()
    assert run["errors"] == [] and run["trades"] == 1
    pos = bot.state["positions"][0]
    assert (pos["pm_side"], pos["k_side"]) == ("yes", "no")
    assert pos["cost"] + pos["fees"] <= 50
    assert bot.state["paper"]["cash"] == pytest.approx(1000 - pos["cost"] - pos["fees"])
    # the gap is still there: adds only the ~$10 left under the $60 per-pair cap, then stops
    bot.cycle()
    in_pair = sum(p["cost"] + p["fees"] for p in bot.state["positions"])
    assert in_pair <= 60.01
    assert bot.cycle()["trades"] == 0
    bot.state["positions"] = bot.state["positions"][:1]
    pm.res, k.res = "yes", "yes"
    bot.cycle(trade=False)
    pos = bot.state["positions"][0]
    assert pos["status"] == "settled" and not pos["resolution_mismatch"]
    assert pos["realized_pnl"] == pytest.approx(pos["expected_profit"], abs=1e-6)
    assert bot.state["stats"]["realized_pnl"] > 0


def test_live_switch_and_override(monkeypatch):
    cfg = make_cfg()
    monkeypatch.delenv("LIVE_TRADING", raising=False)
    assert not cfg.live                      # paper by default
    cfg.raw["mode"] = "live"                 # "Go live" from the app
    assert cfg.live
    monkeypatch.setenv("LIVE_TRADING", "false")
    assert not cfg.live                      # secret override forces paper


def test_halt_blocks_trading(monkeypatch):
    monkeypatch.setenv("BOT_HALT", "1")
    bot = Bot(make_cfg(), FakePM(), FakeK(), state=default_state(1000), persist=False)
    assert bot.cycle()["trades"] == 0


# Real Polymarket/Kalshi pairs seen in live data (2026-11-30). Lookalikes that resolve
# differently must score below the proposal threshold; true matches above it.
@pytest.mark.parametrize("a,b,match", [
    ("Will Pete Buttigieg win the 2028 Democratic presidential nomination?",
     "Who will run for the Democratic presidential nomination in 2028? — Pete Buttigieg", False),
    ("Will Vox receive less than 16% of the vote in the 2026 Spanish election?",
     "Will Vox receive at least 16% of the popular vote in the 2026 Spanish election?", False),
    ("Will Marine Le Pen win the 2027 French presidential election?",
     "Will Marine Le Pen qualify for the runoff in the 2027 French presidential election?", False),
    ("Will Gavin Newsom win the 2028 US Presidential Election?",
     "Who will win the 2028 United States vice presidential election? — Gavin Newsom", False),
    ("Will PSOE receive between 24% and 26% of the vote in the 2026 Spanish general election?",
     "Will PSOE receive at least 24% of the popular vote in the 2026 Spanish general election?", False),
    ("Will Jensen Huang be TIME Person of the Year 2026?", "Will AI be Time Person of the Year in 2026?", False),
    ("Will JB Pritzker win the 2028 US Presidential Election?", "Will a woman win the 2028 U.S. presidential election?", False),
    ("Will Raphael Warnock win the 2028 Democratic presidential nomination?",
     "Will Raphael Warnock win the 2028 Texas Democratic primary?", False),
    ("Will Christine Lagarde win the 2027 French presidential election?",
     "Will Christine Lagarde appear on the official candidate list for the 2027 French presidential election?", False),
    ("Will Jensen Huang be TIME Person of the Year 2026?", "Will Jensen Huang be Time Person of the Year in 2026?", True),
    ("Will PSOE win 120 or more seats in the 2026 Spanish general election?",
     "Will PSOE win at least 120 seats in the 2026 Spanish general election?", True),
    ("Will Naftali Bennett be the next Prime Minister of Israel?",
     "Will Naftali Bennett be the next Prime Minister of Israel?", True),
    ("Will Gretchen Whitmer win the 2028 Democratic presidential nomination?",
     "Will Gretchen Whitmer be the Democratic Presidential nominee in 2028?", True),
])
def test_prior_separates_live_lookalikes(a, b, match):
    model = MatchModel.__new__(MatchModel)
    model.clf, model.source = None, "prior"
    p = float(model.predict([pair_features(a, b, None, None)])[0])
    assert (p >= 0.85) == match, p


def test_notifications_sent_on_trade_and_settle(monkeypatch):
    sent = []
    monkeypatch.setattr("arbbot.bot.notify", lambda title, msg, *a, **k: sent.append(title) or True)
    monkeypatch.delenv("BOT_HALT", raising=False)
    pm, k = FakePM(), FakeK()
    bot = Bot(make_cfg(), pm, k, state=default_state(1000), persist=False)
    bot.cycle()
    assert any("trade" in t for t in sent)
    pm.res, k.res = "yes", "no"   # venues disagree -> mismatch alert
    bot.cycle(trade=False)
    assert "Resolution MISMATCH" in sent


def test_notify_is_noop_without_topic(monkeypatch):
    from arbbot.notify import notify
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    assert notify("t", "m") is False


@pytest.mark.parametrize("a,b", [
    ("If Marine Le Pen wins the 2027 French Presidential Election",
     "Will Marine Le Pen qualify for the runoff in the 2027 French presidential election?"),
    ("Jaxon Smith-Njigba wins the Pro Football AP Offensive Player of the Year Award",
     "Will Jaxon Smith-Njigba be selected as a finalist for the Pro Football Offensive Player of the Year Award?"),
    ("Joe Henley finishes in third place on The Voice season 30", "Will Joe Henley win The Voice Season 30?"),
    ("Will Bucky Irving record 50+ rushing yards? — Bucky Irving", "Bucky Irving: 50+ receiving yards"),
])
def test_hard_vetoes_from_polymarket_us_lookalikes(a, b):
    model = MatchModel.__new__(MatchModel)
    model.clf, model.source = None, "prior"
    assert float(model.predict([pair_features(a, b, None, None)])[0]) <= 0.5


def test_school_names_are_distinct():
    model = MatchModel.__new__(MatchModel)
    model.clf, model.source = None, "prior"
    f = pair_features("Texas advances to the semifinals of the 2026-27 College Football Playoff",
                      "Will Texas A&M qualify for the College Football Playoff Semifinals in the 2026-27 season?", None, None)
    assert float(model.predict([f])[0]) <= 0.5


# ------------------------------------------------ Kalshi V2 orders (docs.kalshi.com, Create Order V2)
def _kalshi_with_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return KalshiClient(key_id="kid", private_key_pem=pem), key


@pytest.mark.parametrize("side,action,price,exp_side,exp_px", [
    ("yes", "buy", 0.56, "bid", "0.5600"),
    ("no", "buy", 0.52, "ask", "0.4800"),      # buy NO @ .52 == sell YES @ .48
    ("no", "sell", 0.50, "bid", "0.5000"),     # sell NO @ .50 == buy YES @ .50
])
def test_kalshi_v2_order_body(monkeypatch, side, action, price, exp_side, exp_px):
    c, key = _kalshi_with_key()
    sent = {}

    def fake(method, url, params=None, json=None, headers=None, timeout=None):
        sent.update(method=method, url=url, body=json, headers=headers)
        class R:
            status_code, content = 201, b"1"
            def json(self):
                return {"order_id": "o", "fill_count": "7.00", "remaining_count": "0.00", "ts_ms": 1}
        return R()
    monkeypatch.setattr(c.session, "request", fake)
    out = c.place_order("KX-T", side=side, action=action, count=7, price=price)
    assert sent["url"].endswith("/trade-api/v2/portfolio/events/orders")
    b = sent["body"]
    assert (b["side"], b["price"], b["count"]) == (exp_side, exp_px, "7.00")
    assert b["self_trade_prevention_type"] == "taker_at_cross"
    assert b["time_in_force"] == ("immediate_or_cancel" if action == "sell" else "fill_or_kill")
    assert b.get("reduce_only", False) == (action == "sell")
    key.public_key().verify(base64.b64decode(sent["headers"]["KALSHI-ACCESS-SIGNATURE"]),
                            (sent["headers"]["KALSHI-ACCESS-TIMESTAMP"] + "POST/trade-api/v2/portfolio/events/orders").encode())
    assert KalshiClient.filled_count(out) == 7.0


# ------------------------------------------------ live safety
class LiveFakePM(FakePM):
    venue, can_trade = "polymarket_us", True
    bal = 100.0

    def balance(self):
        return self.bal

    def buy(self, market, side, price, size):
        self.bought = (side, price, size)
        return {"filled": size, "avg_price": price, "raw": {}}


class LiveFakeK(FakeK):
    can_trade = True
    bal = 100.0

    def balance(self):
        return self.bal

    def place_order(self, ticker, side, action, count, price, time_in_force="fill_or_kill"):
        self.ordered = (side, action, count, price)
        return {"fill_count": f"{count:.2f}"}

    @staticmethod
    def filled_count(o):
        return float(o["fill_count"])


def test_live_trades_only_when_connected_funded_and_approved(monkeypatch):
    monkeypatch.delenv("BOT_HALT", raising=False)
    monkeypatch.delenv("LIVE_TRADING", raising=False)
    cfg = make_cfg()
    cfg.raw["mode"] = "live"
    pm, k = LiveFakePM(), LiveFakeK()
    k.bal = 2.0                                   # Kalshi not funded -> practice only, no real order
    bot = Bot(cfg, pm, k, state=default_state(1000), persist=False)
    run = bot.cycle()
    assert bot.state["setup"]["ready"] is False and not hasattr(k, "ordered")
    assert run["trades"] == 1 and bot.state["positions"][0]["mode"] == "paper"
    assert bot.state["mode"].startswith("paper (real trading starts")
    bot.state["positions"] = []
    assert bot.state["setup"]["kalshi"] == {"keys": True, "connected": True, "funded": False}
    assert "balance" not in json.dumps(bot.state["setup"])   # never publish balances
    k.bal = 100.0
    run = bot.cycle()
    assert run["trades"] == 1 and bot.state["positions"][0]["mode"] == "live" and bot.state["mode"] == "live"
    assert k.ordered[0] == "no" and pm.bought[0] == "yes"


def test_live_skips_trade_without_cash_for_a_leg(monkeypatch):
    monkeypatch.delenv("BOT_HALT", raising=False)
    cfg = make_cfg()
    cfg.raw["mode"] = "live"
    pm, k = LiveFakePM(), LiveFakeK()
    pm.bal = 6.0                                  # funded, but too little for a ~$20 Polymarket leg
    bot = Bot(cfg, pm, k, state=default_state(1000), persist=False)
    run = bot.cycle()
    assert run["trades"] == 0 and any("not enough cash" in n for n in run["notes"])


def test_real_money_daily_limit_never_blocks_practice(monkeypatch):
    # the bug from Dec 1: $150 real-money daily limit used up by practice trades -> no more practice
    monkeypatch.delenv("BOT_HALT", raising=False)
    monkeypatch.delenv("LIVE_TRADING", raising=False)
    st = default_state(1000)
    st["daily"] = {"date": __import__("arbbot.models", fromlist=["x"]).now_utc().date().isoformat(), "usd": 150.0}
    bot = Bot(make_cfg(max_usd_per_day=150), FakePM(), FakeK(), state=st, persist=False)
    run = bot.cycle()
    assert run["trades"] == 1 and bot.state["positions"][0]["mode"] == "paper"
    assert bot.state["daily"]["usd"] == 150.0 and bot.state["daily_paper"]["usd"] > 0   # counted separately


def test_open_trades_get_price_marks_and_unrealized_pnl(monkeypatch):
    monkeypatch.delenv("BOT_HALT", raising=False)
    bot = Bot(make_cfg(), FakePM(), FakeK(), state=default_state(1000), persist=False)
    bot.cycle()
    pos = bot.state["positions"][0]
    assert pos["status"] == "open" and pos.get("marks") is None   # FakePM book has no bids -> no mark
    from arbbot.models import Book
    bot._books[("polymarket_us", pos["pm_id"])] = Book([], [], yes_bids=[(0.45, 10)], no_bids=[])
    bot._books[("kalshi", pos["k_id"])] = Book([], [], yes_bids=[], no_bids=[(0.50, 10)])
    bot._record_marks()
    assert pos["mark"] == 0.95 and len(pos["marks"]) == 1
    assert pos["unrealized_pnl"] == round(pos["contracts"] * 0.95 - pos["cost"] - pos["fees"], 4)
    bot._record_marks()
    assert len(pos["marks"]) == 1   # at most one point every 2 minutes


def test_practice_reset_keeps_lessons():
    st = default_state(1000)
    st["paper"]["cash"] = 640.0
    st["positions"] = [
        {"mode": "paper", "status": "closed", "strategy": "value", "realized_pnl": -1, "marks": [[1, 0.5]]},
        {"mode": "paper", "status": "open", "strategy": "quick"},
        {"mode": "live", "status": "open", "strategy": "arb"},
    ]
    bot = Bot(Config(raw={"paper": {"starting_bankroll": 1000, "reset_id": "r1"}}), object(), object(),
              state=st, persist=False)
    assert bot._maybe_reset_practice() and not bot._maybe_reset_practice()  # only once per reset_id
    assert st["paper"]["cash"] == 1000 and [p["mode"] for p in st["positions"]] == ["live"]
    assert st["learned_history"] == [{"mode": "paper", "status": "closed", "strategy": "value", "realized_pnl": -1}]
    assert len(bot._all_practice()) == 2


def test_shadow_trades_follow_skipped_chances():
    from arbbot import value
    book = Book(yes_asks=[(0.50, 50)], no_asks=[(0.52, 50)], yes_bids=[(0.48, 50)], no_bids=[(0.50, 50)])

    class K:
        def orderbooks(self, tickers):
            return {t: book for t in tickers}

    bot = Bot(Config(raw={"value": {"stop_loss": 0.12, "take_profit_frac": 1.0}}), object(), K(),
              state=default_state(1000), persist=False)
    sig = value.ValueSignal("crypto", "KX-A", "yes", 0.50, 50, 0.60, 0.08, "t", None, "ev", 0.48, {"mins": 50})
    run = {"errors": []}
    bot._shadow_add(run, [("value", sig, None), ("value", sig, None)], {"take_profit_frac": 1.0, "stop_loss": 0.12})
    sh = bot.state["shadow"]
    assert len(sh) == 1 and sh[0]["mode"] == "shadow" and bot.state["positions"] == []
    book.yes_bids[:] = [(0.65, 50)]   # price reached fair value
    bot._books = {}
    bot._shadow_exits(run)
    assert sh[0]["status"] == "closed" and sh[0]["close_reason"] == "took profit" and sh[0]["realized_pnl"] > 0
    bot._learn()
    assert bot.state["learning"]["by_strategy"]["value:crypto"]["shadow"] == 1
