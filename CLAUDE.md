# Arb Bot — notes for Claude

Read this first; avoid re-reading big files. Owner is non-technical, in New York (US Eastern time),
talks via the phone app. Keep answers short and plain. Practice money only for now; real money is
deferred until there is enough data (don't push it).

## Quick status (cheap — use this instead of downloading state)
`python3 tools/status.py [--since-hours N]` → balance, P&L/win rate by strategy, exits, what the
learner blocks, promotion progress, recent errors. Published state (~2 MB) lives on branch
`bot-state` (`state.json`); read via raw.githubusercontent.com (contents API fails >1 MB).

## What it is
Autonomous trading bot for Polymarket US + Kalshi, runs on GitHub Actions (`bot.yml`, 50-min loops
that re-dispatch themselves; `concurrency` queues the next run, so new code only starts after the
running loop ends — cancel the in-progress run + dispatch to apply immediately). Phone app = PWA in
`docs/` on GitHub Pages (`docs/index.html`, single file, bump `APP_VERSION` on every change; it
auto-updates). Phone commands arrive as GitHub issues → `control.yml` → `arbbot/control.py`.

## Code map (arbbot/)
- `bot.py` — cycle: settle → refresh → price_pairs → arb trade → quick_trades → value_trades →
  market_make → report → `_learn` → marks. Practice vs real limits: `_risk/_caps/_daily_remaining(mode)`.
  `_maybe_reset_practice` (config `paper.reset_id`), `_avoid` (learned blocks; practice still tries 1 in 5),
  `_news_blackout`, `_recent_move` (no falling knives), `_cooling` (30-min re-entry cooldown).
- `convergence.py` = quick trades (signals, exit_reason, promotion `proven/progress`).
- `value.py` = crypto (median spot of Coinbase/Kraken/Bitstamp/Gemini like the CF index + realized/short vol, Deribit DVOL blend, fat-tail mixture,
  60s settlement averaging) and sports (Odds API, needs ODDS_API_KEY — not set yet).
- `learner.py` = edge threshold per strategy with built-in priors + "avoid" patterns
  (price band, minutes left, spread, time of day, 15-min). Learns from practice + `learned_history`
  + shadow trades (`state["shadow"]`: skipped chances followed as imaginary $10 trades)
  + weekly backtest trades (`docs/data/backtest.json` "all").
- `maker.py` market making, `backtest.py`, `state.py` (stats/report), `control.py`.
- Config: `config.yaml` (sections quick/value/maker/learning/risk/paper).

- Sports odds: free plan = 500 credits/month. `value.poll_due` spreads them evenly, free `/events`
  check skips sports with no games in 36h. Every poll + Kalshi prices (every 10 min) are appended to
  our own history `data/odds_history.jsonl`, saved on the `bot-state` branch next to state.json.

## Rules we agreed
- Entries skip thin books (spread > 6¢ or no bid); stop measured from entry bid; sell at target
  (no trailing — owner wants to take profit when it's there).
- Practice: no limits (`learning.practice_unlimited`), but realistic fills (15% miss, 0.5¢ slippage). Real money: 100 practice trades, positive,
  win rate, t-stat ≥ 1.65 per strategy.
- App style: Robinhood-like home, green/red dots, US Eastern / local times.

## Research already done (don't redo)
- Crypto value vs our pricing model: lost ~$770 in practice (Dec 1-2) -> watch-only (`value.crypto.trade: false`; sports value still trades once ODDS_API_KEY is set).
- Quick cross-exchange trades: lost -> watch-only (`quick.trade: false`).
- Long-shot bias on Kalshi (Dec 2, ~2,700 settled markets, random entry times): no edge either way
  after spread + fees -> `longshot.enabled: false`. Scripts were in the session scratchpad only.
- Practice reset to $500 on Dec 2 (`paper.reset_id`), lessons kept.

## Workflow
Branch `claude/lucid-cori-0nc0jm` → PR → merge only when CI (`test`) is green → restart bot if needed.
Tests: `python -m pytest -q`. `gh` porcelain is blocked; use `gh api` REST.
