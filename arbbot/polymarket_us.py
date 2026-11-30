"""Polymarket US client (CFTC-regulated US exchange; the legal Polymarket for US residents).

Spec: https://docs.polymarket.us
  Public data:  https://gateway.polymarket.us  (no key)
  Trading:      https://api.polymarket.us      (Ed25519-signed: X-PM-Access-Key / X-PM-Timestamp / X-PM-Signature,
                                               signature = base64(ed25519.sign(f"{ts_ms}{METHOD}{path}")))

Each market is ONE instrument quoted on the YES book. Buying NO at price q is the same as selling
YES at 1 - q. Orders use v2: side BID (buy YES) / ASK (sell YES = buy NO), price always the YES price.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time

from .http import RateLimiter, make_session
from .models import Book, Market, parse_time

GATEWAY_URL = "https://gateway.polymarket.us"
API_URL = "https://api.polymarket.us"


def _amount(a) -> float | None:
    if isinstance(a, dict):
        a = a.get("value")
    try:
        return float(a)
    except (TypeError, ValueError):
        return None


def _jsonish(v) -> list:
    if isinstance(v, list):
        return v
    try:
        return json.loads(v) if v else []
    except (TypeError, ValueError):
        return []


def parse_book(payload: dict) -> Book:
    """The book is YES-only. NO asks come from YES bids (buy NO at 1-p == sell YES at p)."""
    md = payload.get("marketData") or {}
    bids = sorted(((_amount(e.get("px")), float(e.get("qty") or 0)) for e in md.get("bids") or []
                   if _amount(e.get("px")) is not None), key=lambda x: -x[0])
    offers = sorted(((_amount(e.get("px")), float(e.get("qty") or 0)) for e in md.get("offers") or []
                     if _amount(e.get("px")) is not None), key=lambda x: x[0])
    return Book(
        yes_asks=[(round(p, 4), q) for p, q in offers],
        no_asks=[(round(1 - p, 4), q) for p, q in bids],
        yes_bids=[(round(p, 4), q) for p, q in bids],
        no_bids=[(round(1 - p, 4), q) for p, q in offers],
    )


_SETTLE_RE = re.compile(r"(this market|the market|it|market)?\s*will settle to (yes|\$1(\.00)?)\s*(if|when)?", re.I)


def resolution_sentence(description: str) -> str:
    """First sentence of the rules with the settle-to-Yes boilerplate removed, e.g.
    'If the Chargers are the 2026 AFC West Champions, this market will settle to Yes.'
    -> 'If the Chargers are the 2026 AFC West Champions'."""
    first = re.split(r"(?<=[a-z0-9)])\.\s", (description or "").strip(), maxsplit=1)[0]
    first = _SETTLE_RE.sub(" ", first)
    # drop inner source clauses (", according to the Bloomberg Index,") but keep what follows ...
    first = re.sub(r",\s*(according to|as (reported|determined|published) by|per)\b[^,]*,", "", first, flags=re.I)
    # ... and trailing qualifiers ("..., including any potential runoff") that add misleading words
    first = re.split(r",\s*(including|excluding|regardless|whether|as determined|according to)\b", first, maxsplit=1, flags=re.I)[0]
    return re.sub(r"\s+", " ", first).strip(" ,.")


def to_market(m: dict) -> Market | None:
    outcomes = [str(o).lower() for o in _jsonish(m.get("outcomes"))]
    if sorted(outcomes) != ["no", "yes"]:
        return None  # Over/Under, spreads etc.: YES-side meaning is ambiguous -> skip
    if m.get("closed") or m.get("archived") or m.get("hidden") or m.get("active") is False:
        return None
    if str(m.get("status", "MARKET_STATUS_OPEN")) != "MARKET_STATUS_OPEN":
        return None
    question = (m.get("question") or "").strip()
    title = (m.get("title") or "").strip()
    text = question if not title or title.lower() in question.lower() else f"{question} — {title}"
    # Sports props/futures often have a generic question ("Deshaun Watson", "Ligue 1 Champion");
    # the real proposition is only in the rules text.
    rule = resolution_sentence(m.get("description") or "")
    if rule and (len(question) < 30 or question.lower() == title.lower() or "?" not in question):
        text = rule
    if len(re.findall(r"[A-Za-z0-9]+", text)) < 4:
        return None  # e.g. just "Oklahoma St": not enough information to match safely
    bid, ask = _amount(m.get("bestBidQuote")), _amount(m.get("bestAskQuote"))
    return Market(
        venue="polymarket_us",
        id=m["slug"],
        text=text,
        close_time=parse_time(m.get("endDate")),
        url=f"https://polymarket.us/event/{m['slug']}",
        yes_ask=ask,
        no_ask=round(1 - bid, 4) if bid is not None else None,
        volume=0.0,
        extra={
            "tick_size": float(m.get("orderPriceMinTickSize") or 0.01),
            "min_size": float(m.get("minimumTradeQty") or 1),
            "category": m.get("category"),
            "rules": (m.get("description") or "")[:600],
        },
    )


class PolymarketUSClient:
    venue = "polymarket_us"

    def __init__(self, key_id: str | None = None, secret_key: str | None = None):
        self.session = make_session()
        self.limiter = RateLimiter(per_second=20)  # documented limit: 25 req/s per IP
        self.key_id = key_id or os.getenv("POLYMARKET_KEY_ID")
        secret = secret_key or os.getenv("POLYMARKET_SECRET_KEY")
        self._key = None
        if secret:
            from cryptography.hazmat.primitives.asymmetric import ed25519
            self._key = ed25519.Ed25519PrivateKey.from_private_bytes(base64.b64decode(secret)[:32])

    # ---------------- auth ----------------
    @property
    def can_trade(self) -> bool:
        return bool(self.key_id and self._key)

    def sign_headers(self, method: str, path: str, timestamp_ms: int | None = None) -> dict:
        ts = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
        sig = self._key.sign(f"{ts}{method.upper()}{path.split('?')[0]}".encode())
        return {"X-PM-Access-Key": self.key_id, "X-PM-Timestamp": ts,
                "X-PM-Signature": base64.b64encode(sig).decode(), "Content-Type": "application/json"}

    def _get(self, base: str, path: str, params=None, auth=False, ok404=False):
        self.limiter.wait()
        headers = self.sign_headers("GET", path) if auth else {}
        r = self.session.get(base + path, params=params, headers=headers, timeout=20)
        if ok404 and r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise RuntimeError(f"Polymarket US GET {path} -> {r.status_code}: {r.text[:300]}")
        return r.json()

    # ---------------- market data ----------------
    def list_markets(self, limit: int = 25000) -> list[Market]:
        out, offset = [], 0
        while offset < limit:
            page = self._get(GATEWAY_URL, "/v1/markets", {"limit": 500, "offset": offset,
                                                          "active": "true", "closed": "false"})
            rows = page.get("markets") or []
            for m in rows:
                mk = to_market(m)
                if mk:
                    out.append(mk)
            offset += len(rows)
            if len(rows) < 500:
                break
        return out

    def orderbook(self, market: Market) -> Book:
        return parse_book(self._get(GATEWAY_URL, f"/v1/markets/{market.id}/book"))

    def resolution(self, slug: str) -> str | None:
        data = self._get(GATEWAY_URL, f"/v1/markets/{slug}/settlement", ok404=True)
        if not data or data.get("settlement") is None:
            return None
        v = float(data["settlement"])
        return "yes" if v >= 0.99 else "no" if v <= 0.01 else None

    # ---------------- trading ----------------
    def balance(self) -> float:
        data = self._get(API_URL, "/v1/account/balances", auth=True)
        for b in data.get("balances") or []:
            if b.get("currency", "USD") == "USD":
                return float(b.get("buyingPower") or b.get("currentBalance") or 0)
        return 0.0

    def buy(self, market: Market, side: str, price: float, size: float) -> dict:
        """Fill-or-kill buy of `side` ('yes'|'no') at `price` (that side's price) or better.
        Returns {'filled': contracts, 'avg_price': side price, 'raw': response}."""
        return self._order(market, side, "buy", price, size, "TIME_IN_FORCE_FILL_OR_KILL")

    def sell(self, market: Market, side: str, price: float, size: float) -> dict:
        """Immediate-or-cancel sale of a held `side` at `price` (that side's price) or better.
        Selling YES = ASK on the YES book; selling NO = buying YES back (BID at 1 - price)."""
        return self._order(market, side, "sell", price, size, "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL")

    def _order(self, market: Market, side: str, action: str, price: float, size: float, tif: str) -> dict:
        if not self.can_trade:
            raise RuntimeError("Polymarket US credentials missing (POLYMARKET_KEY_ID / POLYMARKET_SECRET_KEY)")
        tick = market.extra.get("tick_size", 0.01)
        decimals = max(2, len(f"{tick:.6f}".rstrip("0").split(".")[1]))
        yes_px = price if side == "yes" else 1 - price  # always quoted on the YES book
        buy_yes = (side == "yes") == (action == "buy")
        body = {
            "marketSlug": market.id,
            "side": "BID" if buy_yes else "ASK",
            "price": {"value": f"{yes_px:.{decimals}f}", "currency": "USD"},
            "quantity": str(int(size)),
            "time_in_force": tif,
        }
        path = "/v2/orders"
        self.limiter.wait()
        r = self.session.post(API_URL + path, data=json.dumps(body), headers=self.sign_headers("POST", path), timeout=20)
        if r.status_code >= 400:
            raise RuntimeError(f"Polymarket US order -> {r.status_code}: {r.text[:300]}")
        resp = r.json()
        order = None
        for ex in resp.get("executions") or []:
            order = ex.get("order") or order
        if resp.get("pending") or order is None:
            time.sleep(1.0)
            order = (self._get(API_URL, f"/v2/order/{resp['id']}", auth=True) or {}).get("order") or {}
        filled = float(order.get("cumQuantity") or 0)
        avg_yes = _amount(order.get("avgPx")) or 0.0
        avg = avg_yes if side == "yes" else (1 - avg_yes if avg_yes else 0.0)
        return {"filled": filled, "avg_price": avg, "raw": {"id": resp.get("id"), "state": order.get("state")}}

    # ---------------- resting (maker) orders ----------------
    def place_resting(self, market: Market, side: str, price: float, size: int, ttl_seconds: int = 180) -> dict:
        """Post-only order to BUY `side` at `price` that expires by itself after `ttl_seconds`
        (good-till-date), so nothing is left on the book if the bot stops. Makers pay no fee."""
        if not self.can_trade:
            raise RuntimeError("Polymarket US credentials missing (POLYMARKET_KEY_ID / POLYMARKET_SECRET_KEY)")
        tick = market.extra.get("tick_size", 0.01)
        decimals = max(2, len(f"{tick:.6f}".rstrip("0").split(".")[1]))
        yes_px = price if side == "yes" else 1 - price
        body = {
            "marketSlug": market.id,
            "side": "BID" if side == "yes" else "ASK",
            "price": {"value": f"{yes_px:.{decimals}f}", "currency": "USD"},
            "quantity": str(int(size)),
            "time_in_force": "TIME_IN_FORCE_GOOD_TILL_DATE",
            "expiration_time_ms": int((time.time() + ttl_seconds) * 1000),
            "post_only": True,
        }
        path = "/v2/orders"
        self.limiter.wait()
        r = self.session.post(API_URL + path, data=json.dumps(body), headers=self.sign_headers("POST", path), timeout=20)
        if r.status_code >= 400:
            raise RuntimeError(f"Polymarket US resting order -> {r.status_code}: {r.text[:300]}")
        resp = r.json()
        filled = 0.0
        for ex in resp.get("executions") or []:
            filled = max(filled, float((ex.get("order") or {}).get("cumQuantity") or 0))
        return {"order_id": resp.get("id"), "filled": filled}

    def order_filled(self, order_id: str) -> tuple[float, bool]:
        o = (self._get(API_URL, f"/v2/order/{order_id}", auth=True) or {}).get("order") or {}
        state = str(o.get("state", ""))
        return float(o.get("cumQuantity") or 0), state in ("ORDER_STATE_NEW", "ORDER_STATE_PARTIALLY_FILLED",
                                                           "ORDER_STATE_PENDING_NEW", "ORDER_STATE_PENDING_REPLACE")

    def cancel(self, order_id: str, market_slug: str) -> None:
        path = f"/v1/order/{order_id}/cancel"
        self.limiter.wait()
        r = self.session.post(API_URL + path, data=json.dumps({"marketSlug": market_slug}),
                              headers=self.sign_headers("POST", path), timeout=20)
        if r.status_code >= 400 and r.status_code != 404:
            raise RuntimeError(f"Polymarket US cancel -> {r.status_code}: {r.text[:200]}")
