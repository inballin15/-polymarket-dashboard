"""Learning from practice trades.

Practice money EXPLORES: it also takes borderline trades (smaller expected edge than the real-money
rule). Every trade records the edge it was opened at. The learner groups finished practice trades by
strategy and edge size and finds the lowest edge level at which trades have actually made money.
That learned level becomes the real-money threshold (never below a safety floor). Losing groups push
the threshold up, winning groups bring it down, so the bot keeps adapting as results come in.
Only practice trades that would also pass the learned real-money rule count toward promotion.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .models import now_utc

BUCKETS = [0.0, 0.02, 0.03, 0.04, 0.05, 0.07, 0.10, 0.15]

# Starting knowledge, used as a handful of imaginary trades per group so the bot doesn't start from
# zero. Real results outweigh it quickly (PRIOR_N trades each). Return = profit per $1 staked.
PRIOR_N = 5
EDGE_PRIOR = {0.0: -0.05, 0.02: -0.04, 0.03: -0.03, 0.04: -0.02, 0.05: -0.01, 0.07: 0.0, 0.10: 0.0,
              0.15: -0.03}  # tiny "edges" are mostly noise + fees; huge ones are often a model mistake
FEATURE_PRIOR = {  # (feature, value) -> (expected return, weight in imaginary trades)
    ("price", "long shot <15c"): (-0.20, 10),   # favorite-long-shot bias: cheap contracts are overpriced
    ("price", "15-35c"): (-0.03, 4),
    ("minutes_left", "<10 min"): (-0.05, 4),    # last minutes belong to the fastest bots
    ("spread", "wide >3c"): (-0.05, 4),
}
AVOID_BELOW = -0.04  # block a pattern once its (prior-adjusted) return is worse than -4%


def features(p: dict) -> dict:
    """Simple groups describing a trade at entry."""
    f = p.get("feat") or {}
    price = p.get("entry") or p.get("k_avg") or p.get("pm_avg") or f.get("price")
    out = {}
    if price:
        out["price"] = ("long shot <15c" if price < 0.15 else "15-35c" if price < 0.35 else "35-65c" if price < 0.65
                        else "65-85c" if price < 0.85 else "favorite >85c")
    m = f.get("mins")
    if m is not None:
        out["minutes_left"] = ("<10 min" if m < 10 else "10-30 min" if m < 30 else "30m-2h" if m < 120
                               else "2-12h" if m < 720 else ">12h")
    sp = f.get("spread")
    if sp is not None:
        out["spread"] = "tight <=1c" if sp <= 0.011 else "normal 2-3c" if sp <= 0.031 else "wide >3c"
    at = p.get("opened_at")
    if at:
        try:
            h = (datetime.fromisoformat(at) - timedelta(hours=5)).hour  # US Eastern (standard time)
            out["time_et"] = "night 0-6" if h < 6 else "morning 6-12" if h < 12 else "afternoon 12-18" if h < 18 else "evening 18-24"
        except ValueError:
            pass
    if f.get("fast"):
        out["market"] = "15-minute"
    return out


def _avoid_rules(ps: list[dict]) -> list[dict]:
    groups = {}
    for p in ps:
        for fk, fv in features(p).items():
            g = groups.setdefault((fk, fv), {"n": 0, "pnl": 0.0, "staked": 0.0})
            g["n"] += 1
            g["pnl"] += p.get("realized_pnl", 0.0)
            g["staked"] += p.get("cost", 0.0) + p.get("fees", 0.0)
    for key in FEATURE_PRIOR:
        groups.setdefault(key, {"n": 0, "pnl": 0.0, "staked": 0.0})
    avg = (sum(g["staked"] for g in groups.values()) / max(1, sum(g["n"] for g in groups.values()))) or 5.0
    out = []
    for (fk, fv), g in groups.items():
        r0, w = FEATURE_PRIOR.get((fk, fv), (0.0, 3))
        ret = (g["pnl"] + r0 * w * avg) / (g["staked"] + w * avg)
        if ret < AVOID_BELOW:
            out.append({"feature": fk, "value": fv, "trades": g["n"], "pnl": round(g["pnl"], 2), "return": round(ret, 3)})
    return sorted(out, key=lambda r: r["return"])


def blocked_by(p_or_feat: dict, learning: dict, key: str) -> str | None:
    """Name of the losing pattern this trade falls into, if any."""
    entry = (learning or {}).get("by_strategy", {}).get(key)
    rules = entry.get("avoid") or [] if entry else _avoid_rules([])  # no data yet: starting knowledge
    fs = features(p_or_feat)
    for r in rules:
        if fs.get(r["feature"]) == r["value"]:
            return f"{r['feature']} {r['value']}"
    return None


def _bucket(edge: float) -> float:
    b = BUCKETS[0]
    for x in BUCKETS:
        if edge >= x:
            b = x
    return b


def key_of(p: dict) -> str:
    """'value:crypto', 'value:sports', 'quick' ..."""
    return f"{p['strategy']}:{p['source']}" if p.get("source") else p.get("strategy", "arb")


def learn(positions: list[dict], defaults: dict[str, float], min_trades: int = 4,
          floor: float = 0.02, ceiling: float = 0.15) -> dict:
    """Per strategy key: learned real-money min edge, losing patterns to avoid, and the evidence.
    Uses practice trades plus replayed past markets (mode "backtest")."""
    done = [p for p in positions if p.get("mode") in ("paper", "backtest", "shadow") and p.get("edge") is not None
            and p.get("status") in ("closed", "settled") and p.get("strategy") in ("quick", "value")]
    out = {}
    keys = set(defaults) | {key_of(p) for p in done}
    for k in keys:
        ps = [p for p in done if key_of(p) == k]
        groups = {}
        for p in ps:
            g = groups.setdefault(_bucket(p["edge"]), {"n": 0, "pnl": 0.0, "staked": 0.0, "wins": 0})
            g["n"] += 1
            g["pnl"] += p.get("realized_pnl", 0.0)
            g["staked"] += p.get("cost", 0.0) + p.get("fees", 0.0)
            g["wins"] += p.get("realized_pnl", 0.0) > 0
        default = defaults.get(k.split(":")[0], defaults.get(k, 0.05))
        learned = default
        avg = (sum(g["staked"] for g in groups.values()) / max(1, len(ps))) or 5.0
        for lvl, g in groups.items():  # starting knowledge, as imaginary trades in each group
            g["prior"] = EDGE_PRIOR.get(lvl, 0.0) * PRIOR_N * avg
        post = lambda g: g["pnl"] + g.get("prior", 0.0)
        # lowest edge level where every level at or above it (with enough trades) made money overall
        levels = sorted(groups)
        for lvl in levels:
            above = [groups[x] for x in levels if x >= lvl]
            n = sum(g["n"] for g in above)
            pnl = sum(post(g) for g in above)
            if n >= min_trades and pnl > 0 and all(post(g) >= 0 or g["n"] < 3 for g in above):
                learned = lvl
                break
        else:
            if sum(g["n"] for g in groups.values()) >= min_trades and sum(g["pnl"] for g in groups.values()) < 0:
                learned = min(ceiling, default + 0.02)  # losing overall: demand a bigger edge
        out[k] = {
            "min_edge": round(min(ceiling, max(floor, learned)), 3), "default": default, "trades": len(ps),
            "pnl": round(sum(p.get("realized_pnl", 0.0) for p in ps), 2),
            "replayed": sum(1 for p in ps if p.get("mode") == "backtest"),
            "shadow": sum(1 for p in ps if p.get("mode") == "shadow"),
            "avoid": _avoid_rules(ps),
            "buckets": [{"edge_from": lvl, "trades": g["n"], "pnl": round(g["pnl"], 2),
                         "win_rate": round(g["wins"] / g["n"], 2),
                         "return": round(g["pnl"] / g["staked"], 3) if g["staked"] else None}
                        for lvl, g in sorted(groups.items())],
        }
    return {"updated_at": now_utc().isoformat(), "by_strategy": out}


def real_money_edge(learning: dict, key: str, default: float) -> float:
    return ((learning or {}).get("by_strategy", {}).get(key) or {}).get("min_edge", default)


def counts_for_promotion(p: dict, learning: dict, default: float) -> bool:
    """Only practice trades that the real-money rule would also have taken prove the strategy."""
    e = p.get("edge")
    return e is None or e >= real_money_edge(learning, key_of(p), default)
