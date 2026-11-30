"""Main bot loop: settle -> fetch markets -> match -> price books -> trade -> save."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .arb import Opportunity, find_opportunities
from .config import CANDIDATES_PATH, RESUME_PATH, Config, load_config, sync_from_main
from .executor import LiveExecutor, PaperExecutor
from .kalshi import KalshiClient
from .matcher import MatchModel, find_candidates
from .models import Market, now_utc
from .notify import notify
from .publish import publish
from .polymarket import PolymarketClient
from .polymarket_us import PolymarketUSClient
from .state import compute_stats, load_state, save_json, save_state

log = logging.getLogger("arbbot")


def make_polymarket_client(cfg: Config):
    """'us' = Polymarket US (CFTC-regulated, for US residents). 'international' = polymarket.com
    (not available to US persons)."""
    return PolymarketUSClient() if cfg.polymarket_venue == "us" else PolymarketClient()


def indicative_edge(tp: "TradablePair") -> float | None:
    """Best edge from top-of-book quotes in the market lists (no extra requests)."""
    pm, k = tp.pm, tp.k
    k_yes, k_no = (k.no_ask, k.yes_ask) if tp.invert else (k.yes_ask, k.no_ask)
    edges = [1 - a - b for a, b in ((pm.yes_ask, k_no), (pm.no_ask, k_yes)) if a and b]
    return max(edges) if edges else None


@dataclass
class TradablePair:
    pm: Market
    k: Market
    invert: bool
    approved: bool
    prob: float


class Bot:
    def __init__(self, cfg: Config, pm_client=None, k_client=None, state: dict | None = None,
                 persist: bool = True):
        self.cfg = cfg
        self.pm = pm_client or make_polymarket_client(cfg)
        self.k = k_client or KalshiClient()
        self.persist = persist
        self.state = state or load_state(cfg.get("paper", "starting_bankroll", 1000))
        self.pairs: list[TradablePair] = []
        self.markets_refreshed_at = 0.0
        self.model = MatchModel()
        self.balances: dict[str, float] = {}

    # ------------------------------------------------------------------ setup
    def check_setup(self, run: dict) -> dict:
        """Verify exchange keys and funding. Publishes ✓/✗ only — never balances (the repo is public)."""
        setup = {}
        for name, client in (("kalshi", self.k), (self.cfg.polymarket_venue == "us" and "polymarket_us" or "polymarket", self.pm)):
            st = {"keys": bool(getattr(client, "can_trade", False)), "connected": False, "funded": False}
            if st["keys"] and hasattr(client, "balance"):
                try:
                    bal = float(client.balance())
                    self.balances[name] = bal
                    st.update(connected=True, funded=bal >= 5.0)
                except Exception as e:
                    st["error"] = type(e).__name__
                    run["errors"].append(f"{name} login failed: check the API key secrets")
            setup[name] = st
        setup["ready"] = all(v["connected"] and v["funded"] for k, v in setup.items() if isinstance(v, dict))
        self.state["setup"] = setup
        return setup

    # ------------------------------------------------------------------ settle
    def settle(self, run: dict):
        for p in self.state["positions"]:
            if p["status"] != "open":
                continue
            try:
                pm_res = self.pm.resolution(p["pm_id"])
                k_res = self.k.resolution(p["k_id"])
            except Exception as e:
                run["errors"].append(f"settle {p['id']}: {e}")
                continue
            if not pm_res or not k_res:
                continue
            payout = p["contracts"] * ((pm_res == p["pm_side"]) + (k_res == p["k_side"]))
            p.update(status="settled", settled_at=now_utc().isoformat(), pm_result=pm_res,
                     k_result=k_res, payout=payout,
                     realized_pnl=round(payout - p["cost"] - p["fees"], 4),
                     resolution_mismatch=payout != p["contracts"])
            if p["mode"] == "paper":
                self.state["paper"]["cash"] += payout
            run["settled"] += 1
            if p["resolution_mismatch"]:
                notify("Resolution MISMATCH", f"{p['pm_text'][:80]}: PM={pm_res}, Kalshi={k_res}. "
                       f"P&L {p['realized_pnl']:+.2f}. Review this pair!", "urgent", "warning")
            else:
                notify(f"Settled {p['realized_pnl']:+.2f} ({p['mode']})", p["pm_text"][:120], "low", "white_check_mark")

    # ------------------------------------------------------------------ markets
    def refresh_markets(self, run: dict):
        cfg = self.cfg
        pm_markets = self.pm.list_markets(cfg.get("scan", "polymarket_markets", 500))
        k_markets = self.k.list_markets(cfg.get("scan", "kalshi_max_pages", 10))
        run["pm_markets"], run["k_markets"] = len(pm_markets), len(k_markets)
        pm_by, k_by = {m.id: m for m in pm_markets}, {m.id: m for m in k_markets}

        pairs: dict[tuple[str, str], TradablePair] = {}
        rejected = {(p.polymarket, p.kalshi) for p in cfg.pairs if p.rejected}
        for p in cfg.pairs:
            if p.rejected:
                continue
            pm, k = pm_by.get(p.polymarket), k_by.get(p.kalshi)
            if pm and k:
                pairs[(pm.id, k.id)] = TradablePair(pm, k, p.invert, p.approved, 1.0)
            elif p.approved:
                run["errors"].append(f"approved pair not found/open: {p.polymarket} <-> {p.kalshi}")

        cands = find_candidates(pm_markets, k_markets,
                                min_similarity=cfg.get("scan", "min_similarity", 0.3),
                                per_market=cfg.get("scan", "candidates_per_market", 3),
                                model=self.model)
        threshold = cfg.get("scan", "min_match_prob", 0.85)
        known = set(pairs) | rejected
        proposed = [c for c in cands if c.prob >= threshold and (c.pm.id, c.k.id) not in known]
        self.state["proposed_pairs"] = [c.to_dict() for c in proposed[:60]]
        self.state["matcher"] = self.model.source
        if self.persist:
            save_json({"generated_at": now_utc().isoformat(), "candidates": [c.to_dict() for c in cands[:300]]},
                      CANDIDATES_PATH)
        run["proposed"] = len(proposed)

        if not cfg.live and cfg.get("risk", "paper_trades_ml_pairs", True):
            for c in proposed:
                pairs.setdefault((c.pm.id, c.k.id), TradablePair(c.pm, c.k, False, False, c.prob))
        self.pairs = sorted(pairs.values(), key=lambda t: (not t.approved, -t.prob))
        self.markets_refreshed_at = time.time()

    # ------------------------------------------------------------------ pricing
    def price_pairs(self, run: dict, max_usd: float) -> list[tuple[Opportunity, TradablePair]]:
        cfg = self.cfg
        out = []
        # Spend order-book requests where top-of-book quotes already look promising.
        floor = cfg.get("arb", "min_edge", 0.02) - cfg.get("scan", "prescreen_slack", 0.03)
        ranked = []
        for tp in self.pairs:
            if self.cfg.live and not tp.approved:
                continue
            ie = indicative_edge(tp)
            if tp.approved or ie is None or ie >= floor:
                ranked.append((not tp.approved, -(ie if ie is not None else 0), tp))
        ranked.sort(key=lambda x: (x[0], x[1]))
        run["prescreened"] = len(ranked)
        for _, _, tp in ranked[: cfg.get("scan", "max_books_per_run", 60)]:
            try:
                pm_book = self.pm.orderbook(tp.pm)
                k_book = self.k.orderbook(tp.k.id)
            except Exception as e:
                run["errors"].append(f"book {tp.pm.id}/{tp.k.id}: {e}")
                continue
            run["books"] += 1
            for o in find_opportunities(
                tp.pm.id, tp.k.id, pm_book, k_book, invert=tp.invert,
                min_edge=cfg.get("arb", "min_edge", 0.02),
                k_fee_rate=cfg.get("arb", "kalshi_fee_rate", 0.07),
                pm_fee_bps=cfg.get("arb", "polymarket_fee_bps", 0),
                pm_fee_rate=cfg.get("arb", "polymarket_us_fee_rate", 0.0695) if self.cfg.polymarket_venue == "us" else 0.0,
                max_contracts=cfg.get("risk", "max_contracts_per_trade", 500),
                max_usd=max_usd,
            ):
                o.approved, o.match_prob, o.pm_text, o.k_text = tp.approved, tp.prob, tp.pm.text, tp.k.text
                o.suspect = o.edge > cfg.get("arb", "max_edge", 0.15)
                out.append((o, tp))
        out.sort(key=lambda x: -x[0].profit)
        return out

    # ------------------------------------------------------------------ trade
    def _daily_remaining(self) -> float:
        today = now_utc().date().isoformat()
        if self.state["daily"].get("date") != today:
            self.state["daily"] = {"date": today, "usd": 0.0}
        return max(0.0, self.cfg.get("risk", "max_usd_per_day", 250) - self.state["daily"]["usd"])

    def trade(self, opps: list[tuple[Opportunity, TradablePair]], run: dict):
        cfg = self.cfg
        self.state["paused"] = cfg.halted_by_switch
        if self.state.get("halted") or self.state["paused"]:
            run["notes"].append("paused: not trading" if self.state["paused"] else "halted: not trading")
            return
        if cfg.live and not (self.state.get("setup") or {}).get("ready"):
            run["notes"].append("live mode: waiting for both exchanges to be connected and funded")
            return
        executor = LiveExecutor(self.state, self.pm, self.k) if cfg.live else PaperExecutor(self.state)
        pm_name = "polymarket_us" if cfg.polymarket_venue == "us" else "polymarket"
        open_keys = {(p["pm_id"], p["k_id"]) for p in self.state["positions"] if p["status"] == "open"}
        for opp, tp in opps:
            n_open = sum(1 for p in self.state["positions"] if p["status"] == "open")
            if n_open >= cfg.get("risk", "max_open_positions", 15):
                run["notes"].append("max open positions reached")
                break
            if (opp.pm_id, opp.k_id) in open_keys:
                continue
            if opp.profit < cfg.get("arb", "min_profit_usd", 0.5) or opp.suspect:
                continue
            if cfg.live and not opp.approved:
                continue
            if opp.contracts < tp.pm.extra.get("min_size", 5) or opp.contracts * opp.pm_avg < 1.0:
                continue
            if opp.cost + opp.fees > self._daily_remaining():
                run["notes"].append("daily limit reached")
                break
            if cfg.live:
                # each exchange must hold enough cash for its own leg (fees counted on both, conservatively)
                k_need = opp.contracts * opp.k_avg + opp.fees
                pm_need = opp.contracts * opp.pm_avg + opp.fees
                if k_need > self.balances.get("kalshi", 0) or pm_need > self.balances.get(pm_name, 0):
                    run["notes"].append("not enough cash on one exchange for the next trade")
                    continue
            pos = executor.execute(opp, tp.pm, tp.k)
            if pos and cfg.live:
                self.balances["kalshi"] = self.balances.get("kalshi", 0) - (opp.contracts * opp.k_avg + opp.fees)
                self.balances[pm_name] = self.balances.get(pm_name, 0) - opp.contracts * opp.pm_avg
            if pos:
                self.state["positions"].append(pos)
                self.state["daily"]["usd"] += opp.cost + opp.fees
                open_keys.add((opp.pm_id, opp.k_id))
                run["trades"] += 1
                log.info("TRADE %s %s x%d profit %.2f", executor.mode, opp.pm_id, opp.contracts, opp.profit)
                notify(f"{executor.mode.upper()} trade: +{opp.profit:.2f} locked",
                       f"{opp.pm_text[:90]}\nPM {opp.pm_side.upper()} @ {opp.pm_avg:.3f} + Kalshi {opp.k_side.upper()} @ "
                       f"{opp.k_avg:.3f} x{opp.contracts} (cost {opp.cost + opp.fees:.2f})",
                       "high" if executor.mode == "live" else "default", "moneybag")
            if self.state.get("halted"):
                notify("BOT HALTED", self.state.get("halt_reason", ""), "urgent", "rotating_light")
                break

    # ------------------------------------------------------------------ cycle
    def cycle(self, refresh: bool = True, trade: bool = True) -> dict:
        t0 = time.time()
        run = {"at": now_utc().isoformat(), "mode": self.cfg.mode_label, "pm_markets": 0, "k_markets": 0,
               "proposed": 0, "books": 0, "opportunities": 0, "trades": 0, "settled": 0,
               "errors": [], "notes": []}
        if self.persist and sync_from_main():  # only real runs follow the phone's settings
            self.cfg = load_config()
            run["notes"].append("picked up new settings from the app")
        self._maybe_resume()
        self.state["mode"] = self.cfg.mode_label
        try:
            self.settle(run)
            if refresh or not self.pairs:
                self.check_setup(run)
                self.refresh_markets(run)
            self.state["settings"] = {
                "mode": self.cfg.raw.get("mode", "paper"), "live": self.cfg.live,
                "max_usd_per_trade": self.cfg.get("risk", "max_usd_per_trade", 50),
                "max_usd_per_day": self.cfg.get("risk", "max_usd_per_day", 250),
                "min_edge": self.cfg.get("arb", "min_edge", 0.02),
                "approved_pairs": sum(1 for p in self.cfg.pairs if p.approved),
                "venue": self.cfg.polymarket_venue,
            }
            max_usd = min(self.cfg.get("risk", "max_usd_per_trade", 50), self._daily_remaining())
            if not self.cfg.live:
                max_usd = min(max_usd, self.state["paper"]["cash"])
            opps = self.price_pairs(run, max_usd) if max_usd > 1 else []
            run["opportunities"] = len(opps)
            self.state["opportunities"] = [o.to_dict() for o, _ in opps[:60]]
            if trade:
                self.trade(opps, run)
        except Exception as e:
            log.exception("cycle failed")
            run["errors"].append(f"cycle: {type(e).__name__}: {e}")
        run["errors"] = run["errors"][:20]
        run["seconds"] = round(time.time() - t0, 1)
        self.state["runs"].append(run)
        self.state["stats"] = compute_stats(self.state)
        if self.persist:
            save_state(self.state)
        return run

    def _maybe_resume(self):
        """A 'resume' from the phone (resume.txt newer than the halt) clears a safety halt."""
        if not self.state.get("halted") or not RESUME_PATH.exists():
            return
        resumed_at = RESUME_PATH.read_text().strip()
        if resumed_at and resumed_at > str(self.state.get("halted_at") or ""):
            self.state["halted"], self.state["halt_reason"] = False, ""

    def loop(self, minutes: float):
        deadline = time.time() + minutes * 60
        interval = self.cfg.get("loop", "interval_seconds", 45)
        while True:
            refresh = time.time() - self.markets_refreshed_at > 600
            run = self.cycle(refresh=refresh)
            log.info("cycle: %s", {k: run[k] for k in ("opportunities", "trades", "books", "seconds")})
            if self.persist:
                publish()  # live results for the app every ~2 minutes
            if time.time() + interval >= deadline:
                break
            time.sleep(interval)
        if self.persist:
            publish(force=True)
