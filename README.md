# Polymarket ⇄ Kalshi Arbitrage Bot

> **Venue:** by default the bot trades **Polymarket US** (polymarket.us), the CFTC-regulated exchange open to US residents. Set `polymarket.venue: international` in `config.yaml` to use polymarket.com instead, which is **not** available to US persons.

Finds markets that are listed on **both** Polymarket and Kalshi, checks the live
order books, and buys YES on one venue + NO on the other when the two together
cost less than $1 after fees. That locks in a profit, *if both markets resolve
on the same outcome*.

- **Runs on GitHub Actions**: every 15 minutes, scans for about 13 minutes
- **Dashboard on GitHub Pages**: `docs/index.html` shows opportunities, positions, P&L and ML-proposed pairs
- **Machine-learning matcher**: TF-IDF finds candidate pairs, then a logistic-regression classifier scores them. You can retrain it on your own labels.
- **Paper trading by default**. Live trading needs two separate switches turned on.
- **Sanity cap**: any "arbitrage" with an edge above 15¢ (`arb.max_edge`) is almost always two markets that only look alike. It is shown as suspect and never traded.

> ⚠️ **Read before using real money.**
> - **Resolution risk is the real risk.** Two markets that look the same can resolve differently because of different dates, time zones, data sources or wording. If that happens, you can lose **both** legs. Live mode only trades pairs that **you** approved in `pairs.yaml`.
> - **Leg risk.** One leg can fill and the other can fail. The bot retries, then tries to unwind. If both fail, it **halts** and marks the position `unhedged`.
> - **Access and legality.** Polymarket's international exchange blocks US users and US IP addresses, and **GitHub's runners are in the US**. Kalshi requires KYC'd accounts. Check that you are allowed to trade on both venues from where the bot runs. If you're not, run it on a server in a jurisdiction where you are, or stay in paper mode.
> - **Speed.** Real arbitrage gaps often close within seconds. A free GitHub runner is not a low-latency trading server. Expect to catch the slower, larger gaps, not all of them.
> - None of this is financial advice.

## Quick start (paper mode, about 5 minutes)

1. **Merge this into your default branch**. GitHub only runs scheduled workflows from the default branch.
2. **Turn on the dashboard**: Settings → Pages → *Deploy from a branch* → `main` / `/docs`.
   It will be at `https://<your-user>.github.io/<repo>/`.
3. **Allow the bot to save state**: Settings → Actions → General → Workflow permissions → *Read and write*.
4. **Start it**: Actions tab → *Arb bot* → *Run workflow*. After that it runs every 15 minutes by itself.

Paper mode needs no API keys. It uses public market data and a simulated $1,000 bankroll (`config.yaml`).

## Does it need Claude or my computer?

No. Once it's merged into `main` and the workflow is enabled, it runs on GitHub's servers every 15 minutes by itself. It doesn't need this chat or your phone to stay open. Because the repo is public, GitHub Actions minutes and Pages are free.

> **Privacy:** in a public repo, anyone can see the dashboard data (positions, P&L) and your `pairs.yaml`. API keys stored as **secrets** are never visible. To make everything private, make the repo private. GitHub Pages on a private repo needs GitHub Pro, and private repos only get a monthly minutes allowance, so lower the schedule (e.g. `*/30`) and `LOOP_MINUTES`.

## Phone app

The dashboard is an installable web app:

- **iPhone (Safari):** open the dashboard URL → Share → **Add to Home Screen**
- **Android (Chrome):** open the URL → tap **Install** (or menu → *Add to Home screen*)

It opens full-screen with tabs for Home, Opportunities, Positions, Pairs and Controls. It refreshes every minute and works offline with the last data. The Controls tab links to run, pause (`BOT_HALT`), stop and edit settings on GitHub. The **GitHub mobile app** works for these too.

### Controlling it from your phone

Everything is one tap in the app. The **Controls** tab has *Scan now* and *Pause / Resume*. Each pair on the **Pairs** tab has *Same bet* / *Not the same*. Each button opens a pre-filled GitHub issue (e.g. `arbbot: pause`). Tap **Submit new issue**, and `.github/workflows/control.yml` carries it out, replies ✅ and closes the issue, usually within a minute. Only issues opened by the repository owner are obeyed.

| Issue title | What it does |
|---|---|
| `arbbot: run` | Starts a scan now |
| `arbbot: pause` / `arbbot: resume` | Stops / restarts trading. Resume also clears a safety halt |
| `arbbot: approve \| <kalshi ticker> \| <polymarket slug>` | Approves a pair for live trading |
| `arbbot: approve-inverted \| … \| …` | Approves a pair where Polymarket YES = Kalshi NO |
| `arbbot: reject \| … \| …` | Rejects a pair: it is never proposed or traded again |

### Push alerts (optional)

1. Install the free **ntfy** app (iOS / Android) and subscribe to a long, random topic name, e.g. `arbbot-7f3k9q2x`.
2. Add a repository secret `NTFY_TOPIC` with that same name.

You'll get a notification for every trade, settlement, resolution mismatch and halt. Anyone who knows the topic name can read it, so keep it unguessable.

## How it works

```
every cycle:
  settle    -> check whether markets in open positions have resolved; pay out
  fetch     -> top ~600 Polymarket markets + all open Kalshi events
  match     -> TF-IDF recall  ->  ML classifier precision  ->  proposed pairs
               + your approved pairs from pairs.yaml
  price     -> fetch both order books, walk the asks level by level while each
               extra contract still clears min_edge after Kalshi's fee
               (ceil(0.07 * C * P * (1-P)))
  trade     -> risk checks -> paper fill, or live: Kalshi FOK -> Polymarket FOK
  save      -> docs/data/state.json (dashboard reads it)
```

| File | What it does |
|---|---|
| `arbbot/kalshi.py` | Kalshi v2 API: events/markets, order books, RSA-PSS signed orders |
| `arbbot/polymarket_us.py` | Polymarket US: gateway markets/books/settlement, Ed25519-signed v2 FOK orders |
| `arbbot/polymarket.py` | International Polymarket: Gamma API markets, CLOB books, orders via `py-clob-client` |
| `arbbot/matcher.py` | ML pair matching: features, model, training |
| `arbbot/arb.py` | Fee model and order-book walking (the arbitrage math) |
| `arbbot/executor.py` | Paper and live execution, leg-risk handling |
| `arbbot/bot.py` | The main cycle and risk limits |
| `config.yaml` | Thresholds, risk limits, bankroll |
| `pairs.yaml` | Pairs you approved (the only pairs traded live) |
| `docs/` | GitHub Pages dashboard |

### Polymarket US specifics

- Each market is one instrument on the YES book. Buying NO at `q` is sent as an ASK (sell YES) at `1 − q`. The bot handles this.
- API taker fee is `0.0695 × C × p × (1 − p)`, and the bot includes it in every opportunity. The 70% API taker rebate (through Dec 31, 2026) is paid back weekly, so it isn't counted up front. Treat it as extra profit.
- Sports moneylines with team-name outcomes and Over/Under markets are skipped, because their YES side can't be safely matched to Kalshi.

## Approving pairs

The dashboard lists **Proposed pairs** that the ML model thinks are the same event.

1. Click **Copy YAML** and paste the snippet into `pairs.yaml`.
2. Open both markets and **read the resolution rules**: dates, time zone, source, edge cases.
3. If Polymarket YES means the same as Kalshi NO, set `invert: true`.
4. Set `approved: true` and commit.

## Training the ML matcher

Out of the box, the matcher uses a hand-tuned prior. To fit it to the kinds of markets you trade:

```bash
pip install -r requirements-bot.txt
python -m arbbot scan      # fetches markets, writes docs/data/candidates.json
python -m arbbot label     # answer y/n for each candidate pair
python -m arbbot train     # needs 20+ labels; saves models/matcher.pkl
git add data/labeled_pairs.csv models/matcher.pkl && git commit -m "train matcher" && git push
```

The dashboard chip changes from `matcher: prior` to `matcher: trained (N labels)`.

## Fully automatic trading (autopilot)

The bot runs non-stop and trades **on its own**. There's nothing to approve.

**How it decides a match is safe to trade.** A matched pair is traded only if it passes *all* of these checks (`arbbot/autopilot.py`):

1. The market titles match very strongly (ML score ≥ 0.97).
2. The **official settlement rules** of both markets agree: same people (including Jr./III), same numbers, thresholds and dates, same kind of event (win / qualify / finalist / stat line), same direction, same year.
3. Both markets close within 21 days of each other, and the money isn't locked up for more than 120 days.

On real data from Nov 30, 2026, 192 of 300 candidate pairs passed. Different players, dates, opponents, years, and "Trump vs Trump Jr." were all rejected.

**Limits that cap what can be lost** (all changeable in the app → Controls → Real money):

| Limit | Default |
|---|---|
| Most money in trades at once | $300 |
| Most per auto-checked trade | $15 |
| Most new money per day | $150 |
| Most in one pair / one event | $50 / $100 |
| Pause if settled losses in 7 days reach | $30 |
| Minimum locked profit per $1 contract (after fees) | 2¢ |

The bot also:
- **adds to a pair again** when the gap reappears, up to the pair limit;
- **puts money first where it's locked up the shortest time**, ranking trades by profit per day;
- **blocks a pair and pauses** if two markets ever settle differently;
- **pauses itself** if one side of a trade can't be filled or undone.

**Second strategy: quick trades** (`arbbot/convergence.py`, `quick:` in config.yaml). When one exchange sells a side clearly below what the other exchange values it at (the midpoint of a tight reference market), the bot buys it there and sells once the price recovers 70% of the gap. It aims for at least 3¢ per contract after both fees. These trades are **not** locked in, so each one has a 5¢ stop-loss, a 3-day time limit and a $10 size, with $100 total in quick trades. It runs **one quick trade per matched pair**. Quick and value trades use pretend money until they have **100 practice trades with a positive total, enough wins, and profit per trade clearly above zero (95% confidence)**. Only then do they use real money, and they drop back to practice by themselves if the last real ones lose overall. Exits still run while the bot is paused.

**Third strategy: market making** (`arbbot/maker.py`, `maker:` in config.yaml). Instead of paying to take prices, the bot posts its own buy offers (post-only, so it never takes liquidity). Each offer is priced so that if someone sells to it, buying the opposite side on the other exchange right away locks in at least 2¢ after all fees. Posting is free on Polymarket US and cheap on Kalshi, and the bot earns the spread instead of paying it. On Nov 30 it found 3 profitable offers among 116 pairs, at a time when taking prices found 0.
- Offers are small ($10, at most 4 at once, $40 total) and **expire by themselves after 3 minutes**, so nothing is left on the book if the bot stops. They are also pulled whenever the bot pauses or shuts down.
- If an offer fills but the hedge is gone, the bot sells back what it bought (a small loss) rather than hold a one-sided bet. If even that fails, it stops trading and alerts you.
- It practices first: real money only after 10 practice fills with at most 30% needing a sell-back. Practice fills are estimated from the order book, so they're optimistic.

**Fees:** Polymarket US refunds 70% of API taker fees through Dec 31, 2026. The bot counts that (0.0695 becomes 0.0209 per C·P·(1−P)) and switches back to the full fee after `polymarket_us_rebate_until`.

**Speed:** all Kalshi order books come in one request per 100 markets (`GET /markets/orderbooks`).

## Always-on server (optional, faster)

On GitHub the bot checks prices about every 30–60 seconds. On a small server ($5–10/month) it checks about **every 9 seconds** (measured), so it reacts much sooner to gaps and to fills on its offers.

- **Setup from your phone:** app → Controls → *Always-on server*. Paste your keys and a fine-grained GitHub token (this repo only, Contents read & write). Tap **Copy setup script**, then paste it as the server's initialization script (e.g. DigitalOcean, Ubuntu 24.04, cheapest plan, New York). The script (`deploy/server-setup.sh`) installs the bot as a service that restarts itself and loads new code nightly.
- **Automatic handover:** the server publishes as `host: server`. While it's fresh, the GitHub workflow steps aside: it doesn't run, doesn't chain, and pulls its offers. If the server stops publishing for 5 minutes, GitHub takes over again on its next scheduled check (≤ 30 min), starting from the latest published state.
- Stopping the server (or deleting it) cancels its offers first.

**Real money starts by itself.** With `mode: live` (the default), the bot practices with pretend money until both exchanges are connected and funded, then trades real money automatically. **Practice only** in the app switches that off.

**One-time setup** (the app's checklist, Controls → Real money):

1. **Kalshi**: sign up and verify your identity, then *Profile Settings → API Keys → Create New API Key*. Keep the default key type and don't set an IP allowlist.
2. **Polymarket US**: sign up and verify your identity in the app, then create a key at polymarket.us/developer.
3. **Paste the 4 keys into GitHub secrets.** The app has copy buttons for `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY`, `POLYMARKET_KEY_ID`, `POLYMARKET_SECRET_KEY`.
4. **Fund both exchanges**, roughly 50/50.

The bot publishes only ✓/✗ for setup, never your balances. Live positions and P&L are visible in this public repo's data. Make the repo private (GitHub Pro) to hide them.

### Stopping the bot

- Add a file named `KILL_SWITCH` to the repo root and push, **or**
- set the repository variable `BOT_HALT=1`, **or**
- disable the *Arb bot* workflow in the Actions tab.

If the bot halts itself because of an unhedged leg, fix the position by hand. Then set `"halted": false` in `docs/data/state.json`.

## Running somewhere faster

GitHub Actions is convenient but slow. On any always-on server, run:

```bash
pip install -r requirements-bot.txt py-clob-client
export LIVE_TRADING=... KALSHI_API_KEY_ID=... KALSHI_PRIVATE_KEY="$(cat kalshi.pem)" POLY_PRIVATE_KEY=...
python -m arbbot run --loop-minutes 100000
```

## Tests

```bash
python -m pytest -q
```

## Legacy app

`app.py` is the original single-file Streamlit paper trader, which uses `requirements.txt`. It is unchanged and separate from the bot.
