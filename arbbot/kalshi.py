"""Kalshi Trade API v2 client: market data (public) and orders (RSA-PSS signed)."""
from __future__ import annotations

import base64
import os
import time
import uuid

from .http import RateLimiter, make_session
from .models import Book, Ladder, Market, parse_time

BASE_URL = "https://api.elections.kalshi.com"
API_PREFIX = "/trade-api/v2"


def _dollars(cents_or_dollars, dollars_field=None) -> float | None:
    """Kalshi returns prices as integer cents (old) or '0.4500' strings (new)."""
    if dollars_field not in (None, ""):
        try:
            return float(dollars_field)
        except (TypeError, ValueError):
            pass
    if cents_or_dollars in (None, ""):
        return None
    try:
        return float(cents_or_dollars) / 100.0
    except (TypeError, ValueError):
        return None


def parse_orderbook(payload: dict) -> Book:
    """Kalshi books list BIDS only. Buying YES at p == selling NO at 1-p, so
    YES asks are derived from NO bids and vice versa."""
    ob = payload.get("orderbook") or payload.get("orderbook_fp") or {}

    def side(name: str) -> Ladder:
        rows = ob.get(f"{name}_dollars")
        if rows:
            return [(round(float(p), 4), float(q)) for p, q in rows]
        return [(round(float(p) / 100.0, 4), float(q)) for p, q in (ob.get(name) or [])]

    yes_bids = sorted(side("yes"), key=lambda x: -x[0])
    no_bids = sorted(side("no"), key=lambda x: -x[0])
    yes_asks = [(round(1 - p, 4), q) for p, q in no_bids]   # ascending price
    no_asks = [(round(1 - p, 4), q) for p, q in yes_bids]
    return Book(yes_asks=yes_asks, no_asks=no_asks, yes_bids=yes_bids, no_bids=no_bids)


class KalshiClient:
    def __init__(self, key_id: str | None = None, private_key_pem: str | None = None,
                 base_url: str = BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.session = make_session()
        self.limiter = RateLimiter(per_second=5)  # basic tier ~10-20 reads/s; stay well under
        self.key_id = key_id or os.getenv("KALSHI_API_KEY_ID")
        pem = private_key_pem or os.getenv("KALSHI_PRIVATE_KEY")
        key_file = os.getenv("KALSHI_PRIVATE_KEY_FILE")
        if not pem and key_file and os.path.exists(key_file):
            with open(key_file) as f:
                pem = f.read()
        self._private_key = None
        if pem:
            from cryptography.hazmat.primitives import serialization
            self._private_key = serialization.load_pem_private_key(pem.replace("\\n", "\n").encode(), password=None)

    # ---------- auth ----------
    @property
    def can_trade(self) -> bool:
        return bool(self.key_id and self._private_key)

    def sign_headers(self, method: str, path: str, timestamp_ms: int | None = None) -> dict:
        """Kalshi signs `timestamp + METHOD + path` (path without query string)."""
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        ts = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
        msg = (ts + method.upper() + path.split("?")[0]).encode()
        from cryptography.hazmat.primitives.asymmetric import ed25519
        if isinstance(self._private_key, ed25519.Ed25519PrivateKey):
            sig = self._private_key.sign(msg)  # Kalshi accepts Ed25519 keys too
        else:
            sig = self._private_key.sign(
                msg,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256(),
            )
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        }

    def _request(self, method: str, endpoint: str, params=None, json=None, auth=False) -> dict:
        self.limiter.wait()
        path = API_PREFIX + endpoint
        headers = self.sign_headers(method, path) if auth else {}
        r = self.session.request(method, self.base_url + path, params=params, json=json,
                                 headers=headers, timeout=20)
        if r.status_code >= 400:
            raise RuntimeError(f"Kalshi {method} {endpoint} -> {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else {}

    # ---------- market data ----------
    def list_markets(self, max_pages: int = 10) -> list[Market]:
        markets: list[Market] = []
        cursor = None
        for _ in range(max_pages):
            params = {"status": "open", "with_nested_markets": "true", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            data = self._request("GET", "/events", params=params)
            for ev in data.get("events") or []:
                if str(ev.get("event_ticker", "")).startswith("KXMVE"):
                    continue  # multivariate parlay combos — not matchable
                for m in ev.get("markets") or []:
                    mk = self._to_market(ev, m)
                    if mk:
                        markets.append(mk)
            cursor = data.get("cursor")
            if not cursor:
                break
        return markets

    @staticmethod
    def _to_market(ev: dict, m: dict) -> Market | None:
        if m.get("status") not in (None, "active", "open"):
            return None
        title = (m.get("title") or "").strip()
        sub = (m.get("yes_sub_title") or m.get("subtitle") or "").strip()
        ev_title = (ev.get("title") or "").strip()
        if title and title.lower() != ev_title.lower() and len(title.split()) >= 5:
            # market title is already its own specific question
            text = title if not sub or sub.lower() in title.lower() else f"{title} — {sub}"
        elif title and title.lower() != ev_title.lower():
            # short titles ("Oklahoma St. wins") need the event for context (opponent, date)
            text = f"{ev_title} — {title}"
        else:
            text = f"{ev_title} — {sub}" if sub and sub.lower() not in ev_title.lower() else ev_title
        series = (ev.get("series_ticker") or ev.get("event_ticker") or "").lower()
        return Market(
            venue="kalshi",
            id=m["ticker"],
            text=text,
            close_time=parse_time(m.get("close_time") or m.get("expiration_time")),
            url=f"https://kalshi.com/markets/{series}" if series else "https://kalshi.com/markets",
            yes_ask=_dollars(m.get("yes_ask"), m.get("yes_ask_dollars")),
            no_ask=_dollars(m.get("no_ask"), m.get("no_ask_dollars")),
            volume=float(m.get("volume") or m.get("volume_fp") or 0),
            extra={"event_ticker": ev.get("event_ticker"), "rules": (m.get("rules_primary") or "")[:600],
                   "category": ev.get("category") or "", "series": ev.get("series_ticker") or "",
                   "yes_bid": _dollars(m.get("yes_bid"), m.get("yes_bid_dollars"))},
        )

    def orderbook(self, ticker: str) -> Book:
        return parse_orderbook(self._request("GET", f"/markets/{ticker}/orderbook"))

    def get_market(self, ticker: str) -> dict:
        return self._request("GET", f"/markets/{ticker}").get("market") or {}

    def resolution(self, ticker: str) -> str | None:
        """'yes' / 'no' once settled, else None."""
        m = self.get_market(ticker)
        res = str(m.get("result") or "").lower()
        return res if res in ("yes", "no") else None

    # ---------- trading ----------
    def balance(self) -> float:
        data = self._request("GET", "/portfolio/balance", auth=True)
        if data.get("balance_dollars") not in (None, ""):
            return float(data["balance_dollars"])
        return float(data.get("balance", 0)) / 100.0

    def place_order(self, ticker: str, side: str, action: str, count: int, price: float,
                    time_in_force: str = "fill_or_kill") -> dict:
        """Create Order V2 (POST /portfolio/events/orders; the v1 endpoint returns 410 Gone).

        V2 quotes everything on the YES book: `bid` buys YES, `ask` sells YES (== buys NO at 1-price).
        Here `side` ('yes'|'no') and `price` (that side's price, dollars) keep the bot's view;
        they are translated to the YES book. Selling uses reduce_only (needs immediate_or_cancel)."""
        if not self.can_trade:
            raise RuntimeError("Kalshi credentials missing (KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY)")
        buy_yes = (side == "yes") == (action == "buy")
        yes_px = price if side == "yes" else 1 - price
        yes_px = min(0.9999, max(0.0001, yes_px))
        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "side": "bid" if buy_yes else "ask",
            "count": f"{float(count):.2f}",
            "price": f"{yes_px:.4f}",
            "time_in_force": time_in_force,
            "self_trade_prevention_type": "taker_at_cross",
        }
        if action == "sell":
            body["reduce_only"] = True
            body["time_in_force"] = "immediate_or_cancel"
        return self._request("POST", "/portfolio/events/orders", json=body, auth=True)

    @staticmethod
    def filled_count(order: dict) -> float:
        """V2 response: fill_count is a fixed-point string like '10.00'."""
        try:
            return float(order.get("fill_count") or 0)
        except (TypeError, ValueError):
            return 0.0

    # ---------- resting (maker) orders ----------
    def place_resting(self, ticker: str, side: str, price: float, count: int, ttl_seconds: int = 180) -> dict:
        """Post-only order to BUY `side` at `price`, resting on the book. It expires by itself after
        `ttl_seconds`, so nothing is left behind if the bot stops. Returns {'order_id', 'filled'}."""
        if not self.can_trade:
            raise RuntimeError("Kalshi credentials missing (KALSHI_API_KEY_ID / KALSHI_PRIVATE_KEY)")
        yes_px = price if side == "yes" else 1 - price
        body = {
            "ticker": ticker,
            "client_order_id": str(uuid.uuid4()),
            "side": "bid" if side == "yes" else "ask",
            "count": f"{float(count):.2f}",
            "price": f"{min(0.9999, max(0.0001, yes_px)):.4f}",
            "time_in_force": "good_till_canceled",
            "expiration_time": int(time.time()) + int(ttl_seconds),
            "post_only": True,
            "self_trade_prevention_type": "maker",
        }
        r = self._request("POST", "/portfolio/events/orders", json=body, auth=True)
        return {"order_id": r.get("order_id"), "filled": self.filled_count(r)}

    def order_filled(self, order_id: str) -> tuple[float, bool]:
        """(contracts filled so far, still resting?)"""
        o = self._request("GET", f"/portfolio/orders/{order_id}", auth=True).get("order") or {}
        filled = float(o.get("fill_count_fp") or o.get("fill_count") or 0)
        return filled, str(o.get("status", "")).lower() == "resting"

    def cancel(self, order_id: str, ticker: str) -> None:
        try:
            self._request("DELETE", f"/portfolio/events/orders/{order_id}", params={"market_ticker": ticker}, auth=True)
        except RuntimeError as e:
            if "404" not in str(e):  # already filled, expired or cancelled
                raise

    def orderbooks(self, tickers: list[str]) -> dict[str, Book]:
        """Up to 100 order books per request (GET /markets/orderbooks), instead of one call each."""
        out: dict[str, Book] = {}
        for i in range(0, len(tickers), 100):
            chunk = tickers[i:i + 100]
            data = self._request("GET", "/markets/orderbooks", params={"tickers": chunk})
            for ob in data.get("orderbooks") or []:
                out[ob["ticker"]] = parse_orderbook({"orderbook_fp": ob.get("orderbook_fp") or {}})
        return out
