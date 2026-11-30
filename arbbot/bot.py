"""Main bot loop: settle -> fetch markets -> match -> price books -> trade -> save."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import timedelta

from .arb import Opportunity, find_opportunities
from .autopilot import verify
from . import convergence as quick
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
    auto: bool = False
    why: str = ""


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
        self.pm_by: dict = {}
        self.k_by: dict = {}
        self._books: dict = {}
        self._signals: list = []

    @property
    def live_now(self) -> bool:
        """Real money only when live mode is on AND both exchanges are connected and funded."""
        return self.cfg.live and bool((self.state.get("setup") or {}).get("ready"))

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
            if p["status"] != "open" or p.get("strategy") == "quick":
                continue  # quick trades are managed in quick_trades()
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
                self.state.setdefault("blocked_pairs", []).append([p["pm_id"], p["k_id"]])
                notify("Resolution MISMATCH", f"{p['pm_text'][:80]}: PM={pm_res}, Kalshi={k_res}. "
                       f"P&L {p['realized_pnl']:+.2f}. Pair blocked.", "urgent", "warning")
                if p["mode"] == "live":
                    self.state["halted"] = True
                    self.state["halted_at"] = now_utc().isoformat()
                    self.state["halt_reason"] = ("Two markets settled differently, so a trade lost money. "
                                                 "The pair is blocked. Tap Resume to keep trading.")
            else:
                notify(f"Settled {p['realized_pnl']:+.2f} ({p['mode']})", p["pm_text"][:120], "low", "white_check_mark")

    # ------------------------------------------------------------------ markets
    def refresh_markets(self, run: dict):
        cfg = self.cfg
        pm_markets = self.pm.list_markets(cfg.get("scan", "polymarket_markets", 500))
        k_markets = self.k.list_markets(cfg.get("scan", "kalshi_max_pages", 10))
        run["pm_markets"], run["k_markets"] = len(pm_markets), len(k_markets)
        pm_by, k_by = {m.id: m for m in pm_markets}, {m.id: m for m in k_markets}
        self.pm_by, self.k_by = pm_by, k_by

        pairs: dict[tuple[str, str], TradablePair] = {}
        rejected = {(p.polymarket, p.kalshi) for p in cfg.pairs if p.rejected}
        blocked = {tuple(x) for x in self.state.get("blocked_pairs", [])}
        for p in cfg.pairs:
            if p.rejected or (p.polymarket, p.kalshi) in blocked:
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
        known = set(pairs) | rejected | blocked
        proposed = [c for c in cands if c.prob >= threshold and (c.pm.id, c.k.id) not in known]
        ap = cfg.raw.get("autopilot") or {}
        listed = []
        for c in proposed:
            ok, why = (verify(c.pm, c.k, c.prob, ap, self.model)[:2] if ap.get("enabled") else (False, "autopilot off"))
            if ok:
                pairs.setdefault((c.pm.id, c.k.id), TradablePair(c.pm, c.k, False, False, c.prob, auto=True, why=why))
            d = c.to_dict()
            d.update(auto=ok, why=why)
            listed.append(d)
        listed.sort(key=lambda d: (not d["auto"], -d["prob"]))
        run["verified"] = sum(1 for d in listed if d["auto"])
        self.state["proposed_pairs"] = listed[:80]
        self.state["matcher"] = self.model.source
        if self.persist:
            save_json({"generated_at": now_utc().isoformat(), "candidates": [c.to_dict() for c in cands[:300]]},
                      CANDIDATES_PATH)
        run["proposed"] = len(proposed)

        if not cfg.live and cfg.get("risk", "paper_trades_ml_pairs", False):
            for c in proposed:
                pairs.setdefault((c.pm.id, c.k.id), TradablePair(c.pm, c.k, False, False, c.prob))
        self.pairs = sorted(pairs.values(), key=lambda t: (not t.approved, not t.auto, -t.prob))
        self.markets_refreshed_at = time.time()

    # ------------------------------------------------------------------ pricing
    def price_pairs(self, run: dict, max_usd: float) -> list[tuple[Opportunity, TradablePair]]:
        cfg = self.cfg
        out = []
        # Spend order-book requests where top-of-book quotes already look promising.
        floor = cfg.get("arb", "min_edge", 0.02) - cfg.get("scan", "prescreen_slack", 0.03)
        ranked = []
        for tp in self.pairs:
            if not (tp.approved or tp.auto or (not self.cfg.live and cfg.get("risk", "paper_trades_ml_pairs", False))):
                continue
            ie = indicative_edge(tp)
            if tp.approved or ie is None or ie >= floor:
                ranked.append((not tp.approved, -(ie if ie is not None else 0), tp))
        ranked.sort(key=lambda x: (x[0], x[1]))
        run["prescreened"] = len(ranked)
        self._books, self._signals = {}, []
        qcfg = cfg.raw.get("quick") or {}
        for _, _, tp in ranked[: cfg.get("scan", "max_books_per_run", 60)]:
            usd = self._room(tp, max_usd)
            if usd < 2 and not qcfg.get("enabled"):
                continue
            try:
                pm_book = self.pm.orderbook(tp.pm)
                k_book = self.k.orderbook(tp.k.id)
            except Exception as e:
                run["errors"].append(f"book {tp.pm.id}/{tp.k.id}: {e}")
                continue
            run["books"] += 1
            self._books[("polymarket_us", tp.pm.id)], self._books[("kalshi", tp.k.id)] = pm_book, k_book
            if qcfg.get("enabled"):
                self._signals += [(sig, tp) for sig in quick.find_signals(tp, pm_book, k_book, qcfg, cfg.raw.get("arb") or {})]
            if usd < 2:
                continue
            for o in find_opportunities(
                tp.pm.id, tp.k.id, pm_book, k_book, invert=tp.invert,
                min_edge=cfg.get("arb", "min_edge", 0.02),
                k_fee_rate=cfg.get("arb", "kalshi_fee_rate", 0.07),
                pm_fee_bps=cfg.get("arb", "polymarket_fee_bps", 0),
                pm_fee_rate=cfg.get("arb", "polymarket_us_fee_rate", 0.0695) if self.cfg.polymarket_venue == "us" else 0.0,
                max_contracts=cfg.get("risk", "max_contracts_per_trade", 500),
                max_usd=usd,
            ):
                o.approved, o.match_prob, o.pm_text, o.k_text = tp.approved, tp.prob, tp.pm.text, tp.k.text
                o.auto, o.event = tp.auto and not tp.approved, tp.k.extra.get("event_ticker") or ""
                o.days = self._days_locked(tp)
                o.suspect = o.edge > cfg.get("arb", "max_edge", 0.15)
                out.append((o, tp))
        # best use of money first: profit per day the money is locked up
        out.sort(key=lambda x: -(x[0].profit / max(x[0].days if x[0].days is not None else 30, 1)))
        return out

    # ------------------------------------------------------------------ limits
    @staticmethod
    def _days_locked(tp: "TradablePair") -> float | None:
        closes = [t for t in (tp.pm.close_time, tp.k.close_time) if t]
        return max(0.0, (max(closes) - now_utc()).total_seconds() / 86400) if closes else None

    def _exposure(self) -> tuple[float, dict, dict]:
        total, by_pair, by_event = 0.0, {}, {}
        for p in self.state["positions"]:
            if p["status"] not in ("open", "unhedged"):
                continue
            c = p["cost"] + p["fees"]
            total += c
            by_pair[(p["pm_id"], p["k_id"])] = by_pair.get((p["pm_id"], p["k_id"]), 0) + c
            ev = p.get("k_event") or p["k_id"]
            by_event[ev] = by_event.get(ev, 0) + c
        return total, by_pair, by_event

    def _room(self, tp: "TradablePair", max_usd: float) -> float:
        """How much more may go into this pair right now, given every limit."""
        risk, ap = self.cfg.raw.get("risk") or {}, self.cfg.raw.get("autopilot") or {}
        total, by_pair, by_event = self._exposure()
        ev = tp.k.extra.get("event_ticker") or tp.k.id
        room = min(
            max_usd,
            risk.get("max_open_exposure", 500) - total,
            risk.get("max_usd_per_pair", 100) - by_pair.get((tp.pm.id, tp.k.id), 0),
            risk.get("max_usd_per_event", 150) - by_event.get(ev, 0),
        )
        if tp.auto and not tp.approved:
            room = min(room, ap.get("max_usd_per_trade", 25))
        days = self._days_locked(tp)
        if days is not None and days > risk.get("max_days_to_close", 180):
            return 0.0
        return max(0.0, room)

    # ------------------------------------------------------------------ quick trades
    def _quick_live(self) -> bool:
        """Quick trades use real money only when live trading is on AND their own practice
        record (since the last demotion) proves they make money."""
        q = self.cfg.raw.get("quick") or {}
        st = self.state.setdefault("quick", {"since": ""})
        if not self.live_now or q.get("live", "auto") == "never":
            return False
        ok = quick.proven(self.state["positions"], q, st.get("since", ""))
        st["proven"] = ok
        return ok

    def _quick_book_bid(self, pos: dict) -> tuple[float | None, float]:
        key = (pos["venue"], pos["market_id"])
        book = self._books.get(key)
        if book is None:
            try:
                if pos["venue"] == "kalshi":
                    book = self.k.orderbook(pos["market_id"])
                elif pos["market_id"] in self.pm_by:
                    book = self.pm.orderbook(self.pm_by[pos["market_id"]])
            except Exception:
                book = None
        if book is None:
            return None, 0.0
        bids = book.yes_bids if pos["side"] == "yes" else book.no_bids
        return (bids[0][0], bids[0][1]) if bids else (None, 0.0)

    def _quick_exits(self, run: dict, q: dict, arb: dict):
        for p in self.state["positions"]:
            if p.get("strategy") != "quick" or p["status"] != "open":
                continue
            bid, depth = self._quick_book_bid(p)
            reason = quick.exit_reason(p, bid, q)
            if bid is None:
                # nothing to sell into: the market may have settled
                try:
                    res = (self.k.resolution(p["market_id"]) if p["venue"] == "kalshi"
                           else self.pm.resolution(p["market_id"]))
                except Exception:
                    res = None
                if res:
                    payout = p["contracts"] * (res == p["side"])
                    if p["mode"] == "paper":
                        self.state["paper"]["cash"] += payout
                    p.update(status="settled", settled_at=now_utc().isoformat(), close_reason=f"settled {res}",
                             realized_pnl=round(payout - p["cost"] - p["fees"], 4))
                    run["settled"] += 1
                continue
            if not reason:
                continue
            sold, price = 0.0, bid
            if p["mode"] == "live":
                try:
                    if p["venue"] == "kalshi":
                        o = self.k.place_order(p["market_id"], side=p["side"], action="sell", count=p["contracts"], price=bid)
                        sold = float(self.k.filled_count(o))
                    else:
                        r = self.pm.sell(self.pm_by[p["market_id"]], p["side"], bid, p["contracts"])
                        sold, price = float(r["filled"]), (r.get("avg_price") or bid)
                except Exception as e:
                    run["errors"].append(f"quick exit {p['market_id']}: {e}")
                    continue
            else:
                sold = min(p["contracts"], depth) if depth else p["contracts"]
            if sold <= 0:
                continue
            if sold < p["contracts"]:  # partly sold: keep the rest open
                rest = dict(p, id=p["id"] + "r", contracts=p["contracts"] - sold,
                            cost=round(p["cost"] * (1 - sold / p["contracts"]), 4),
                            fees=round(p["fees"] * (1 - sold / p["contracts"]), 4))
                self.state["positions"].append(rest)
            quick.close_position(p, price, sold, reason, arb)
            if p["mode"] == "paper":
                self.state["paper"]["cash"] += sold * price - quick.fee(p["venue"], sold, price, arb)
            run["quick_closed"] = run.get("quick_closed", 0) + 1
            notify(f"Quick trade {reason}: {p['realized_pnl']:+.2f} ({p['mode']})", p["pm_text"][:110], "low", "chart_with_upwards_trend")

    def quick_trades(self, run: dict):
        q, arb = self.cfg.raw.get("quick") or {}, self.cfg.raw.get("arb") or {}
        if not q.get("enabled"):
            return
        self._quick_exits(run, q, arb)
        # demote to practice if real-money quick trades are losing
        st = self.state.setdefault("quick", {"since": ""})
        live_rec = quick.track_record(self.state["positions"], "live", st.get("since", ""))
        if live_rec["trades"] >= q.get("demote_after_trades", 10) and sum(live_rec["last"]) < 0:
            st["since"] = now_utc().isoformat()
            notify("Quick trades back to practice", "Recent real-money quick trades lost money, so they "
                   "use pretend money again until they prove themselves.", "high", "warning")
        live = self._quick_live()
        st["live"] = live
        if self.state.get("halted") or self.state.get("paused"):
            return  # exits above still run; no new entries
        mode = "live" if live else "paper"
        open_q = [p for p in self.state["positions"] if p.get("strategy") == "quick" and p["status"] == "open"]
        q_exposure = sum(p["cost"] + p["fees"] for p in open_q)
        held = {(p["pm_id"], p["k_id"]) for p in open_q}  # one quick trade per matched pair
        total, _, _ = self._exposure()
        risk = self.cfg.raw.get("risk") or {}
        opened = 0
        for sig, tp in sorted(self._signals, key=lambda x: -x[0].net_edge):
            if opened >= q.get("max_new_per_cycle", 3) or (sig.pm_id, sig.k_id) in held:
                continue
            room = min(q.get("max_usd_per_trade", 10), q.get("max_open_exposure", 100) - q_exposure,
                       risk.get("max_open_exposure", 300) - total, self._daily_remaining())
            n = int(min(sig.depth, room / max(sig.ask, 0.01)))
            while n > 0 and n * sig.ask + quick.fee(sig.venue, n, sig.ask, arb) > room:
                n -= 1  # the limit includes fees
            if sig.venue == "polymarket_us":
                n = n if n >= tp.pm.extra.get("min_size", 1) else 0
            if n < 1 or n * sig.net_edge < q.get("min_profit_usd", 0.2):
                continue
            cost = n * sig.ask + quick.fee(sig.venue, n, sig.ask, arb)
            fill = sig.ask
            if mode == "live":
                if cost > self.balances.get(sig.venue, 0):
                    continue
                try:
                    if sig.venue == "kalshi":
                        o = self.k.place_order(sig.market_id, side=sig.side, action="buy", count=n, price=sig.ask)
                        got = int(self.k.filled_count(o))
                    else:
                        r = self.pm.buy(tp.pm, sig.side, sig.ask, n)
                        got, fill = int(r["filled"]), (r.get("avg_price") or sig.ask)
                except Exception as e:
                    run["errors"].append(f"quick entry {sig.market_id}: {e}")
                    continue
                if got < 1:
                    continue
                n = got
                self.balances[sig.venue] = self.balances.get(sig.venue, 0) - cost
            elif self.state["paper"]["cash"] < cost:
                continue
            pos = quick.open_position(sig, n, fill, mode, tp, q, arb)
            if mode == "paper":
                self.state["paper"]["cash"] -= pos["cost"] + pos["fees"]
            self.state["positions"].append(pos)
            self.state["daily"]["usd"] += pos["cost"] + pos["fees"]
            held.add((sig.pm_id, sig.k_id))
            q_exposure += pos["cost"] + pos["fees"]
            total += pos["cost"] + pos["fees"]
            opened += 1
            run["trades"] += 1
            run["quick_opened"] = run.get("quick_opened", 0) + 1

    def _loss_stop(self, run: dict) -> bool:
        """Pause automatically if settled trades lost more than the weekly limit."""
        limit = (self.cfg.raw.get("risk") or {}).get("max_weekly_loss", 50)
        since = (now_utc() - timedelta(days=7)).isoformat()
        mode = "live" if self.live_now else "paper"
        lost = -sum(min(0.0, p.get("realized_pnl", 0.0)) for p in self.state["positions"]
                    if p["status"] in ("settled", "closed") and p["mode"] == mode
                    and str(p.get("settled_at") or p.get("closed_at") or "") >= since)
        if lost > limit and not self.state.get("halted"):
            self.state.update(halted=True, halted_at=now_utc().isoformat(),
                              halt_reason=f"Losses this week (${lost:.2f}) passed your ${limit:g} limit. Tap Resume to continue.")
            notify("BOT PAUSED: weekly loss limit", self.state["halt_reason"], "urgent", "rotating_light")
            run["notes"].append("weekly loss limit reached")
            return True
        return False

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
        if self._loss_stop(run):
            return
        if cfg.live and not self.live_now:
            run["notes"].append("practicing until both exchanges are connected and funded")
        executor = LiveExecutor(self.state, self.pm, self.k) if self.live_now else PaperExecutor(self.state)
        pm_name = "polymarket_us" if cfg.polymarket_venue == "us" else "polymarket"
        for opp, tp in opps:
            n_open = sum(1 for p in self.state["positions"] if p["status"] == "open")
            if n_open >= cfg.get("risk", "max_open_positions", 15):
                run["notes"].append("max open positions reached")
                break
            if opp.profit < cfg.get("arb", "min_profit_usd", 0.5) or opp.suspect:
                continue
            if not (opp.approved or opp.auto or not cfg.live):
                continue
            if opp.cost + opp.fees > self._room(tp, opp.cost + opp.fees) + 0.01:
                continue  # an earlier trade this cycle used up this pair's/event's/total room
            if opp.contracts < tp.pm.extra.get("min_size", 5) or opp.contracts * opp.pm_avg < 1.0:
                continue
            if opp.cost + opp.fees > self._daily_remaining():
                run["notes"].append("daily limit reached")
                break
            if self.live_now:
                # each exchange must hold enough cash for its own leg (fees counted on both, conservatively)
                k_need = opp.contracts * opp.k_avg + opp.fees
                pm_need = opp.contracts * opp.pm_avg + opp.fees
                if k_need > self.balances.get("kalshi", 0) or pm_need > self.balances.get(pm_name, 0):
                    run["notes"].append("not enough cash on one exchange for the next trade")
                    continue
            pos = executor.execute(opp, tp.pm, tp.k)
            if pos and self.live_now:
                self.balances["kalshi"] = self.balances.get("kalshi", 0) - (opp.contracts * opp.k_avg + opp.fees)
                self.balances[pm_name] = self.balances.get(pm_name, 0) - opp.contracts * opp.pm_avg
            if pos:
                self.state["positions"].append(pos)
                self.state["daily"]["usd"] += opp.cost + opp.fees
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
                try:
                    self.refresh_markets(run)
                except Exception as e:  # e.g. rate-limited: keep trading on the last good market list
                    run["errors"].append(f"market refresh failed, using previous list: {type(e).__name__}")
                    if not self.pairs:
                        raise
            self.state["mode"] = ("live" if self.live_now else
                                  "paper (real trading starts once both exchanges are connected and funded)"
                                  if self.cfg.live else self.cfg.mode_label)
            ap = self.cfg.raw.get("autopilot") or {}
            risk = self.cfg.raw.get("risk") or {}
            self.state["settings"] = {
                "autopilot": bool(ap.get("enabled")), "auto_max_trade": ap.get("max_usd_per_trade", 25),
                "max_open_exposure": risk.get("max_open_exposure", 500),
                "max_weekly_loss": risk.get("max_weekly_loss", 50),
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
                self.quick_trades(run)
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
