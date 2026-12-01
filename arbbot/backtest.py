"""Backtest the crypto value strategy on settled Kalshi markets.

For every settled BTC/ETH price market in the last N days, at several decision times before it
closed (e.g. 6h and 3h before), rebuild what the bot would have seen — the market's hourly ask
prices (Kalshi candlesticks) and the coin's price and volatility at that hour (Coinbase candles) —
apply the live entry rules, and score each trade by how the market actually settled.
Simplification: trades are held to settlement (the live bot may take profit or stop out earlier).
"""
from __future__ import annotations

import math
import statistics
import time
from datetime import datetime, timedelta, timezone

from .arb import kalshi_fee
from .models import parse_time
from .value import COINBASE, crypto_fair_yes

UTC = timezone.utc


def _get(session, url, params=None, tries=8):
    for i in range(tries):
        r = session.get(url, params=params, timeout=30)
        if r.status_code != 429:
            r.raise_for_status()
            return r.json()
        time.sleep(min(30, 3 * (i + 1)))  # Kalshi history is expensive in request budget: be patient
    raise RuntimeError("rate limited")


def coin_hourly(session, asset: str, start: datetime, end: datetime) -> dict[int, float]:
    """Unix hour -> close price, from Coinbase (300 candles per request)."""
    out, t = {}, start
    while t < end:
        t2 = min(end, t + timedelta(hours=299))
        rows = _get(session, f"{COINBASE}/products/{asset}-USD/candles",
                    {"granularity": 3600, "start": t.isoformat(), "end": t2.isoformat()})
        for ts, _lo, _hi, _op, close, _v in rows:
            out[int(ts)] = float(close)
        t = t2
        time.sleep(0.4)
    return out


def realized_vol(prices: dict[int, float], at: int, floor: float) -> float:
    closes = [prices[h] for h in range(at - 72 * 3600, at + 1, 3600) if h in prices]
    rets = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    vol = statistics.pstdev(rets) * math.sqrt(24 * 365) if len(rets) > 10 else floor
    return max(vol, floor)


def settled_markets(k, series: str, since: datetime) -> list[dict]:
    out, cursor = [], None
    for _ in range(50):
        params = {"series_ticker": series, "status": "settled", "limit": 1000}
        if cursor:
            params["cursor"] = cursor
        d = k._request("GET", "/markets", params=params)
        ms = d.get("markets") or []
        out += [m for m in ms if (parse_time(m.get("close_time")) or since) > since and m.get("result") in ("yes", "no")]
        cursor = d.get("cursor")
        if not cursor or (ms and (parse_time(ms[-1].get("close_time")) or since) < since):
            break
    return out


def run(k, cfg: dict, days: int = 14, hours_before: tuple = (6, 3), max_markets: int = 400,
        progress=print) -> dict:
    v, cr = cfg.get("value") or {}, (cfg.get("value") or {}).get("crypto") or {}
    arb = cfg.get("arb") or {}
    end = datetime.now(UTC)
    since = end - timedelta(days=days)
    session = k.session
    floor = cr.get("min_vol", 0.35)
    coins = {a: coin_hourly(session, a, since - timedelta(days=4), end) for a in cr.get("assets", ["BTC", "ETH"])}
    trades, checked = [], 0
    for series in cr.get("series", []):
        from .value import asset_for
        asset = asset_for(series)
        prices = coins.get(asset)
        if not prices:
            continue
        markets = settled_markets(k, series, since)
        progress(f"{series}: {len(markets)} settled markets in {days} days")
        # keep only markets that were near the money at decision time (others never qualify)
        cands = []
        for m in markets:
            close = parse_time(m["close_time"])
            for h in hours_before:
                at = int((close - timedelta(hours=h)).timestamp()) // 3600 * 3600
                spot = prices.get(at)
                if not spot:
                    continue
                vol = realized_vol(prices, at, floor)
                fair = crypto_fair_yes(m, spot, vol, datetime.fromtimestamp(at, UTC))
                lo, hi = v.get("min_fair", 0.10), v.get("max_fair", 0.90)
                if fair is not None and (lo <= fair <= hi or lo <= 1 - fair <= hi):
                    cands.append((m, at, fair, close))
        for m, at, fair, close in cands[:max_markets]:
            checked += 1
            d = _get(session, f"{k.base_url}/trade-api/v2/series/{series}/markets/{m['ticker']}/candlesticks",
                     {"start_ts": at - 3600, "end_ts": at, "period_interval": 60})
            c = (d.get("candlesticks") or [None])[-1]
            if not c:
                continue
            try:
                yes_ask = float(c["yes_ask"]["close_dollars"])
                no_ask = 1 - float(c["yes_bid"]["close_dollars"])
            except (KeyError, TypeError, ValueError):
                continue
            for side, f, ask in (("yes", fair, yes_ask), ("no", 1 - fair, no_ask)):
                if not (0.02 <= ask <= 0.98) or not (v.get("min_fair", 0.1) <= f <= v.get("max_fair", 0.9)):
                    continue
                fee1 = kalshi_fee(1, ask, arb.get("kalshi_fee_rate", 0.07))
                edge = f - ask - 2 * fee1
                if edge < v.get("min_edge", 0.05) or f - ask > v.get("max_gap", 0.25):
                    continue
                n = int(v.get("max_usd_per_trade", 10) / ask)
                fee = kalshi_fee(n, ask, arb.get("kalshi_fee_rate", 0.07))
                won = m["result"] == side
                trades.append({"ticker": m["ticker"], "event": m.get("event_ticker"), "asset": asset, "side": side,
                               "at": datetime.fromtimestamp(at, UTC).isoformat(), "hours_left": round((close.timestamp() - at) / 3600, 1),
                               "ask": ask, "fair": round(f, 3), "edge": round(edge, 3), "contracts": n,
                               "won": won, "pnl": round(n * ((1.0 if won else 0.0) - ask) - fee, 2)})
            time.sleep(0.3)
    # live rule: at most `max_per_event` positions per event and decision hour, best edges first
    trades.sort(key=lambda t: -t["edge"])
    kept, per = [], {}
    for t in trades:
        key = (t["event"], t["at"])
        if per.get(key, 0) < v.get("max_per_event", 2):
            per[key] = per.get(key, 0) + 1
            kept.append(t)
    kept.sort(key=lambda t: t["at"])
    equity, peak, dd = 0.0, 0.0, 0.0
    for t in kept:
        equity += t["pnl"]
        peak = max(peak, equity)
        dd = min(dd, equity - peak)
    staked = sum(t["contracts"] * t["ask"] for t in kept)
    by = lambda key: {a: {"trades": len(ts), "pnl": round(sum(t["pnl"] for t in ts), 2),
                          "win_rate": round(sum(t["won"] for t in ts) / len(ts), 3)}
                      for a in {t[key] for t in kept} for ts in [[t for t in kept if t[key] == a]]}
    return {
        "generated_at": end.isoformat(), "days": days, "hours_before": list(hours_before),
        "markets_checked": checked, "trades": len(kept),
        "win_rate": round(sum(t["won"] for t in kept) / len(kept), 3) if kept else None,
        "pnl": round(equity, 2), "staked": round(staked, 2),
        "roi": round(equity / staked, 4) if staked else None, "max_drawdown": round(dd, 2),
        "by_asset": by("asset"), "rules": {k_: v.get(k_) for k_ in ("min_edge", "max_gap", "min_fair", "max_fair", "max_usd_per_trade")},
        "note": "Held to settlement; the live bot also takes profit and uses stop-losses.",
        "recent": kept[-40:],
        "all": [{k_: t[k_] for k_ in ("asset", "side", "at", "hours_left", "ask", "edge", "contracts", "won", "pnl")}
                for t in kept[-3000:]],  # the live bot learns from these too
    }
