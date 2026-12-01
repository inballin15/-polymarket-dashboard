"""CLI.

  python -m arbbot run                    one cycle (paper unless live is fully enabled)
  python -m arbbot run --loop-minutes 50  keep scanning for 50 minutes
  python -m arbbot scan                   find opportunities, never trade
  python -m arbbot label                  label ML match candidates (y/n) to train the matcher
  python -m arbbot train                  train the match classifier on your labels
  python -m arbbot status                 print current state summary
  python -m arbbot check-auth             verify Kalshi / Polymarket credentials
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from .config import CANDIDATES_PATH, load_config


def _print_opps(state: dict):
    opps = state.get("opportunities") or []
    if not opps:
        print("No arbitrage opportunities above threshold right now.")
    for o in opps[:20]:
        tag = "APPROVED" if o["approved"] else f"ml p={o['match_prob']:.2f}"
        print(f"[{tag}] profit ${o['profit']:.2f} ({o['edge']*100:.1f}c/contract, {o['contracts']} contracts)\n"
              f"   PM  {o['pm_side'].upper():3} @ {o['pm_avg']:.3f}  {o['pm_text'][:90]}\n"
              f"   K   {o['k_side'].upper():3} @ {o['k_avg']:.3f}  {o['k_text'][:90]}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="arbbot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--loop-minutes", type=float, default=0)
    sub.add_parser("serve", help="run forever (always-on server)")
    bt = sub.add_parser("backtest", help="replay the crypto value strategy on settled markets")
    bt.add_argument("--days", type=int, default=14)
    sub.add_parser("should-run", help="exit 1 if an always-on server is already running")
    sub.add_parser("scan")
    sub.add_parser("label")
    sub.add_parser("train")
    sub.add_parser("status")
    sub.add_parser("check-auth")
    c = sub.add_parser("control", help="apply a phone command, e.g. 'arbbot: pause'")
    c.add_argument("title")
    c.add_argument("--note", default="")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()

    if args.cmd == "backtest":
        from .backtest import run as backtest
        from .config import ROOT
        from .kalshi import KalshiClient
        from .state import save_json
        res = backtest(KalshiClient(), cfg.raw, days=args.days)
        save_json(res, ROOT / "docs" / "data" / "backtest.json")
        print(json.dumps({k: v for k, v in res.items() if k != "recent"}, indent=1))
        return 0

    if args.cmd == "should-run":
        from .publish import server_alive
        alive = server_alive()
        print("always-on server is running: GitHub instance not needed" if alive else "no server running")
        return 1 if alive else 0

    if args.cmd == "serve":
        import os
        os.environ.setdefault("ARBBOT_SERVER", "1")
        from .bot import Bot
        import signal
        bot = Bot(cfg)

        def _stop(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, _stop)  # systemd stop / restart
        print(f"Serving forever. Mode: {cfg.mode_label}")
        try:
            bot.loop(minutes=10 ** 9)
        except KeyboardInterrupt:
            print("stopping: pulling all standing offers")
        finally:
            bot.cancel_all_quotes()
            from .state import save_state
            from .publish import publish
            save_state(bot.state)
            publish(force=True)
        return 0

    if args.cmd in ("run", "scan"):
        from .bot import Bot
        bot = Bot(cfg)
        print(f"Mode: {cfg.mode_label}")
        if args.cmd == "run" and args.loop_minutes > 0:
            bot.loop(args.loop_minutes)
            if bot.yielded:
                from .config import ROOT
                (ROOT / "YIELDED").write_text("server running\n")
        else:
            run = bot.cycle(trade=args.cmd == "run")
            from .publish import publish
            publish(force=True)
            print(json.dumps({k: v for k, v in run.items() if k != "at"}, indent=1))
        _print_opps(bot.state)
        return 0

    if args.cmd == "control":
        from .control import ControlError, apply
        try:
            cmd, msg = apply(args.title, note=args.note)
        except ControlError as e:
            print(f"Couldn't do that: {e}")
            return 2
        print(f"COMMAND={cmd}")
        print(msg)
        return 0

    if args.cmd == "train":
        from .matcher import train
        print(train())
        return 0

    if args.cmd == "label":
        from .matcher import append_label
        if not CANDIDATES_PATH.exists():
            print("No candidates yet — run `python -m arbbot scan` first.")
            return 1
        cands = json.loads(CANDIDATES_PATH.read_text())["candidates"]
        print("For each pair: y = same event & same resolution, n = different, s = skip, q = quit\n")
        n = 0
        for c in cands:
            print(f"\n[p={c['prob']:.2f} sim={c['similarity']:.2f}]")
            print(f"  POLYMARKET: {c['pm_text']}  (closes {c['pm_close']})")
            print(f"  KALSHI:     {c['k_text']}  (closes {c['k_close']})")
            a = input("  match? [y/n/s/q] ").strip().lower()
            if a == "q":
                break
            if a in ("y", "n"):
                append_label(c, 1 if a == "y" else 0)
                n += 1
        print(f"\nSaved {n} labels. Run `python -m arbbot train` when you have 20+.")
        return 0

    if args.cmd == "status":
        from .state import load_state
        s = load_state(cfg.get("paper", "starting_bankroll", 1000))
        print(f"Mode: {cfg.mode_label} | halted: {s['halted']} {s['halt_reason']}")
        print(json.dumps(s.get("stats", {}), indent=1))
        _print_opps(s)
        return 0

    if args.cmd == "check-auth":
        from .kalshi import KalshiClient
        from .polymarket import PolymarketClient
        ok = True
        k = KalshiClient()
        if k.can_trade:
            try:
                print(f"Kalshi OK — balance ${k.balance():.2f}")
            except Exception as e:
                ok = False
                print(f"Kalshi auth FAILED: {e}")
        else:
            print("Kalshi: no credentials set (KALSHI_API_KEY_ID, KALSHI_PRIVATE_KEY)")
        if cfg.polymarket_venue == "us":
            from .polymarket_us import PolymarketUSClient
            u = PolymarketUSClient()
            if u.can_trade:
                try:
                    print(f"Polymarket US OK — buying power ${u.balance():.2f}")
                except Exception as e:
                    ok = False
                    print(f"Polymarket US auth FAILED: {e}")
            else:
                print("Polymarket US: no credentials set (POLYMARKET_KEY_ID, POLYMARKET_SECRET_KEY)")
        else:
            p = PolymarketClient()
            if p.can_trade:
                try:
                    p._client()
                    print("Polymarket (international) OK — API creds derived")
                except Exception as e:
                    ok = False
                    print(f"Polymarket auth FAILED: {e}")
            else:
                print("Polymarket: no credentials set (POLY_PRIVATE_KEY [, POLY_FUNDER])")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
