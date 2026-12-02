"""Main bot loop: settle -> fetch markets -> match -> price books -> trade -> save."""
from __future__ import annotations

import logging
import math
import os
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from .arb import Opportunity, find_opportunities, with_effective_fees
from .autopilot import verify
from . import convergence as quick
from . import maker
from .config import CANDIDATES_PATH, RESUME_PATH, Config, host, load_config, remote_enabled, sync_from_main
from .executor import LiveExecutor, PaperExecutor
from .kalshi import KalshiClient
from .matcher import MatchModel, find_candidates
from .models import Book, Market, now_utc, parse_time
from .notify import notify
from .publish import fetch_published, publish, server_alive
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
        if state is None and persist and remote_enabled():
            # another instance (GitHub <-> server) may have newer results than this machine's copy
            remote = fetch_published()
            if remote and str(remote.get("updated_at") or "") > str(self.state.get("updated_at") or ""):
                self.state.update(remote)
        self.yielded = False
        self.pairs: list[TradablePair] = []
        self.markets_refreshed_at = 0.0
        self.model = MatchModel()
        self.balances: dict[str, float] = {}
        self.pm_by: dict = {}
        self.k_by: dict = {}
        self._books: dict = {}
        self._signals: list = []

    @property
    def arb_cfg(self) -> dict:
        """Fee settings with today's effective Polymarket US rate (rebate applied while it runs)."""
        return with_effective_fees(self.cfg.raw.get("arb") or {})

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
        todo = [tp for _, _, tp in ranked[: cfg.get("scan", "max_books_per_run", 60)]]
        kbooks: dict = {}
        if hasattr(self.k, "orderbooks") and todo:
            try:  # one request per 100 Kalshi books instead of one each
                kbooks = self.k.orderbooks(list(dict.fromkeys(tp.k.id for tp in todo)))
            except Exception as e:
                run["errors"].append(f"batch books: {type(e).__name__}")
        for tp in todo:
            usd = self._room(tp, max_usd)
            if usd < 2 and not qcfg.get("enabled"):
                continue
            try:
                pm_book = self.pm.orderbook(tp.pm)
                k_book = kbooks.get(tp.k.id) or self.k.orderbook(tp.k.id)
            except Exception as e:
                run["errors"].append(f"book {tp.pm.id}/{tp.k.id}: {e}")
                continue
            run["books"] += 1
            self._books[("polymarket_us", tp.pm.id)], self._books[("kalshi", tp.k.id)] = pm_book, k_book
            if qcfg.get("enabled"):
                self._signals += [(sig, tp) for sig in quick.find_signals(
                    tp, pm_book, k_book, dict(qcfg, min_edge=min(qcfg.get("min_edge", 0.03),
                                                                (cfg.raw.get("learning") or {}).get("explore_min_edge", 0.0))),
                    dict(self.arb_cfg, max_edge=(cfg.raw.get("learning") or {}).get("explore_max_gap", 0.6)))]
            if usd < 2:
                continue
            for o in find_opportunities(
                tp.pm.id, tp.k.id, pm_book, k_book, invert=tp.invert,
                min_edge=cfg.get("arb", "min_edge", 0.02),
                k_fee_rate=cfg.get("arb", "kalshi_fee_rate", 0.07),
                pm_fee_bps=cfg.get("arb", "polymarket_fee_bps", 0),
                pm_fee_rate=self.arb_cfg["polymarket_us_fee_rate"] if self.cfg.polymarket_venue == "us" else 0.0,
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

    def _room(self, tp: "TradablePair", max_usd: float, mode: str | None = None) -> float:
        """How much more may go into this pair right now, given every limit."""
        mode = mode or ("live" if self.live_now else "paper")
        risk, ap = self._risk(mode), self.cfg.raw.get("autopilot") or {}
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
        ok = quick.proven(self._promotion_positions("quick", q.get("min_edge", 0.03)), q, st.get("since", ""))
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
            if book is not None:
                self._books[key] = book  # reuse for marks this cycle
        if book is None:
            return None, 0.0
        bids = book.yes_bids if pos["side"] == "yes" else book.no_bids
        return (bids[0][0], bids[0][1]) if bids else (None, 0.0)

    def _quick_exits(self, run: dict, q: dict, arb: dict, strategy: str = "quick"):
        # fetch Kalshi books for all open positions in a few batch calls instead of one call each
        need = list(dict.fromkeys(p["market_id"] for p in self.state["positions"]
                                  if p.get("strategy") == strategy and p["status"] == "open"
                                  and p.get("venue") == "kalshi" and ("kalshi", p["market_id"]) not in self._books))
        if need:
            try:
                for t, b in self.k.orderbooks(need).items():
                    self._books[("kalshi", t)] = b
            except Exception as e:
                run["errors"].append(f"{strategy} books: {type(e).__name__}")
        for p in self.state["positions"]:
            if p.get("strategy") != strategy or p["status"] != "open":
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
                # practice: whole contracts only; a thin book (or a leftover under 1) sells in one go,
                # so a winner is never chopped into dozens of tiny sales that each pay a rounded-up fee
                sold = math.floor(min(p["contracts"], depth)) if depth else p["contracts"]
                if sold < 1 or p["contracts"] - sold < 1:
                    sold = p["contracts"]
                price = max(0.01, bid - self._slip())  # practice: real sells often get a slightly worse price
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

    # ------------------------------------------------------------------ value trades
    def _value_signals(self, run: dict, v: dict) -> list:
        """Crypto and sports markets priced clearly below an outside fair price."""
        from . import value
        sigs, now = [], now_utc()
        kfee = lambda n, p: quick.fee("kalshi", n, p, self.arb_cfg)
        cr = v.get("crypto") or {}
        if cr.get("enabled"):
            try:
                if not hasattr(self, "_crypto") or time.time() - getattr(self, "_crypto_at", 0) > 600:
                    self._crypto = value.kalshi_markets(self.k, cr.get("series", []))
                    self._crypto_at = time.time()
                    self._pricer = getattr(self, "_pricer", None) or value.CryptoPricer()
                spots = {a: self._pricer.spot(a) for a in cr.get("assets", ["BTC", "ETH"])}
                news = self._news_blackout(cr, now)
                if news:
                    run["notes"].append(f"crypto paused around {news}")
                cands = []
                for m in self._crypto:
                    asset = value.asset_for(m["ticker"])
                    if asset not in spots:
                        continue
                    close = parse_time(m.get("close_time"))
                    mins = (close - now).total_seconds() / 60 if close else -1
                    fast = any(m["ticker"].startswith(f) for f in cr.get("fast_series", []))
                    lo_min = cr.get("fast_min_minutes_left", 3) if fast else cr.get("min_minutes_left", 30)
                    if not (lo_min <= mins <= cr.get("max_hours_left", 48) * 60):
                        continue  # skip the fastest markets (pros) and far-off ones
                    if news or self._crosses_news(cr, now, close):
                        continue  # big economic news (inflation, jobs, Fed): prices jump unpredictably
                    vol = self._pricer.vol_for(asset, cr.get("min_vol", 0.35), mins)
                    fair = value.crypto_fair_yes(m, spots[asset], vol, now)
                    if fair is not None:
                        cands.append((m, fair, mins, fast))
                # only fetch books where the listed prices already look interesting
                def listed_gap(m, f):
                    ya, na = float(m.get("yes_ask_dollars") or 1), float(m.get("no_ask_dollars") or 1)
                    return max(f - ya, (1 - f) - na)
                cands.sort(key=lambda c: -listed_gap(c[0], c[1]))
                cands = [c for c in cands if listed_gap(c[0], c[1]) > v.get("min_edge", 0.05) / 2][:100]
                books = self.k.orderbooks([c[0]["ticker"] for c in cands]) if cands else {}
                for m, fair, mins, fast in cands:
                    b = books.get(m["ticker"])
                    if not b:
                        continue
                    move = self._recent_move(m["ticker"], b)
                    for sg in value.side_signals("crypto", m["ticker"], fair, b, kfee, v,
                                                 f"{m.get('title', '')} — {m.get('yes_sub_title', '')}", None,
                                                 m.get("event_ticker", "")):
                        # don't catch a falling knife: skip a side whose price just dropped fast
                        if (move if sg.side == "yes" else -move) < -v.get("max_recent_drop", 0.05):
                            continue
                        sg.feat = {"mins": round(mins, 1), "fast": fast, "price": sg.ask}
                        sigs.append(sg)
            except Exception as e:
                run["errors"].append(f"crypto pricing: {type(e).__name__}: {str(e)[:80]}")
        sp = v.get("sports") or {}
        key = os.getenv("ODDS_API_KEY")
        if sp.get("enabled") and key:
            try:
                st = self.state.setdefault("odds", {"at": "", "games": {}})
                feed = value.OddsFeed(key)
                # which sports have games in the next day and a half? (free check, every 2 hours)
                if not st.get("active_at") or (now - datetime.fromisoformat(st["active_at"])).total_seconds() > 7200:
                    active = []
                    for sport in sp.get("sports", {}):
                        try:
                            evs = feed.upcoming(sport)
                        except Exception:
                            continue
                        if any(now < (parse_time(e.get("commence_time")) or now) < now + timedelta(hours=36) for e in evs):
                            active.append(sport)
                    st["active"], st["active_at"] = active, now.isoformat()
                active = st.get("active") or []
                last = datetime.fromisoformat(st["at"]) if st.get("at") else None
                if active and value.poll_due(last, now, st.get("remaining"), len(active), sp.get("poll_minutes", 60)):
                    for sport in active:
                        st["games"][sport] = feed.games(sport, sp.get("regions", "us"))
                        self._history(value.history_rows(sport, st["games"][sport], now.isoformat()))
                    st["at"] = now.isoformat()
                    if feed.remaining is not None:
                        st["remaining"] = feed.remaining
                    run["notes"].append(f"sports odds updated ({len(active)} sports, {st.get('remaining', '?')} credits left)")
                events = value.kalshi_events(self.k, list((sp.get("sports") or {}).values()))
                tickers, pairs = [], []
                for sport, series in (sp.get("sports") or {}).items():
                    for game in st["games"].get(sport, []):
                        start = parse_time(game.get("commence_time"))
                        if not start or start <= now + timedelta(minutes=sp.get("stop_before_start_minutes", 10)):
                            continue  # never trade a game that's about to start or underway
                        fair = value.consensus(game)
                        for ev in events:
                            if not ev["event_ticker"].startswith(series):
                                continue
                            ms = ev.get("markets") or []
                            exp = parse_time(ms[0].get("expected_expiration_time")) if ms else None
                            if not exp or abs((exp - start).total_seconds()) > 8 * 3600:
                                continue
                            for m in ms:
                                team = next((t for t in fair if value.team_matches(m.get("yes_sub_title", ""), t)), None)
                                if team and all(any(value.team_matches(x.get("yes_sub_title", ""), t) for x in ms) for t in fair):
                                    exit_by = (start - timedelta(minutes=sp.get("stop_before_start_minutes", 10))).isoformat()
                                    pairs.append((m, fair[team], f"{game['away_team']} at {game['home_team']}: {team} wins",
                                                  exit_by, ev["event_ticker"]))
                                    tickers.append(m["ticker"])
                books = self.k.orderbooks(tickers) if tickers else {}
                snap = self.__dict__.setdefault("_kalshi_snap", {})
                rows = []
                for m, f, title, exit_by, ev in pairs:
                    b = books.get(m["ticker"])
                    if b and time.time() - snap.get(m["ticker"], 0) > 600:  # Kalshi price next to the books' price, every 10 min
                        snap[m["ticker"]] = time.time()
                        rows.append({"type": "kalshi", "at": now.isoformat(), "ticker": m["ticker"], "event": ev,
                                     "title": title, "fair": round(f, 4),
                                     "yes_ask": b.yes_asks[0][0] if b.yes_asks else None,
                                     "yes_bid": b.yes_bids[0][0] if b.yes_bids else None})
                    if b:
                        sigs += value.side_signals("sports", m["ticker"], f, b, kfee, v, title, exit_by, ev)
                self._history(rows)
            except Exception as e:
                run["errors"].append(f"sports odds: {type(e).__name__}: {str(e)[:80]}")
        return sigs

    def value_trades(self, run: dict):
        from . import value
        v = self.cfg.raw.get("value") or {}
        if not v.get("enabled"):
            return
        arb = self.arb_cfg
        self._quick_exits(run, v, arb, strategy="value")
        st = self.state.setdefault("value", {"since": ""})
        live_rec = quick.track_record(self.state["positions"], "live", st.get("since", ""), "value")
        if live_rec["trades"] >= v.get("demote_after_trades", 10) and sum(live_rec["last"]) < 0:
            st["since"] = now_utc().isoformat()
            notify("Value trades back to practice", "Recent real-money value trades lost money.", "high", "warning")
        from . import learner
        live = (self.live_now and v.get("live", "auto") != "never"
                and quick.proven(self._promotion_positions("value", v.get("min_edge", 0.05)), v, st.get("since", ""), "value"))
        st["live"] = live
        st["progress"] = quick.progress(self._promotion_positions("value", v.get("min_edge", 0.05)), v, st.get("since", ""), "value")
        sigs = self._value_signals(run, v if live else self._explore_cfg(v))
        if live:  # real money: only what practice proved
            lrn = self.state.get("learning") or {}
            sigs = [s for s in sigs if s.edge >= learner.real_money_edge(lrn, f"value:{s.source}", v.get("min_edge", 0.05))
                    and v.get("min_fair", 0.1) <= s.fair <= v.get("max_fair", 0.9) and s.fair - s.ask <= v.get("max_gap", 0.25)]
        all_sigs = list(sigs)
        sigs = [s for s in sigs if not self._avoid(f"value:{s.source}", s, live, run)]
        run["value_signals"] = len(sigs)
        st["signals"] = [{"source": s.source, "title": s.title[:90], "side": s.side, "ask": s.ask,
                          "fair": round(s.fair, 3), "edge": round(s.edge, 3)} for s in sorted(sigs, key=lambda s: -s.edge)[:15]]
        self._shadow_exits(run)
        self._shadow_add(run, [("value", s, None) for s in all_sigs], v)
        if not v.get("trade", True):
            return  # watch-only: follows chances on paper for learning, spends nothing
        if not (v.get("crypto") or {}).get("trade", True):
            sigs = [s for s in sigs if s.source != "crypto"]  # crypto watch-only; sports still trades
        if self.state.get("halted") or self.state.get("paused"):
            return
        mode = "live" if live else "paper"
        v = self._caps(v, mode)
        open_v = [p for p in self.state["positions"] if p.get("strategy") == "value" and p["status"] == "open"]
        held = {p["market_id"] for p in open_v} | self._cooling("value", v)
        exposure = sum(p["cost"] + p["fees"] for p in open_v)
        events: dict = {}
        for p in open_v:
            events[p["k_event"]] = events.get(p["k_event"], 0) + 1
        total, _, _ = self._exposure()
        risk = self.cfg.raw.get("risk") or {}
        opened = 0
        for s in sorted(sigs, key=lambda s: -s.edge):
            if opened >= v.get("max_new_per_cycle", 3) or s.market_id in held:
                continue
            if events.get(s.event, 0) >= v.get("max_per_event", 2):
                continue  # don't pile into many strikes of the same Bitcoin hour / same game
            room = min(v.get("max_usd_per_trade", 10), v.get("max_open_exposure", 100) - exposure,
                       self._risk(mode).get("max_open_exposure", 300) - total, self._daily_remaining(mode))
            n = int(min(s.depth, room / max(s.ask, 0.01)))
            while n > 0 and n * s.ask + quick.fee("kalshi", n, s.ask, arb) > room:
                n -= 1
            if n < 1 or (mode == "live" and n * s.edge < v.get("min_profit_usd", 0.25)):
                continue
            fee = quick.fee("kalshi", n, s.ask, arb)
            fill = s.ask
            if mode == "live":
                if n * s.ask + fee > self.balances.get("kalshi", 0):
                    continue
                try:
                    got = int(self.k.filled_count(self.k.place_order(s.market_id, side=s.side, action="buy", count=n, price=s.ask)))
                except Exception as e:
                    run["errors"].append(f"value entry {s.market_id}: {e}")
                    continue
                if got < 1:
                    continue
                n = got
                self.balances["kalshi"] = self.balances.get("kalshi", 0) - (n * s.ask + fee)
            elif not (self.cfg.raw.get("learning") or {}).get("practice_unlimited", True) and self.state["paper"]["cash"] < n * s.ask + fee:
                continue
            if mode == "paper":
                fill = self._paper_fill(s.ask, run)
                if fill is None:
                    continue  # practice: some orders don't fill, like real ones
            pos = value.new_position(s, n, fill, fee, mode, v)
            if mode == "paper":
                self.state["paper"]["cash"] -= pos["cost"] + pos["fees"]
            self.state["positions"].append(pos)
            self._daily_add(pos["mode"], pos["cost"] + pos["fees"])
            held.add(s.market_id)
            events[s.event] = events.get(s.event, 0) + 1
            exposure += pos["cost"] + pos["fees"]
            total += pos["cost"] + pos["fees"]
            opened += 1
            run["trades"] += 1
            notify(f"Value trade ({s.source}, {mode}): {s.side.upper()} @ {s.ask:.2f}, fair {s.fair:.2f}", s.title[:110], "default", "dart")

    def quick_trades(self, run: dict):
        q, arb = self.cfg.raw.get("quick") or {}, self.arb_cfg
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
        st["progress"] = quick.progress(self._promotion_positions("quick", q.get("min_edge", 0.03)), q, st.get("since", ""), "quick")
        self._shadow_add(run, [("quick", sig, tp) for sig, tp in self._signals if sig.venue == "kalshi"], q)
        if not q.get("trade", True):
            return  # watch-only
        if self.state.get("halted") or self.state.get("paused"):
            return  # exits above still run; no new entries
        mode = "live" if live else "paper"
        q = self._caps(q, mode)
        open_q = [p for p in self.state["positions"] if p.get("strategy") == "quick" and p["status"] == "open"]
        q_exposure = sum(p["cost"] + p["fees"] for p in open_q)
        held = {(p["pm_id"], p["k_id"]) for p in open_q}  # one quick trade per matched pair
        held |= {(p["pm_id"], p["k_id"]) for p in self.state["positions"] if p.get("strategy") == "quick"
                 and p.get("closed_at") and p["closed_at"] >= (now_utc() - timedelta(minutes=q.get("cooldown_minutes", 30))).isoformat()}
        total, _, _ = self._exposure()
        risk = self.cfg.raw.get("risk") or {}
        opened = 0
        from . import learner
        need = (learner.real_money_edge(self.state.get("learning") or {}, "quick", q.get("min_edge", 0.03))
                if mode == "live" else 0.0)  # practice explores; real money uses the learned rule
        for sig, tp in sorted(self._signals, key=lambda x: -x[0].net_edge):
            if sig.net_edge < need:
                continue
            if sig.feat is None:
                sig.feat = {"price": sig.ask}
            if self._avoid("quick", sig, mode == "live", run):
                continue
            if mode == "live" and sig.fair - sig.ask > (self.cfg.raw.get("arb") or {}).get("max_edge", 0.15):
                continue  # real money never trades "suspect" gaps
            if opened >= q.get("max_new_per_cycle", 3) or (sig.pm_id, sig.k_id) in held:
                continue
            room = min(q.get("max_usd_per_trade", 10), q.get("max_open_exposure", 100) - q_exposure,
                       self._risk(mode).get("max_open_exposure", 300) - total, self._daily_remaining(mode))
            n = int(min(sig.depth, room / max(sig.ask, 0.01)))
            while n > 0 and n * sig.ask + quick.fee(sig.venue, n, sig.ask, arb) > room:
                n -= 1  # the limit includes fees
            if sig.venue == "polymarket_us":
                n = n if n >= tp.pm.extra.get("min_size", 1) else 0
            if n < 1 or (mode == "live" and n * sig.net_edge < q.get("min_profit_usd", 0.2)):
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
            elif not (self.cfg.raw.get("learning") or {}).get("practice_unlimited", True) and self.state["paper"]["cash"] < cost:
                continue
            if mode == "paper":
                fill = self._paper_fill(sig.ask, run)
                if fill is None:
                    continue
            pos = quick.open_position(sig, n, fill, mode, tp, q, arb)
            if mode == "paper":
                self.state["paper"]["cash"] -= pos["cost"] + pos["fees"]
            self.state["positions"].append(pos)
            self._daily_add(pos["mode"], pos["cost"] + pos["fees"])
            held.add((sig.pm_id, sig.k_id))
            q_exposure += pos["cost"] + pos["fees"]
            total += pos["cost"] + pos["fees"]
            opened += 1
            run["trades"] += 1
            run["quick_opened"] = run.get("quick_opened", 0) + 1

    # ------------------------------------------------------------------ long-shot fade
    def longshot_trades(self, run: dict):
        """Buy NO where YES is a long shot; hold to settlement (see longshot.py)."""
        from . import longshot
        L = self.cfg.raw.get("longshot") or {}
        if not L.get("enabled"):
            return
        arb = self.arb_cfg
        self._quick_exits(run, {**L, "max_hold_hours": 24 * 60}, arb, strategy="longshot")
        if self.state.get("halted") or self.state.get("paused") or self.live_now:
            return  # practice only until it proves itself (real money: separate review)
        now = now_utc()
        open_l = [p for p in self.state["positions"] if p.get("strategy") == "longshot" and p["status"] == "open"]
        held_ev = {p["k_event"] for p in open_l}
        held_mk = {p["market_id"] for p in open_l} | self._cooling("longshot", L)
        cats: dict = {}
        for p in open_l:
            cats[p.get("source")] = cats.get(p.get("source"), 0) + p["cost"] + p["fees"]
        exposure = sum(p["cost"] + p["fees"] for p in open_l)
        # only look again every few minutes: these markets move slowly and books cost requests
        if time.time() - getattr(self, "_ls_at", 0) < L.get("scan_seconds", 300):
            return
        self._ls_at = time.time()
        cands = [m for m in longshot.candidates(self.k_by.values(), L, now)
                 if m.id not in held_mk and (m.extra or {}).get("event_ticker") not in held_ev]
        cands.sort(key=lambda m: -m.volume)
        cands = cands[:L.get("max_books", 300)]
        try:
            books = self.k.orderbooks([m.id for m in cands]) if cands else {}
        except Exception as e:
            run["errors"].append(f"longshot books: {type(e).__name__}")
            return
        kfee = lambda n, p: quick.fee("kalshi", n, p, arb)
        sigs = []
        for m in cands:
            sg = longshot.signal(m, books.get(m.id), kfee, L)
            if sg:
                sigs.append(sg)
        run["longshot_signals"] = len(sigs)
        st = self.state.setdefault("longshot", {})
        st["signals"] = [{"title": s.title[:90], "category": s.category, "yes": round(s.yes_bid, 3), "no_ask": s.no_ask,
                          "edge": round(s.edge, 3)} for s in sorted(sigs, key=lambda s: -s.edge)[:15]]
        opened = 0
        for s in sorted(sigs, key=lambda s: -s.edge):
            if opened >= L.get("max_new_per_cycle", 5) or s.event in held_ev:
                continue
            room = min(L.get("max_usd_per_trade", 10), L.get("max_open_exposure", 400) - exposure,
                       L.get("max_per_category", 120) - cats.get(s.category, 0))
            n = int(min(s.depth, room / s.no_ask))
            if n < 1:
                continue
            fill = self._paper_fill(s.no_ask, run)
            if fill is None or fill > 0.99:
                continue
            fee = kfee(n, fill)
            pos = longshot.new_position(s, n, fill, fee, "paper", L)
            self.state["paper"]["cash"] -= pos["cost"] + pos["fees"]
            self.state["positions"].append(pos)
            held_ev.add(s.event)
            cats[s.category] = cats.get(s.category, 0) + pos["cost"] + pos["fees"]
            exposure += pos["cost"] + pos["fees"]
            opened += 1
            run["trades"] += 1
        run["longshot_opened"] = opened

    # ------------------------------------------------------------------ market making
    def _client(self, venue: str):
        return self.k if venue == "kalshi" else self.pm

    def _book(self, venue: str, market_id: str) -> Book | None:
        b = self._books.get((venue, market_id))
        if b is not None:
            return b
        try:
            if venue == "kalshi":
                return self.k.orderbook(market_id)
            if market_id in self.pm_by:
                return self.pm.orderbook(self.pm_by[market_id])
        except Exception:
            pass
        return None

    def _maker_practiced(self, mk: dict) -> bool:
        """Real-money offers only after enough practice fills, with few forced sell-backs."""
        fills = [p for p in self.state["positions"] if p.get("strategy") == "maker" and p["mode"] == "paper"]
        unwinds = sum(1 for p in fills if p.get("close_reason") == "hedge failed: sold back")
        need = mk.get("practice_fills", 10)
        return len(fills) >= need and unwinds <= mk.get("max_unwind_share", 0.3) * len(fills)

    def _cancel_quote(self, qt: dict, run: dict):
        if qt["mode"] == "live" and qt.get("order_id"):
            try:
                self._client(qt["venue"]).cancel(qt["order_id"], qt["market_id"])
            except Exception as e:
                run["errors"].append(f"cancel offer {qt['market_id']}: {e}")

    def cancel_all_quotes(self, run: dict | None = None):
        run = run if run is not None else {"errors": []}
        for qt in self.state.get("quotes", []):
            self._cancel_quote(qt, run)
        self.state["quotes"] = []

    def _new_fills(self, qt: dict, mk: dict) -> tuple[float, bool]:
        """(newly filled contracts, offer still open?)"""
        if qt["mode"] == "live":
            try:
                total, resting = self._client(qt["venue"]).order_filled(qt["order_id"])
            except Exception:
                return 0.0, True
            new = max(0.0, total - qt["filled"])
            qt["filled"] = total
            return new, resting and total < qt["size"]
        # practice: assume we'd be filled when the market trades down through our price
        book = self._book(qt["venue"], qt["market_id"])
        asks = (book.yes_asks if qt["side"] == "yes" else book.no_asks) if book else []
        new = 0.0
        if asks and asks[0][0] <= qt["price"] + 1e-9:
            new = float(min(qt["size"] - qt["filled"], math.floor(asks[0][1])))
            qt["filled"] += new
        return new, qt["filled"] < qt["size"]

    def _hedge(self, qt: dict, n: float, run: dict, mk: dict, arb: dict):
        book = self._book(qt["hedge_venue"], qt["hedge_market"])
        asks = (book.yes_asks if qt["hedge_side"] == "yes" else book.no_asks) if book else []
        limit = maker.hedge_limit(qt, n, arb, mk)
        got, price = 0.0, None
        if asks and asks[0][0] <= limit + 1e-9 and asks[0][1] >= n:
            price = asks[0][0]
            if qt["mode"] == "live":
                try:
                    if qt["hedge_venue"] == "kalshi":
                        o = self.k.place_order(qt["hedge_market"], side=qt["hedge_side"], action="buy", count=int(n), price=price)
                        got = float(self.k.filled_count(o))
                    else:
                        r = self.pm.buy(self.pm_by[qt["hedge_market"]], qt["hedge_side"], price, int(n))
                        got, price = float(r["filled"]), (r.get("avg_price") or price)
                except Exception as e:
                    run["errors"].append(f"hedge {qt['hedge_market']}: {e}")
            else:
                got = n
        if got >= n:
            pos = maker.position_from_fill(qt, n, price, qt["mode"], arb, mk)
            if qt["mode"] == "paper":
                self.state["paper"]["cash"] -= pos["cost"] + pos["fees"]
            self.state["positions"].append(pos)
            self._daily_add(pos["mode"], pos["cost"] + pos["fees"])
            run["trades"] += 1
            run["maker_fills"] = run.get("maker_fills", 0) + 1
            notify(f"Offer filled + hedged: +{pos['expected_profit']:.2f} locked ({qt['mode']})", qt["pm_text"][:110],
                   "default", "handshake")
            return
        # no profitable hedge: sell back what was just bought instead of holding a one-sided bet
        rest = n - got
        own = self._book(qt["venue"], qt["market_id"])
        bids = (own.yes_bids if qt["side"] == "yes" else own.no_bids) if own else []
        sold, bid = 0.0, (bids[0][0] if bids else 0.0)
        if bids:
            if qt["mode"] == "live":
                try:
                    if qt["venue"] == "kalshi":
                        o = self.k.place_order(qt["market_id"], side=qt["side"], action="sell", count=int(rest), price=bid)
                        sold = float(self.k.filled_count(o))
                    else:
                        r = self.pm.sell(self.pm_by[qt["market_id"]], qt["side"], bid, int(rest))
                        sold, bid = float(r["filled"]), (r.get("avg_price") or bid)
                except Exception as e:
                    run["errors"].append(f"sell back {qt['market_id']}: {e}")
            else:
                sold = min(rest, bids[0][1])
        fee = maker.maker_fee(qt["venue"], rest, qt["price"], mk) + maker.taker_fee(qt["venue"], sold, bid, arb)
        pnl = sold * bid - rest * qt["price"] - fee
        if qt["mode"] == "paper":
            self.state["paper"]["cash"] += pnl
        self.state["positions"].append({
            "id": maker.uuid.uuid4().hex[:10], "strategy": "maker", "mode": qt["mode"],
            "status": "closed" if sold >= rest else "unhedged", "opened_at": now_utc().isoformat(),
            "closed_at": now_utc().isoformat(), "close_reason": "hedge failed: sold back",
            "pm_id": qt["pm_id"], "k_id": qt["k_id"], "k_event": qt["k_event"], "pm_text": qt["pm_text"],
            "k_text": qt["k_text"], "pm_url": qt["pm_url"], "k_url": qt["k_url"],
            "pm_side": qt["side"] if qt["venue"] == "polymarket_us" else "-", "k_side": qt["side"] if qt["venue"] == "kalshi" else "-",
            "pm_avg": qt["price"], "k_avg": qt["price"], "contracts": rest, "cost": round(rest * qt["price"], 4),
            "fees": round(fee, 4), "expected_profit": 0.0, "realized_pnl": round(pnl, 4)})
        run["maker_unwinds"] = run.get("maker_unwinds", 0) + 1
        if sold < rest and qt["mode"] == "live":
            self.state.update(halted=True, halted_at=now_utc().isoformat(),
                              halt_reason=f"An offer filled on {qt['venue']} but couldn't be hedged or sold back "
                                          f"({rest - sold:g} contracts of {qt['market_id']}). Check it, then tap Resume.")
            notify("BOT HALTED", self.state["halt_reason"], "urgent", "rotating_light")

    def market_make(self, run: dict):
        mk, arb = self.cfg.raw.get("maker") or {}, self.arb_cfg
        quotes = self.state.setdefault("quotes", [])
        if not mk.get("enabled"):
            self.cancel_all_quotes(run)
            return
        st = self.state.setdefault("maker", {})
        ttl = mk.get("ttl_seconds", 180)
        # 1) fills on standing offers -> hedge right away
        keep = []
        for qt in quotes:
            new, still_open = self._new_fills(qt, mk)
            if new > 0:
                self._hedge(qt, new, run, mk, arb)
            age = (now_utc() - datetime.fromisoformat(qt["placed_at"])).total_seconds()
            if still_open and age < ttl - 15:
                keep.append(qt)
            elif still_open:
                self._cancel_quote(qt, run)  # about to expire anyway; replace with a fresh one
        quotes[:] = keep
        live = self.live_now and mk.get("live", "auto") != "never" and self._maker_practiced(mk)
        st["live"] = live
        if self.state.get("halted") or self.state.get("paused"):
            self.cancel_all_quotes(run)
            return
        # 2) where would we like offers now?
        plans = {}
        for tp in self.pairs:
            if not (tp.approved or tp.auto):
                continue
            pb, kb = self._books.get(("polymarket_us", tp.pm.id)), self._books.get(("kalshi", tp.k.id))
            if not pb or not kb:
                continue
            plan = maker.plan_quote(tp, pb, kb, mk, arb)
            if plan and self._room(tp, plan["size"] * (plan["price"] + plan["hedge_ref"]) + 1) > 0:
                plans[(tp.pm.id, tp.k.id)] = plan
        best = dict(sorted(plans.items(), key=lambda kv: -kv[1]["edge"] * kv[1]["size"])[: self._caps(mk, "live" if live else "paper").get("max_quotes", 4)])
        # 3) reconcile: drop offers whose price or side changed, post the missing ones
        mode = "live" if live else "paper"
        mk = self._caps(mk, mode)
        for qt in list(quotes):
            pl = best.get((qt["pm_id"], qt["k_id"]))
            if (not pl or qt["mode"] != mode or (pl["venue"], pl["side"]) != (qt["venue"], qt["side"])
                    or abs(pl["price"] - qt["price"]) > 1e-9):
                self._cancel_quote(qt, run)
                quotes.remove(qt)
        have = {(q["pm_id"], q["k_id"]) for q in quotes}
        budget = mk.get("max_open_quote_usd", 40) - sum(q["price"] * (q["size"] - q["filled"]) for q in quotes)
        for key, pl in best.items():
            if key in have or pl["price"] * pl["size"] > budget:
                continue
            order_id = None
            if mode == "live":
                if (self.balances.get(pl["venue"], 0) < pl["price"] * pl["size"]
                        or self.balances.get(pl["hedge_venue"], 0) < pl["hedge_ref"] * pl["size"]):
                    continue
                try:
                    market = self.pm_by[pl["market_id"]] if pl["venue"] == "polymarket_us" else pl["market_id"]
                    r = self._client(pl["venue"]).place_resting(market, pl["side"], pl["price"], pl["size"], ttl)
                    order_id = r["order_id"]
                except Exception as e:
                    run["errors"].append(f"post offer {pl['market_id']}: {e}")
                    continue
            quotes.append(maker.new_quote(pl, mode, order_id))
            budget -= pl["price"] * pl["size"]
        run["offers"] = len(quotes)

    def _record_marks(self):
        """Price history for every open trade (what it could be sold for), for the trade charts,
        plus unrealized profit/loss. Uses order books already fetched this cycle: no extra requests."""
        now = now_utc()
        stamp = now.replace(second=0, microsecond=0).isoformat()
        for p in self.state["positions"]:
            if p["status"] != "open":
                continue
            mark = None
            if p.get("strategy") in ("quick", "value"):
                b = self._books.get((p["venue"], p["market_id"]))
                bids = (b.yes_bids if p["side"] == "yes" else b.no_bids) if b else []
                mark = bids[0][0] if bids else None
            else:  # both legs: what selling each side would fetch now (settles at $1 together)
                pb, kb = self._books.get(("polymarket_us", p["pm_id"])), self._books.get(("kalshi", p["k_id"]))
                pbid = (pb.yes_bids if p["pm_side"] == "yes" else pb.no_bids) if pb else []
                kbid = (kb.yes_bids if p["k_side"] == "yes" else kb.no_bids) if kb else []
                if pbid and kbid:
                    mark = pbid[0][0] + kbid[0][0]
            if mark is None:
                continue
            marks = p.setdefault("marks", [])
            if not marks or marks[-1][0] < (now - timedelta(minutes=2)).replace(second=0, microsecond=0).isoformat():
                marks.append([stamp, round(mark, 4)])
                del marks[:-300]
            p["mark"] = round(mark, 4)
            p["unrealized_pnl"] = round(p["contracts"] * mark - p["cost"] - p["fees"], 4)

    def _maybe_reset_practice(self) -> bool:
        """Fresh practice account when paper.reset_id changes. Finished practice trades move to
        learned_history so the learner and the 100-trade test still use them; open ones are dropped."""
        rid = str(self.cfg.get("paper", "reset_id", "") or "")
        if not rid or self.state["paper"].get("reset_id") == rid:
            return False
        done = [p for p in self.state["positions"] if p["mode"] == "paper" and p["status"] in ("settled", "closed")]
        hist = self.state.setdefault("learned_history", [])
        hist += [{k: v for k, v in p.items() if k != "marks"} for p in done]
        del hist[:-5000]
        self.state["positions"] = [p for p in self.state["positions"] if p["mode"] != "paper"]
        self.state["quotes"] = [q for q in self.state.get("quotes") or [] if q.get("mode") != "paper"]
        bank = self.cfg.get("paper", "starting_bankroll", 1000)
        self.state["paper"] = {"starting_bankroll": bank, "cash": bank, "reset_id": rid,
                               "reset_at": now_utc().isoformat()}
        self.state["daily_paper"] = {"date": "", "usd": 0.0}
        return True

    # ---------------------------------------------------------------- realistic practice + shadows
    def _slip(self) -> float:
        return (self.cfg.raw.get("learning") or {}).get("paper_slippage", 0.005)

    def _paper_fill(self, ask: float, run: dict) -> float | None:
        """Practice buys pay a little more than the listed price, and some don't fill at all."""
        if random.random() > (self.cfg.raw.get("learning") or {}).get("paper_fill_rate", 0.85):
            run["practice_missed"] = run.get("practice_missed", 0) + 1
            return None
        return round(min(0.99, ask + self._slip()), 4)

    SHADOW_KEYS = ("id", "strategy", "source", "mode", "status", "venue", "market_id", "side", "contracts", "entry",
                   "target", "stop", "exit_by", "opened_at", "cost", "fees", "edge", "feat", "closed_at",
                   "exit_price", "close_reason", "realized_pnl")

    def _shadow_add(self, run: dict, items: list, cfg: dict):
        """Learn from chances it did NOT take: follow each one as an imaginary $10 trade with the same
        exit rules. Doesn't touch the balance or the app's trade list; only feeds the learner."""
        from . import value
        if not (self.cfg.raw.get("learning") or {}).get("shadow", True):
            return
        sh = self.state.setdefault("shadow", [])
        open_keys = {(x["strategy"], x["market_id"], x["side"]) for x in sh if x["status"] == "open"}
        n_open, added = len(open_keys), 0
        arb = self.arb_cfg
        for strat, sig, tp in items:
            if added >= 15 or n_open >= 250:
                break
            key = (strat, sig.market_id, sig.side)
            if key in open_keys or not (0.02 <= sig.ask <= 0.98):
                continue
            n = max(1, int(10 / sig.ask))
            fill = min(0.99, sig.ask + self._slip())
            try:
                if strat == "value":
                    pos = value.new_position(sig, n, fill, quick.fee("kalshi", n, fill, arb), "shadow", cfg)
                else:
                    pos = quick.open_position(sig, n, fill, "shadow", tp, cfg, arb)
                    pos["feat"] = {**(pos.get("feat") or {}), "price": sig.ask}
            except Exception:
                continue
            sh.append({k: pos.get(k) for k in self.SHADOW_KEYS})
            open_keys.add(key)
            n_open += 1
            added += 1
        run["shadow_added"] = added

    def _shadow_exits(self, run: dict):
        sh = self.state.get("shadow") or []
        opn = [x for x in sh if x["status"] == "open"]
        if not opn:
            return
        need = [x["market_id"] for x in opn if ("kalshi", x["market_id"]) not in self._books]
        try:
            for t, b in (self.k.orderbooks(list(dict.fromkeys(need))) if need else {}).items():
                self._books[("kalshi", t)] = b
        except Exception as e:
            run["errors"].append(f"shadow books: {type(e).__name__}")
        arb, closed = self.arb_cfg, 0
        for x in opn:
            cfg = self.cfg.raw.get("value" if x["strategy"] == "value" else "quick") or {}
            b = self._books.get(("kalshi", x["market_id"]))
            bids = (b.yes_bids if x["side"] == "yes" else b.no_bids) if b else []
            bid = bids[0][0] if bids else None
            reason = quick.exit_reason(x, bid, cfg)
            if bid is None:
                if reason:  # expired with nothing to sell into (often settled): not useful data
                    x.update(status="expired", closed_at=now_utc().isoformat())
                continue
            if reason:
                quick.close_position(x, max(0.01, bid - self._slip()), x["contracts"], reason, arb)
                closed += 1
        run["shadow_closed"] = closed
        done = [x for x in sh if x["status"] != "open"]
        if len(done) > 1500:
            drop = {id(x) for x in done[:len(done) - 1500]}
            self.state["shadow"] = [x for x in sh if id(x) not in drop]

    def _history(self, rows: list):
        """Append to our own odds history (sportsbook prices + Kalshi prices side by side, over time).
        Saved with the published state, so it survives GitHub's fresh machines and grows for free."""
        if not rows:
            return
        from .publish import HISTORY_PATH, restore_history
        import json
        restore_history()
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY_PATH.open("a") as f:
            for r in rows:
                f.write(json.dumps(r, separators=(",", ":")) + "\n")

    def _all_practice(self) -> list:
        return (self.state.get("learned_history") or []) + self.state["positions"]

    def _replayed(self) -> list:
        """Crypto value trades replayed on past markets (weekly backtest) as extra learning data."""
        if not hasattr(self, "_replay"):
            from .config import ROOT
            try:
                import json
                d = json.loads((ROOT / "docs" / "data" / "backtest.json").read_text())
                self._replay = [{"strategy": "value", "source": "crypto", "mode": "backtest", "status": "closed",
                                 "edge": t["edge"], "realized_pnl": t["pnl"], "cost": t["contracts"] * t["ask"],
                                 "fees": 0.0, "entry": t["ask"], "opened_at": t["at"],
                                 "feat": {"mins": t.get("hours_left", 0) * 60}}
                                for t in d.get("all") or d.get("recent") or []]
            except (OSError, ValueError, KeyError, TypeError):
                self._replay = []
        return self._replay

    def _avoid(self, key: str, sig, live: bool, run: dict) -> bool:
        """Skip trades in patterns that keep losing. Practice still tries 1 in 5 of them, so the
        bot notices if a pattern starts working again."""
        from . import learner
        why = learner.blocked_by({"entry": sig.ask, "feat": {**(sig.feat or {}), "spread": round(sig.ask - sig.bid, 3) if sig.bid else None},
                                  "opened_at": now_utc().isoformat()}, self.state.get("learning") or {}, key)
        if not why or (not live and random.random() < 0.2):
            return False
        run.setdefault("avoided", {})[why] = run.get("avoided", {}).get(why, 0) + 1
        return True

    def _recent_move(self, ticker: str, book) -> float:
        """How much the YES price moved over roughly the last 2 minutes (+ up, - down)."""
        mid = None
        if book.yes_bids and book.yes_asks:
            mid = (book.yes_bids[0][0] + book.yes_asks[0][0]) / 2
        hist = self.__dict__.setdefault("_px", {}).setdefault(ticker, [])
        t = time.time()
        if mid is not None:
            hist.append((t, mid))
        hist[:] = [x for x in hist if t - x[0] <= 180]
        if mid is None or len(hist) < 2:
            return 0.0
        return mid - hist[0][1]

    @staticmethod
    def _news_times(cr: dict, now) -> list:
        """Scheduled US economic news (Eastern time): listed dates + jobs report (first Friday, 8:30)."""
        from datetime import timezone as tz
        et = timedelta(hours=-5)
        out = []
        for x in cr.get("news_times") or []:
            try:
                out.append((datetime.fromisoformat(str(x)) - et).replace(tzinfo=tz.utc))
            except ValueError:
                pass
        for month_shift in (0, 1):
            y, m = now.year + (now.month - 1 + month_shift) // 12, (now.month - 1 + month_shift) % 12 + 1
            d = datetime(y, m, 1)
            d += timedelta(days=(4 - d.weekday()) % 7)
            out.append((d.replace(hour=8, minute=30) - et).replace(tzinfo=tz.utc))
        return out

    def _news_blackout(self, cr: dict, now) -> str:
        for t in self._news_times(cr, now):
            if t - timedelta(minutes=15) <= now <= t + timedelta(minutes=30):
                return "economic news at " + (t + timedelta(hours=-5)).strftime("%b %d %H:%M ET")
        return ""

    def _crosses_news(self, cr: dict, now, close) -> bool:
        """A market closing within 2 hours after big news is mostly a bet on the news."""
        return bool(close) and any(now < t <= close <= t + timedelta(hours=2) for t in self._news_times(cr, now))

    def _learn(self):
        from . import learner
        q, v = self.cfg.raw.get("quick") or {}, self.cfg.raw.get("value") or {}
        self.state["learning"] = learner.learn(
            self._all_practice() + self._replayed()
            + [x for x in self.state.get("shadow") or [] if x["status"] == "closed"], {"quick": q.get("min_edge", 0.03), "value": v.get("min_edge", 0.05)},
            min_trades=(self.cfg.raw.get("learning") or {}).get("min_trades", 4))

    def _promotion_positions(self, strategy: str, default_edge: float) -> list:
        """Practice trades taken only while exploring don't prove the real-money rule."""
        from . import learner
        lrn = self.state.get("learning") or {}
        return [p for p in self._all_practice()
                if not (p.get("strategy") == strategy and p["mode"] == "paper")
                or learner.counts_for_promotion(p, lrn, default_edge)]

    def _cooling(self, strategy: str, cfg: dict) -> set:
        """Markets where a trade just closed: leave them alone for a while (no instant re-buys)."""
        since = (now_utc() - timedelta(minutes=cfg.get("cooldown_minutes", 30))).isoformat()
        return {p["market_id"] for p in self.state["positions"] if p.get("strategy") == strategy
                and str(p.get("closed_at") or "") >= since}

    def _explore_cfg(self, base: dict) -> dict:
        """Looser rules for practice money, so it learns from borderline trades too."""
        ex = self.cfg.raw.get("learning") or {}
        if not ex.get("explore", True):
            return base
        return dict(base, min_edge=ex.get("explore_min_edge", 0.0), max_gap=ex.get("explore_max_gap", 0.6),
                    min_fair=ex.get("explore_min_fair", 0.02), max_fair=ex.get("explore_max_fair", 0.98),
                    min_profit_usd=0.0)

    def _morning_report(self):
        """Once a day after 7am New York time: write the report and send it to the phone."""
        from zoneinfo import ZoneInfo
        from .state import daily_report
        ny = datetime.now(ZoneInfo("America/New_York"))
        if ny.hour < 7 or (self.state.get("report") or {}).get("date") == ny.date().isoformat():
            return
        r = daily_report(self.state)
        r["date"] = ny.date().isoformat()
        self.state["report"] = r
        lines = [f"{k}: {v['closed']} closed, {'+' if v['pnl'] >= 0 else ''}{v['pnl']:.2f}" for k, v in r["by_strategy"].items()]
        notify(f"Morning report: {'+' if r['closed_pnl'] >= 0 else ''}{r['closed_pnl']:.2f} closed overnight",
               "\n".join(lines + [f"Fees {r['fees']:.2f} · {r['open_positions']} open (${r['open_at_stake']:.2f} at stake)"
                                   f" · {r['failed_orders']} failed orders · {'real money' if r['real_money'] else 'practice'}"]),
               "default", "sunrise")

    def _loss_stop(self, run: dict) -> bool:
        """Pause automatically if settled trades lost more than the weekly limit."""
        limit = (self.cfg.raw.get("risk") or {}).get("max_weekly_loss", 50)
        since = (now_utc() - timedelta(days=7)).isoformat()
        mode = "live" if self.live_now else "paper"
        if mode == "paper":
            return False  # practice losses are learning data; the loss limit protects real money only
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
    def _risk(self, mode: str) -> dict:
        """Real money uses your limits. Practice money gets its own, much larger limits so it can
        take every opportunity and learn (it is still bounded by the pretend bankroll)."""
        risk = dict(self.cfg.raw.get("risk") or {})
        if mode != "live":
            pr = (self.cfg.raw.get("learning") or {}).get("practice_limits") or {}
            big = 10 ** 9
            risk.update({"max_usd_per_day": big, "max_open_exposure": big, "max_usd_per_pair": big,
                         "max_usd_per_event": big, "max_open_positions": big, "max_weekly_loss": big,
                         "max_days_to_close": big, **pr})
        return risk

    def _caps(self, strat_cfg: dict, mode: str) -> dict:
        """Per-strategy caps: yours for real money, much bigger for practice (more data to learn from)."""
        if mode == "live":
            return strat_cfg
        pr = (self.cfg.raw.get("learning") or {}).get("practice_caps") or {}
        big = 10 ** 9
        return dict(strat_cfg, **{"max_open_exposure": big, "max_new_per_cycle": big, "max_per_event": big,
                                  "max_quotes": 50, "max_open_quote_usd": big, **pr})

    def _daily_key(self, mode: str) -> str:
        return "daily" if mode == "live" else "daily_paper"

    def _daily_remaining(self, mode: str | None = None) -> float:
        mode = mode or ("live" if self.live_now else "paper")
        key, today = self._daily_key(mode), now_utc().date().isoformat()
        if (self.state.get(key) or {}).get("date") != today:
            self.state[key] = {"date": today, "usd": 0.0}
        return max(0.0, self._risk(mode).get("max_usd_per_day", 250) - self.state[key]["usd"])

    def _daily_add(self, mode: str, usd: float):
        self._daily_remaining(mode)
        self.state[self._daily_key(mode)]["usd"] += usd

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
            if n_open >= self._risk("live" if self.live_now else "paper").get("max_open_positions", 15):
                run["notes"].append("max open positions reached")
                break
            if opp.profit < cfg.get("arb", "min_profit_usd", 0.5) or (opp.suspect and self.live_now):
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
                self._daily_add(pos["mode"], opp.cost + opp.fees)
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
        if self._maybe_reset_practice():
            run["notes"].append("practice account reset to the starting balance (lessons kept)")
        self.state["mode"] = self.cfg.mode_label
        self.state["host"] = host()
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
                # what each strategy is doing, for the app's strategy cards
                "strategies": {
                    "quick": "watch" if not (self.cfg.raw.get("quick") or {}).get("trade", True) else "on",
                    "crypto": "watch" if not ((self.cfg.raw.get("value") or {}).get("crypto") or {}).get("trade", True) else "on",
                    "sports": ("on" if os.getenv("ODDS_API_KEY") else "needs key"),
                    "longshot": "on" if (self.cfg.raw.get("longshot") or {}).get("enabled") else "off",
                    "maker": "on" if (self.cfg.raw.get("maker") or {}).get("enabled") else "off",
                    "arb": "on",
                },
                "odds_key": bool(os.getenv("ODDS_API_KEY")),
            }
            max_usd = min(self.cfg.get("risk", "max_usd_per_trade", 50), self._daily_remaining())
            if not self.cfg.live:
                if not (self.cfg.raw.get("learning") or {}).get("practice_unlimited", True):
                    max_usd = min(max_usd, self.state["paper"]["cash"])
            opps = self.price_pairs(run, max_usd) if max_usd > 1 else []
            run["opportunities"] = len(opps)
            self.state["opportunities"] = [o.to_dict() for o, _ in opps[:60]]
            if trade:
                self.trade(opps, run)
                self.quick_trades(run)
                self.value_trades(run)
                self.longshot_trades(run)
                self.market_make(run)
        except Exception as e:
            log.exception("cycle failed")
            run["errors"].append(f"cycle: {type(e).__name__}: {e}")
        self._morning_report()
        self._learn()
        self._record_marks()
        run["errors"] = run["errors"][:20]
        run["seconds"] = round(time.time() - t0, 1)
        self.state["runs"].append(run)
        self.state["stats"] = compute_stats(self.state)
        if self.persist:
            save_state(self.state)
        return run

    def _maybe_resume(self):
        """A 'resume' from the phone (resume.txt newer than the halt) clears a safety halt.
        A weekly-loss stop caused only by practice money is lifted automatically: that limit
        protects real money, and practice losses are learning data."""
        if self.state.get("halted") and str(self.state.get("halt_reason", "")).startswith("Losses this week"):
            since = (now_utc() - timedelta(days=7)).isoformat()
            real_losses = any(p["mode"] == "live" and p.get("realized_pnl", 0) < 0
                              and str(p.get("settled_at") or p.get("closed_at") or "") >= since
                              for p in self.state["positions"])
            if not real_losses:
                self.state["halted"], self.state["halt_reason"] = False, ""
                return
        if not self.state.get("halted") or not RESUME_PATH.exists():
            return
        resumed_at = RESUME_PATH.read_text().strip()
        if resumed_at and resumed_at > str(self.state.get("halted_at") or ""):
            self.state["halted"], self.state["halt_reason"] = False, ""

    def loop(self, minutes: float):
        deadline = time.time() + minutes * 60
        on_server = host() == "server"
        interval = self.cfg.get("loop", "server_interval_seconds" if on_server else "interval_seconds", 20)
        publish_every = 30 if on_server else 120
        last_check = 0.0
        while True:
            # GitHub steps aside while the always-on server is running (checked every ~2 minutes)
            if host() == "github" and time.time() - last_check > 120:
                last_check = time.time()
                if server_alive():
                    log.info("always-on server is running: GitHub instance stepping aside")
                    self.yielded = True
                    break
            refresh = time.time() - self.markets_refreshed_at > 600
            run = self.cycle(refresh=refresh)
            log.info("cycle: %s", {k: run[k] for k in ("opportunities", "trades", "books", "seconds")})
            if self.persist:
                publish(min_interval=publish_every)  # live results for the app
            if time.time() + interval >= deadline:
                break
            time.sleep(interval)
        self.cancel_all_quotes()  # never leave offers on the book between runs
        if self.persist:
            save_state(self.state)
            publish(force=True)
