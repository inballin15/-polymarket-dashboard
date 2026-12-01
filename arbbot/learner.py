"""Learning from practice trades.

Practice money EXPLORES: it also takes borderline trades (smaller expected edge than the real-money
rule). Every trade records the edge it was opened at. The learner groups finished practice trades by
strategy and edge size and finds the lowest edge level at which trades have actually made money.
That learned level becomes the real-money threshold (never below a safety floor). Losing groups push
the threshold up, winning groups bring it down, so the bot keeps adapting as results come in.
Only practice trades that would also pass the learned real-money rule count toward promotion.
"""
from __future__ import annotations

from .models import now_utc

BUCKETS = [0.0, 0.02, 0.03, 0.04, 0.05, 0.07, 0.10, 0.15]


def _bucket(edge: float) -> float:
    b = BUCKETS[0]
    for x in BUCKETS:
        if edge >= x:
            b = x
    return b


def key_of(p: dict) -> str:
    """'value:crypto', 'value:sports', 'quick' ..."""
    return f"{p['strategy']}:{p['source']}" if p.get("source") else p.get("strategy", "arb")


def learn(positions: list[dict], defaults: dict[str, float], min_trades: int = 8,
          floor: float = 0.02, ceiling: float = 0.15) -> dict:
    """Per strategy key: learned real-money min edge + the evidence behind it."""
    done = [p for p in positions if p.get("mode") == "paper" and p.get("edge") is not None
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
        # lowest edge level where every level at or above it (with enough trades) made money overall
        levels = sorted(groups)
        for lvl in levels:
            above = [groups[x] for x in levels if x >= lvl]
            n = sum(g["n"] for g in above)
            pnl = sum(g["pnl"] for g in above)
            if n >= min_trades and pnl > 0 and all(g["pnl"] >= 0 or g["n"] < 3 for g in above):
                learned = lvl
                break
        else:
            if sum(g["n"] for g in groups.values()) >= min_trades and sum(g["pnl"] for g in groups.values()) < 0:
                learned = min(ceiling, default + 0.02)  # losing overall: demand a bigger edge
        out[k] = {
            "min_edge": round(min(ceiling, max(floor, learned)), 3), "default": default, "trades": len(ps),
            "pnl": round(sum(p.get("realized_pnl", 0.0) for p in ps), 2),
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
