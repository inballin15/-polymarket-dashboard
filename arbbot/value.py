"""Value trading: buy markets priced clearly below an independent fair price.

Unlike arbitrage, the fair price comes from OUTSIDE the prediction markets:
  * crypto  - Kalshi's Bitcoin/Ethereum price markets ("$68,750 or above at 5pm") priced from the
              live Coinbase price and recent volatility (lognormal model, like options pricing);
  * sports  - game winners priced from sportsbook consensus odds with the bookmaker margin removed
              (Pinnacle preferred). Sportsbooks react to injury/lineup news within minutes, so this
              catches moments like a star being ruled out before the prediction market adjusts.
These are bets, not locked-in profit: small sizes, stop-losses, and real money only after the
strategy proves itself in practice (same gate as quick trades).
"""
from __future__ import annotations

import math
import statistics
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .http import RateLimiter, make_session
from .kalshi import BASE_URL, API_PREFIX
from .models import now_utc, parse_time

COINBASE = "https://api.exchange.coinbase.com"
ODDS_API = "https://api.the-odds-api.com/v4"


ASSET_PREFIX = {"KXBTC": "BTC", "KXETH": "ETH", "KXSOL": "SOL", "KXXRP": "XRP", "KXDOGE": "DOGE"}


def asset_for(ticker: str) -> str | None:
    """Kalshi crypto ticker -> coin symbol (longest matching prefix)."""
    for prefix in sorted(ASSET_PREFIX, key=len, reverse=True):
        if ticker.startswith(prefix):
            return ASSET_PREFIX[prefix]
    return None


def norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


@dataclass
class ValueSignal:
    source: str          # "crypto" | "sports"
    market_id: str       # Kalshi ticker
    side: str            # "yes" | "no"
    ask: float
    depth: float
    fair: float          # fair price of that side
    edge: float          # fair - ask - fees, per contract
    title: str
    exit_by: str | None  # sell by then (e.g. before tip-off); None = may hold to settlement
    event: str
    bid: float = 0.0     # what it could be sold for at entry (stop-loss baseline)
    feat: dict | None = None  # what the market looked like at entry (the learner looks for losing patterns)


# ---------------------------------------------------------------- crypto
class CryptoPricer:
    def __init__(self):
        self.session = make_session()
        self.limiter = RateLimiter(per_second=5)
        self._vol: dict[str, tuple[float, float]] = {}
        self.sources: dict[str, int] = {}  # how many exchanges agreed on the last price

    def _get(self, path, params=None):
        self.limiter.wait()
        r = self.session.get(COINBASE + path, params=params, timeout=15)
        r.raise_for_status()
        return r.json()

    def _coinbase(self, a):
        t = self._get(f"/products/{a}-USD/ticker")
        return (float(t["bid"]) + float(t["ask"])) / 2

    def _kraken(self, a):
        pair = {"BTC": "XBTUSD", "DOGE": "XDGUSD"}.get(a, a + "USD")
        r = self.session.get("https://api.kraken.com/0/public/Ticker", params={"pair": pair}, timeout=5).json()
        t = next(iter(r["result"].values()))
        return (float(t["b"][0]) + float(t["a"][0])) / 2

    def _bitstamp(self, a):
        t = self.session.get(f"https://www.bitstamp.net/api/v2/ticker/{a.lower()}usd/", timeout=5).json()
        return (float(t["bid"]) + float(t["ask"])) / 2

    def _gemini(self, a):
        t = self.session.get(f"https://api.gemini.com/v1/pubticker/{a.lower()}usd", timeout=5).json()
        return (float(t["bid"]) + float(t["ask"])) / 2

    def spot(self, asset: str) -> float:
        """Median price across the big US exchanges, like the index Kalshi settles on
        (CF Benchmarks averages Coinbase, Kraken, Bitstamp, Gemini and others). Coinbase alone if
        the others don't answer."""
        prices = []
        down = self.__dict__.setdefault("_down", {})
        for f in (self._coinbase, self._kraken, self._bitstamp, self._gemini):
            name = getattr(f, "__name__", str(f))
            if time.time() < down.get(name, 0):
                continue  # failed recently: don't slow every scan waiting on it
            try:
                x = f(asset)
                if x > 0:
                    prices.append(x)
            except Exception:
                down[name] = time.time() + 600
        if not prices:
            return self._coinbase(asset)  # raise the real error
        prices.sort()
        mid = statistics.median(prices)
        good = [x for x in prices if abs(x / mid - 1) < 0.01] or prices  # drop a broken quote
        self.sources[asset] = len(good)
        return statistics.median(good)

    def implied_vol(self, asset: str) -> float | None:
        """What option traders expect (Deribit DVOL index, BTC/ETH only). None when unavailable."""
        if asset not in ("BTC", "ETH"):
            return None
        cached = self._vol.get("iv:" + asset)
        if cached and (now_utc().timestamp() - cached[1]) < 600:
            return cached[0]
        try:
            end = int(now_utc().timestamp() * 1000)
            r = self.session.get("https://www.deribit.com/api/v2/public/get_volatility_index_data", timeout=10,
                                 params={"currency": asset, "resolution": 3600, "start_timestamp": end - 6 * 3600_000,
                                         "end_timestamp": end})
            rows = (r.json().get("result") or {}).get("data") or []
            iv = float(rows[-1][4]) / 100 if rows else None
        except Exception:
            iv = None
        self._vol["iv:" + asset] = (iv, now_utc().timestamp())
        return iv

    def short_vol(self, asset: str) -> float | None:
        """Volatility of the last 2 hours of 1-minute moves (what matters for markets closing soon)."""
        cached = self._vol.get("sv:" + asset)
        if cached and (now_utc().timestamp() - cached[1]) < 120:
            return cached[0]
        try:
            closes = [c[4] for c in reversed(self._get(f"/products/{asset}-USD/candles", {"granularity": 60})[:120])]
            rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
            sv = statistics.pstdev(rets) * math.sqrt(60 * 24 * 365) if len(rets) > 30 else None
        except Exception:
            sv = None
        self._vol["sv:" + asset] = (sv, now_utc().timestamp())
        return sv

    def vol_for(self, asset: str, floor: float, minutes_left: float) -> float:
        """Blend: recent realized moves + option traders' expectation; short-term moves for soon-closing markets."""
        rv = self.annual_vol(asset, floor)
        iv = self.implied_vol(asset)
        vol = 0.5 * rv + 0.5 * iv if iv else rv
        if minutes_left < 120:
            sv = self.short_vol(asset)
            if sv:
                vol = 0.6 * sv + 0.4 * vol
        return max(vol, floor)

    def annual_vol(self, asset: str, floor: float) -> float:
        """Realized volatility from the last ~3 days of hourly candles (cached 10 min)."""
        cached = self._vol.get(asset)
        if cached and (now_utc().timestamp() - cached[1]) < 600:
            return max(cached[0], floor)
        candles = self._get(f"/products/{asset}-USD/candles", {"granularity": 3600})[:72]
        closes = [c[4] for c in reversed(candles)]
        rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
        vol = statistics.pstdev(rets) * math.sqrt(24 * 365) if len(rets) > 10 else floor
        self._vol[asset] = (vol, now_utc().timestamp())
        return max(vol, floor)


# Crypto jumps more often than a plain bell curve assumes: mix a calm regime with a wild one
# (same overall variance: 0.8*0.8^2 + 0.2*1.6^2 = 1.02), which fattens the tails.
REGIMES = ((0.8, 0.8), (0.2, 1.6))
SETTLE_AVG_SECONDS = 60  # Kalshi settles crypto on an average of the last minute, not one tick


def prob_above(spot: float, strike: float, vol: float, years: float) -> float:
    # averaging over the last minute removes about a third of that minute's randomness
    years -= (SETTLE_AVG_SECONDS / 3) / (365 * 24 * 3600)
    if years <= 0:
        return 1.0 if spot > strike else 0.0
    p = 0.0
    for w, k in REGIMES:
        s = vol * k
        d2 = (math.log(spot / strike) - 0.5 * s * s * years) / (s * math.sqrt(years))
        p += w * norm_cdf(d2)
    return p


def crypto_fair_yes(m: dict, spot: float, vol: float, now: datetime) -> float | None:
    """Fair YES price for a Kalshi crypto market from its strike(s) and close time."""
    close = parse_time(m.get("close_time"))
    if not close:
        return None
    years = (close - now).total_seconds() / (365 * 24 * 3600)
    lo, hi, kind = m.get("floor_strike"), m.get("cap_strike"), m.get("strike_type")
    if kind in ("greater", "greater_or_equal") and lo:
        return prob_above(spot, float(lo), vol, years)
    if kind == "less" and hi:
        return 1 - prob_above(spot, float(hi), vol, years)
    if kind == "between" and lo and hi:
        return prob_above(spot, float(lo), vol, years) - prob_above(spot, float(hi), vol, years)
    return None


# ---------------------------------------------------------------- sports
def devig(prices: dict[str, float]) -> dict[str, float]:
    """Decimal odds -> probabilities with the bookmaker's margin removed."""
    inv = {k: 1 / v for k, v in prices.items() if v and v > 1}
    total = sum(inv.values())
    return {k: x / total for k, x in inv.items()} if total else {}


def consensus(game: dict) -> dict[str, float]:
    """Fair win probability per team: Pinnacle if available, otherwise the median of all books."""
    per_book = []
    for bk in game.get("bookmakers") or []:
        for mk in bk.get("markets") or []:
            if mk.get("key") != "h2h":
                continue
            p = devig({o["name"]: float(o["price"]) for o in mk.get("outcomes") or []})
            if len(p) == 2:
                if bk.get("key") == "pinnacle":
                    return p
                per_book.append(p)
    if not per_book:
        return {}
    teams = per_book[0].keys()
    return {t: statistics.median(b.get(t, 0) for b in per_book) for t in teams}


def team_matches(kalshi_label: str, full_name: str) -> bool:
    """'Milwaukee' ~ 'Milwaukee Bucks'; 'Los Angeles R' ~ 'Los Angeles Rams'; 'New York J' ~ 'New York Jets'."""
    k = kalshi_label.lower().replace(".", "").split()
    f = full_name.lower().replace(".", "").split()
    if not k:
        return False
    if len(k[-1]) == 1:  # city + nickname initial
        city, initial = k[:-1], k[-1]
        return f[:len(city)] == city and len(f) > len(city) and f[len(city)].startswith(initial)
    return f[:len(k)] == k or " ".join(k) in " ".join(f)


class OddsFeed:
    def __init__(self, api_key: str):
        self.key = api_key
        self.session = make_session()

    remaining: float | None = None   # credits left this month (from the API's response headers)

    def games(self, sport: str, regions: str = "us,eu") -> list[dict]:
        """Odds for upcoming games: costs 1 credit per region."""
        r = self.session.get(f"{ODDS_API}/sports/{sport}/odds", timeout=20, params={
            "apiKey": self.key, "regions": regions, "markets": "h2h", "oddsFormat": "decimal"})
        r.raise_for_status()
        try:
            self.remaining = float(r.headers.get("x-requests-remaining"))
        except (TypeError, ValueError):
            pass
        return r.json()

    def upcoming(self, sport: str) -> list[dict]:
        """Scheduled games without odds: FREE (doesn't use credits). Used to skip sports with no games soon."""
        r = self.session.get(f"{ODDS_API}/sports/{sport}/events", timeout=20, params={"apiKey": self.key})
        r.raise_for_status()
        return r.json()


def poll_due(last_at, now, remaining: float | None, n_sports: int, min_minutes: float) -> bool:
    """Spread the monthly credits evenly: with R credits left and D days to go, poll about R/(n*D) times a day."""
    if not last_at:
        return True
    gap = (now - last_at).total_seconds() / 60
    if remaining is not None and remaining < n_sports + 5:
        return False  # out of credits until the month resets
    if remaining is None or n_sports == 0:
        return gap >= min_minutes
    nxt = (now.replace(day=28) + timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    minutes_left = max(60.0, (nxt - now).total_seconds() / 60)
    polls_affordable = max(1.0, (remaining - 5) / n_sports)
    return gap >= max(min_minutes, minutes_left / polls_affordable)


def history_rows(sport: str, games: list[dict], at: str) -> list[dict]:
    """Compact snapshot of every bookmaker's price for each game (our own odds history)."""
    out = []
    for g in games:
        books = {}
        for bk in g.get("bookmakers") or []:
            for mk in bk.get("markets") or []:
                if mk.get("key") == "h2h":
                    books[bk["key"]] = {o["name"]: o["price"] for o in mk.get("outcomes") or []}
        out.append({"type": "odds", "at": at, "sport": sport, "id": g.get("id"), "start": g.get("commence_time"),
                    "home": g.get("home_team"), "away": g.get("away_team"),
                    "fair": {k: round(v, 4) for k, v in consensus(g).items()}, "books": books})
    return out


# ---------------------------------------------------------------- shared
def side_signals(source: str, market_id: str, fair_yes: float, book, fee_fn, cfg: dict, title: str,
                 exit_by: str | None, event: str) -> list[ValueSignal]:
    """Buy YES if it's cheap vs fair, or NO if NO is cheap vs (1 - fair)."""
    out = []
    lo, hi = cfg.get("min_fair", 0.10), cfg.get("max_fair", 0.90)
    for side, fair in (("yes", fair_yes), ("no", 1 - fair_yes)):
        asks = book.yes_asks if side == "yes" else book.no_asks
        if not asks or not (lo <= fair <= hi):
            continue  # extreme odds: models are least reliable there
        ask, depth = asks[0]
        bids = book.yes_bids if side == "yes" else book.no_bids
        if not bids or ask - bids[0][0] > cfg.get("max_entry_spread", 0.06):
            continue  # thin market: it would show a big "loss" the moment we buy
        # buying and (usually) selling again before settlement: count two fees
        edge = fair - ask - 2 * fee_fn(1, ask)
        if edge >= cfg.get("min_edge", 0.05) and fair - ask <= cfg.get("max_gap", 0.25):
            out.append(ValueSignal(source, market_id, side, ask, depth, fair, edge, title, exit_by, event, bids[0][0]))
    return out


def new_position(sig: ValueSignal, n: int, fill: float, fee: float, mode: str, cfg: dict) -> dict:
    gap = sig.fair - fill
    target = round(fill + max(0.02, gap * cfg.get("take_profit_frac", 0.8)), 4)
    return {
        "id": uuid.uuid4().hex[:10], "strategy": "value", "source": sig.source, "mode": mode, "edge": round(sig.edge, 4),
        "status": "open", "opened_at": now_utc().isoformat(), "venue": "kalshi",
        "market_id": sig.market_id, "side": sig.side, "contracts": n, "entry": round(fill, 4),
        "target": target, "stop": round(max(0.01, min(fill, sig.bid or fill) - cfg.get("stop_loss", 0.10)), 4),
        "fair_at_entry": round(sig.fair, 4), "exit_by": sig.exit_by,
        "cost": round(n * fill, 4), "fees": round(fee, 4),
        "expected_profit": round(n * (target - fill) - 2 * fee, 4),
        "pm_id": sig.market_id, "k_id": sig.market_id, "k_event": sig.event,
        "pm_text": sig.title, "k_text": sig.title, "pm_url": "", "k_url": "https://kalshi.com/markets",
        "pm_side": "-", "k_side": sig.side, "pm_avg": 0, "k_avg": round(fill, 4),
        "feat": {**(sig.feat or {}), "spread": round(sig.ask - sig.bid, 3) if sig.bid else None},
    }


def kalshi_markets(k_client, series: list[str]) -> list[dict]:
    """Open markets for the given Kalshi series (raw dicts with strikes and times)."""
    out = []
    for s in series:
        cursor = None
        for _ in range(10):
            params = {"series_ticker": s, "status": "open", "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            d = k_client._request("GET", "/markets", params=params)
            out += d.get("markets") or []
            cursor = d.get("cursor")
            if not cursor:
                break
    return out


def kalshi_events(k_client, series: list[str]) -> list[dict]:
    out = []
    for s in series:
        d = k_client._request("GET", "/events", params={"series_ticker": s, "status": "open",
                                                        "with_nested_markets": "true", "limit": 200})
        out += d.get("events") or []
    return out
