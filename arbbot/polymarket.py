"""Polymarket client: Gamma API (market list), CLOB (order books), py-clob-client (orders)."""
from __future__ import annotations

import json
import os

from .http import RateLimiter, make_session
from .models import Book, Market, parse_time

GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"


def _jsonish(v) -> list:
    if isinstance(v, list):
        return v
    if isinstance(v, str) and v:
        try:
            return json.loads(v)
        except ValueError:
            return []
    return []


def _f(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def parse_book(payload: dict) -> tuple[list, list]:
    """Return (asks ascending, bids descending) as [(price, size)]."""
    asks = sorted(((float(a["price"]), float(a["size"])) for a in payload.get("asks") or []), key=lambda x: x[0])
    bids = sorted(((float(b["price"]), float(b["size"])) for b in payload.get("bids") or []), key=lambda x: -x[0])
    return asks, bids


def to_market(m: dict) -> Market | None:
    outcomes = [str(o).lower() for o in _jsonish(m.get("outcomes"))]
    tokens = _jsonish(m.get("clobTokenIds"))
    if outcomes != ["yes", "no"] or len(tokens) != 2:
        return None
    if m.get("enableOrderBook") is False or m.get("closed") or m.get("acceptingOrders") is False:
        return None
    prices = [_f(p) for p in _jsonish(m.get("outcomePrices"))]
    best_ask = _f(m.get("bestAsk"))
    question = (m.get("question") or "").strip()
    group = (m.get("groupItemTitle") or "").strip()
    text = question if not group or group.lower() in question.lower() else f"{question} — {group}"
    return Market(
        venue="polymarket",
        id=m.get("slug") or m.get("conditionId"),
        text=text,
        close_time=parse_time(m.get("endDate") or m.get("endDateIso")),
        url=f"https://polymarket.com/market/{m.get('slug')}",
        yes_ask=best_ask if best_ask is not None else (prices[0] if prices else None),
        no_ask=(1 - _f(m.get("bestBid"))) if _f(m.get("bestBid")) is not None else (prices[1] if len(prices) > 1 else None),
        volume=_f(m.get("volumeNum") or m.get("volume"), 0.0),
        extra={
            "yes_token": str(tokens[0]),
            "no_token": str(tokens[1]),
            "condition_id": m.get("conditionId"),
            "neg_risk": bool(m.get("negRisk")),
            "tick_size": _f(m.get("orderPriceMinTickSize"), 0.01),
            "min_size": _f(m.get("orderMinSize"), 5.0),
            "rules": (m.get("description") or "")[:600],
        },
    )


class PolymarketClient:
    venue = "polymarket"

    def __init__(self):
        self.session = make_session()
        self.limiter = RateLimiter(per_second=8)
        self._clob = None

    def _get(self, url: str, params=None):
        self.limiter.wait()
        r = self.session.get(url, params=params, timeout=20)
        r.raise_for_status()
        return r.json()

    # ---------- market data ----------
    def list_markets(self, limit: int = 500) -> list[Market]:
        out: list[Market] = []
        offset = 0
        while offset < limit:
            page = self._get(f"{GAMMA_URL}/markets", {
                "active": "true", "closed": "false", "limit": min(100, limit - offset),
                "offset": offset, "order": "volume24hr", "ascending": "false",
            })
            rows = page if isinstance(page, list) else page.get("data", [])
            if not rows:
                break
            for m in rows:
                mk = to_market(m)
                if mk:
                    out.append(mk)
            offset += len(rows)
        return out

    def orderbook(self, market: Market) -> Book:
        yes_asks, yes_bids = parse_book(self._get(f"{CLOB_URL}/book", {"token_id": market.extra["yes_token"]}))
        no_asks, no_bids = parse_book(self._get(f"{CLOB_URL}/book", {"token_id": market.extra["no_token"]}))
        return Book(yes_asks=yes_asks, no_asks=no_asks, yes_bids=yes_bids, no_bids=no_bids)

    def resolution(self, slug: str) -> str | None:
        rows = self._get(f"{GAMMA_URL}/markets", {"slug": slug})
        rows = rows if isinstance(rows, list) else rows.get("data", [])
        if not rows:
            return None
        m = rows[0]
        if not m.get("closed"):
            return None
        prices = [_f(p, 0) for p in _jsonish(m.get("outcomePrices"))]
        if len(prices) == 2:
            if prices[0] >= 0.99:
                return "yes"
            if prices[1] >= 0.99:
                return "no"
        return None

    # ---------- trading ----------
    @property
    def can_trade(self) -> bool:
        return bool(os.getenv("POLY_PRIVATE_KEY"))

    def _client(self):
        if self._clob is None:
            try:
                from py_clob_client.client import ClobClient
            except ImportError as e:
                raise RuntimeError("Live Polymarket trading needs `pip install py-clob-client`") from e
            key = os.getenv("POLY_PRIVATE_KEY")
            if not key:
                raise RuntimeError("POLY_PRIVATE_KEY not set")
            kwargs = {"key": key, "chain_id": 137}
            if os.getenv("POLY_FUNDER"):
                kwargs["funder"] = os.getenv("POLY_FUNDER")
                kwargs["signature_type"] = int(os.getenv("POLY_SIGNATURE_TYPE", "1"))
            c = ClobClient(CLOB_URL, **kwargs)
            c.set_api_creds(c.create_or_derive_api_creds())
            self._clob = c
        return self._clob

    def place_order(self, token_id: str, side: str, price: float, size: float,
                    neg_risk: bool = False, tick_size: float = 0.01) -> dict:
        """Fill-or-kill limit order. side: 'BUY'|'SELL'. Returns {'filled': size or 0, 'raw': resp}."""
        from py_clob_client.clob_types import OrderArgs, OrderType, PartialCreateOrderOptions
        from py_clob_client.order_builder.constants import BUY, SELL

        c = self._client()
        args = OrderArgs(token_id=token_id, price=round(price, 3), size=float(size),
                         side=BUY if side.upper() == "BUY" else SELL)
        opts = PartialCreateOrderOptions(neg_risk=neg_risk, tick_size=str(tick_size))
        signed = c.create_order(args, opts)
        resp = c.post_order(signed, OrderType.FOK) or {}
        ok = bool(resp.get("success")) and str(resp.get("status", "")).lower() in ("matched", "filled", "")
        return {"filled": float(size) if ok and not resp.get("errorMsg") else 0.0, "raw": resp}

    def buy(self, market: Market, side: str, price: float, size: float) -> dict:
        """Common interface: FOK buy of `side` ('yes'|'no') at `price` or better."""
        token = market.extra["yes_token"] if side == "yes" else market.extra["no_token"]
        res = self.place_order(token, "BUY", price, size, neg_risk=market.extra.get("neg_risk", False),
                               tick_size=market.extra.get("tick_size", 0.01))
        res.setdefault("avg_price", price)
        return res
