import base64
import json

import pytest

from arbbot.arb import find_opportunities, polymarket_fee
from arbbot.models import Book, Market
from arbbot.polymarket_us import PolymarketUSClient, parse_book, to_market

# Shapes copied from live gateway.polymarket.us responses (2026-11-30)
LIVE_MARKET = {
    "id": "7974", "question": "Major League Soccer Champion", "slug": "tec-mls-winner-2026-11-07-vwh",
    "endDate": "2027-01-01T21:20:09Z", "active": True, "closed": False, "archived": False, "hidden": False,
    "orderPriceMinTickSize": 0.001, "outcomes": "[\"No\",\"Yes\"]", "outcomePrices": "[\"0.3390\",\"0.663\"]",
    "status": "MARKET_STATUS_OPEN", "title": "Vancouver Whitecaps FC", "minimumTradeQty": 1,
    "bestBidQuote": {"value": "0.3370", "currency": "USD"}, "bestAskQuote": {"value": "0.3390", "currency": "USD"},
    "description": "Will Vancouver Whitecaps FC win the 2026 MLS Cup?", "category": "sports",
}
LIVE_BOOK = {"marketData": {"marketSlug": "x",
    "bids": [{"px": {"value": "0.3370", "currency": "USD"}, "qty": "4.0000"},
             {"px": {"value": "0.3360", "currency": "USD"}, "qty": "1.0000"}],
    "offers": [{"px": {"value": "0.3420", "currency": "USD"}, "qty": "10.0000"},
               {"px": {"value": "0.3390", "currency": "USD"}, "qty": "7.0000"}]}}


def test_to_market_uses_yes_quotes_and_title():
    m = to_market(LIVE_MARKET)
    assert m.id == "tec-mls-winner-2026-11-07-vwh"
    # generic question -> matched on the rules sentence instead
    assert m.text == "Will Vancouver Whitecaps FC win the 2026 MLS Cup?"
    assert to_market({**LIVE_MARKET, "question": "Will Vancouver win the 2026 MLS Cup?"}).text == \
        "Will Vancouver win the 2026 MLS Cup? — Vancouver Whitecaps FC"
    assert m.yes_ask == 0.339 and m.no_ask == pytest.approx(0.663)
    assert m.extra["tick_size"] == 0.001
    assert to_market({**LIVE_MARKET, "outcomes": "[\"Over\",\"Under\"]"}) is None
    assert to_market({**LIVE_MARKET, "status": "MARKET_STATUS_SUSPENDED"}) is None


def test_book_derives_no_side_from_yes_book():
    b = parse_book(LIVE_BOOK)
    assert b.yes_asks == [(0.339, 7.0), (0.342, 10.0)]
    assert b.no_asks == [(0.663, 4.0), (0.664, 1.0)]  # buy NO = sell YES into the bids
    assert b.no_bids[0] == (0.661, 7.0)


def test_fee_formula_matches_docs():
    # docs: 0.0695 * C * p * (1-p); 100-lot at 0.50 -> $1.74 (rounded up to the cent)
    assert polymarket_fee(100, 0.5, rate=0.0695) == 1.74
    assert polymarket_fee(0, 0.5, rate=0.0695) == 0.0


def test_us_fees_reduce_edge():
    pm = Book(yes_asks=[(0.40, 100)], no_asks=[(0.62, 100)])
    k = Book(yes_asks=[(0.60, 100)], no_asks=[(0.55, 100)])
    kw = dict(invert=False, min_edge=0.0, k_fee_rate=0.07, pm_fee_bps=0, max_contracts=100, max_usd=1000)
    free = find_opportunities("a", "b", pm, k, **kw)[0]
    paid = find_opportunities("a", "b", pm, k, pm_fee_rate=0.0695, **kw)[0]
    assert paid.fees == pytest.approx(free.fees + polymarket_fee(100, 0.40, rate=0.0695))
    assert paid.profit < free.profit


def _client():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    key = ed25519.Ed25519PrivateKey.generate()
    raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    return PolymarketUSClient(key_id="kid", secret_key=base64.b64encode(raw).decode()), key


def test_signature_matches_documented_scheme():
    c, key = _client()
    h = c.sign_headers("POST", "/v2/orders?x=1", timestamp_ms=1700000000000)
    key.public_key().verify(base64.b64decode(h["X-PM-Signature"]), b"1700000000000POST/v2/orders")
    assert h["X-PM-Access-Key"] == "kid" and h["X-PM-Timestamp"] == "1700000000000"


class _Resp:
    def __init__(self, body, status=200):
        self.status_code, self._b, self.text = status, body, json.dumps(body)

    def json(self):
        return self._b


@pytest.mark.parametrize("side,price,exp_side,exp_px,avg_yes,exp_avg", [
    ("yes", 0.339, "BID", "0.339", "0.3390", 0.339),
    ("no", 0.663, "ASK", "0.337", "0.3370", 0.663),   # buy NO @ .663 == sell YES @ .337
])
def test_buy_builds_v2_fok_order(monkeypatch, side, price, exp_side, exp_px, avg_yes, exp_avg):
    c, _ = _client()
    sent = {}

    def post(url, data=None, headers=None, timeout=None):
        sent.update(url=url, body=json.loads(data), headers=headers)
        return _Resp({"id": "o1", "executions": [
            {"type": "EXECUTION_TYPE_NEW", "order": {"state": "ORDER_STATE_NEW", "cumQuantity": "0"}},
            {"type": "EXECUTION_TYPE_FILL", "order": {"state": "ORDER_STATE_FILLED", "cumQuantity": "7",
                                                       "avgPx": {"value": avg_yes, "currency": "USD"}}}]})
    monkeypatch.setattr(c.session, "post", post)
    m = to_market(LIVE_MARKET)
    res = c.buy(m, side, price, 7)
    assert sent["url"] == "https://api.polymarket.us/v2/orders"
    assert sent["body"] == {"marketSlug": m.id, "side": exp_side, "price": {"value": exp_px, "currency": "USD"},
                            "quantity": "7", "time_in_force": "TIME_IN_FORCE_FILL_OR_KILL"}
    assert {"X-PM-Access-Key", "X-PM-Timestamp", "X-PM-Signature"} <= set(sent["headers"])
    assert res["filled"] == 7 and res["avg_price"] == pytest.approx(exp_avg)


def test_buy_killed_reports_zero(monkeypatch):
    c, _ = _client()
    monkeypatch.setattr(c.session, "post", lambda *a, **k: _Resp({"id": "o2", "executions": [
        {"type": "EXECUTION_TYPE_CANCELED", "order": {"state": "ORDER_STATE_CANCELED", "cumQuantity": "0"}}]}))
    assert c.buy(to_market(LIVE_MARKET), "yes", 0.339, 7)["filled"] == 0


def test_settlement_parsing(monkeypatch):
    c, _ = _client()
    seq = iter([_Resp({"code": 5}, 404), _Resp({"slug": "s", "settlement": 1}), _Resp({"slug": "s", "settlement": 0})])
    monkeypatch.setattr(c.session, "get", lambda *a, **k: next(seq))
    assert c.resolution("s") is None
    assert c.resolution("s") == "yes"
    assert c.resolution("s") == "no"


def test_too_generic_market_is_skipped():
    assert to_market({**LIVE_MARKET, "question": "Oklahoma St", "title": "Oklahoma St", "description": ""}) is None


def test_kalshi_short_title_keeps_event_context():
    from arbbot.kalshi import KalshiClient
    ev = {"title": "Oral Roberts at Oklahoma St. (W) Dec 1", "event_ticker": "KXNCAAWBGAME-26DEC01ORUOKST",
          "series_ticker": "KXNCAAWBGAME"}
    m = KalshiClient._to_market(ev, {"ticker": "T", "title": "Oklahoma St. wins", "status": "active"})
    assert m.text == "Oral Roberts at Oklahoma St. (W) Dec 1 — Oklahoma St. wins"
    long = KalshiClient._to_market(ev, {"ticker": "T", "title": "Will Oklahoma St. win the Big 12 title?", "status": "active"})
    assert long.text == "Will Oklahoma St. win the Big 12 title?"


def test_resolution_sentence_strips_qualifiers():
    from arbbot.polymarket_us import resolution_sentence
    d = ("If Marine Le Pen wins the 2027 French Presidential Election, including any potential runoff, "
         "this market will settle to Yes. Otherwise No.")
    assert resolution_sentence(d) == "If Marine Le Pen wins the 2027 French Presidential Election"


def test_rebate_counts_until_it_ends():
    from arbbot.arb import effective_pm_us_rate
    arb = {"polymarket_us_fee_rate": 0.0695, "polymarket_us_taker_rebate": 0.70, "polymarket_us_rebate_until": "2026-12-31"}
    assert effective_pm_us_rate(arb, today="2026-12-15") == pytest.approx(0.02085)
    assert effective_pm_us_rate(arb, today="2027-01-01") == pytest.approx(0.0695)
    assert effective_pm_us_rate({"polymarket_us_fee_rate": 0.0695}) == pytest.approx(0.0695)
