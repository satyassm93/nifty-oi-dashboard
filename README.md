# Nifty OI Dashboard

Local web dashboard for day-to-day Nifty trading: OI, writers, walls, S/R + demand/supply zones,
underlying stocks, momentum, expected move, futures build-up, next-day prep, and a news/events column.

## Start
Double-click `start_dashboard.bat`, or run this in PowerShell:

    python server.py

Then open http://127.0.0.1:8050. Keep the window open during market hours. The server saves an OI
snapshot every 5 minutes (`data/oi_snapshots_YYYY-MM-DD.json`), and the intraday PCR trend and the
"change since last refresh" values are built from those snapshots.

## Set up
1. Install Python 3.12 or newer.
2. Clone or download this repo, then install the libraries: `python -m pip install -r requirements.txt`
3. Get your own Upstox API access token. Put it in a file **outside the repo**, `~/.nifty-dashboard/.env`
   (Windows: `%USERPROFILE%\.nifty-dashboard\.env`), with one line: `UPSTOX_ACCESS_TOKEN=<your token>`.
   Or set `NIFTY_DASH_ENV` to another file, or set the `UPSTOX_ACCESS_TOKEN` environment variable.
4. Run `python server.py` and open http://127.0.0.1:8050.

## Security
- **Never commit a token.** Anyone holding your access token can act on your Upstox account until it expires. If one
  leaks, revoke it at Upstox first; deleting the file or commit is not enough.
- The dashboard only reads market data. It contains no order-placing code.
- The server listens on `127.0.0.1` only and has no login. Do not expose it to the internet. To reach it from your other
  devices use a private network, and add that host name to `NIFTY_DASH_HOSTS` (comma separated). Other names get a 403.

## Refresh rules
| Data | Auto refresh | On browser reload / "Refresh all" |
|---|---|---|
| Option chain OI | every 5 min | yes (throttled to once per 45 s) |
| Prices, candles, zones, stocks, sectors, FII/DII | every 10 min | yes |
| News, events, global markets | every 10 min | yes |

The price strip in the top bar (Nifty, futures, Bank Nifty, VIX) refreshes every 30 s with one light Upstox call.

## Data sources
- **Option chain OI and premiums:** Upstox API (`/v2/option/chain`). This endpoint is a snapshot that can trail the tick
  feed by a few seconds, so for strikes within ATM ± 20 the server overwrites LTP and OI with live Upstox market quotes,
  and records how many seconds ago the ATM option last traded.
- **Prices and candles:** Upstox (live).
- **NSE website:** only sector indices, breadth and FII/DII. These arrive 1-2 min late, which the page shows.
- **Yahoo:** global markets. **Google News / ET RSS:** headlines.

## Error handling
- Status lights (top right): Prices / OI / Market / News. Green = fresh, amber = older than expected or a partial
  failure, red = failed. Hover a light to see the reason.
- Red banner: Upstox token expired or missing, dashboard server not running, or a source failing. The page keeps the
  last good data but marks it **STALE / NOT LIVE** with the time it is from.
- Amber bar: partial problems (one feed down, NSE data delayed, Upstox ATM options not trading recently).

## Walls (section 03)

`walls.py` builds the section: five call and five put strikes (the 100-point strikes just above and below Nifty plus the biggest walls ahead), then one row per big strike with its
OI path, the change over about 30 minutes, who is acting and one status (weakening = lost 6% and 10L or more, the same rule as the
early-warning engine). Up to five walls ahead of the price and two crossed ones are listed per side.

## Order flow (section 06)

`orderflow.py` keeps one Upstox V3 websocket open from 9:15 to 15:30 for the nearest Nifty future ("full" mode, 5 depth levels)
and the Nifty index. It uses one of the two feed connections Upstox allows per user.

- Quantity traded at or above the offer = bought, at or below the bid = sold. Upstox sends about one update a second, so this is
  an estimate. Volume matched Upstox's own 1-min candles in a live MCX test on 14-Dec-2026.
- Every trade message is saved in `data/orderflow/NIFTY_FUT_<date>.csv`. Trades made while the
  server is off are counted as missed, never as buys or sells. Past order flow cannot be downloaded.
- Not tested yet: it raises no alerts and does not move the direction needle.

## Support, resistance and timeframes

- **Turning zones** (`levels.py`): price areas where 1H, 4H and daily candles turned on two or more days (last 30
  sessions). 1H and 4H candles are built from 15-min candles, aligned to 9:15. Chart layer is off by default.
- **Demand/supply zones:** 15 min, 1H, 4H and daily candles.
- **Held x of y:** days that reached the zone and did not close through it. Today counts only after 15:30.
- Tested on 468 days (Jan-2025 to Dec-2026, zones built from past data only): neither the zones nor a good hold
  record beat random levels of the same width (both hold about 66% of days). So 1H/4H zones and hold counts are
  shown only; they do not change the stars or the alerts. OI walls were not part of that test.

## Alerts
`alerts.py` runs inside the server during market hours. It checks the live price every 30 s, and candle closes,
OI and zones every 5 min.
- **Critical:** a hard support/resistance zone (4 stars or more) breaks on a candle close (5-min close = possible
  break, 15-min close = confirmed break and flip), an OI wall is crossed while its writers cover
  (floor cracked / cap removed), or Nifty moves 40+ pts in 5 min (names the stocks responsible).
- **Warning:** price testing a strong zone, flip retest, failed break (trap), new OI wall, PCR crossing 1.0 or 0.8,
  VIX spike, futures build-up switch, new demand/supply zone formed, demand/supply zone broken.
- **Early warnings** (shown as warnings, titled "EARLY WARNING"), meant to fire *before* a wall breaks:
  - **Writers leaving while price is flat:** in the last 30 min Nifty moved 30 pts or less, but call OI at/above
    price (or put OI at/below price) fell 4% or more, or one of the two nearest big walls lost 10% / 15L or more.
    Writers closing before price reaches them usually means they expect the level to break.
  - **Futures volume burst:** Nifty futures traded 6x their normal 5-min volume and moved 20+ pts. Shows whether
    the futures premium is widening (futures leading spot).
  - **Strong wall weakening / GIVING WAY:** the nearest strong wall in the way (OI at least 60% of the biggest
    on that side), with its OI read live every 30 s. Warning: it loses 6% (10L+) in 30 min. **Critical:** it
    loses 10%+ while Nifty is within 40 pts and moved 15+ pts toward it in 15 min (7-Dec: fired at 14:49 for
    25,800 CE, 15 min before it broke).
  - **Bank Nifty leading:** Bank Nifty moves 0.35%+ in 5 min while Nifty lags.
  - **Global markets moving:** S&P/Nasdaq futures, Euro Stoxx 50 or USD/INR move sharply in 15 min (Yahoo,
    fetched every 2 min; can lag a few minutes).
  - **India VIX jumping:** +4% in 15 min.
  - **CRITICAL "BREAK SETUP":** two different groups of signals (OI writers / futures burst / Bank Nifty or
    global) point the same way within 10 min.
  - **No warm-up wait:** when the server starts (or first runs after 9:17), it backfills the last hour of
    1-minute history from Upstox intraday candles (option OI for ATM ± 8 strikes, futures price and volume,
    Bank Nifty, VIX), in about 5 s. All monitoring runs inside server.py; the browser only displays it, so
    the page can be closed. Desktop pop-ups do need a browser tab open.
  - The **Early warnings** card (right column, above "Alerts today") shows every gauge live, every 30 s,
    even when no alert has fired. Gauges at watch level or worse, plus the two strong walls, are listed first.
    Normal ones fold into one "N more" line. Click a line for what it measures, the current numbers and the
    likely impact.
  - **Scheduled events card** (blue, below Early warnings): high/medium-impact events from `events.json` in the
    next 7 days. Click one for when it lands, what is expected, if → then scenarios, past impact on Nifty
    (`playbooks`) and trading notes, all as short bullets. A warning alert fires on the session before a
    high-impact event.
  - **Event out** rows in Early warnings: once a high-impact event has happened (last night, or today in market
    hours) it moves here until its Indian reaction session closes. The server reads the outcome itself every
    5 min: US 10-yr yield, S&P/Nasdaq futures and USD/INR since the announcement (Yahoo), or Bank Nifty/Nifty
    since 10:00 for RBI (Upstox), plus the top Google News headlines. A ±7 bp yield move (or ±0.8% S&P futures;
    ±0.5% Bank Nifty for RBI) counts as a surprise and turns the row critical, with the playbook's "what this
    usually means for today". An `outcome` list in events.json (filled in after checking the news) is shown on top.
    One alert fires when the outcome can be read. Measured playbooks (results are in `events.json`; the source files are not included):
    `fomc_nifty_reaction_2021_2026.csv` (47 Fed decisions), `us_cpi_nifty_reaction_2021_2026.csv` (70 US CPI
    releases) and `rbi_mpc_nifty_reaction_2021_2026.csv` (37 RBI decisions).
  - Both were calibrated on 7-Dec-2026: writers left the 25,800 CE wall at 14:05-14:45 while price was flat, then
    a 12x futures burst at 14:45 started the 100-pt short-covering squeeze.
- **How good is "wall giving way"?** Replayed on 188 days (Mar to Dec 2026, 1-min option OI). 30 min later Nifty had
  moved the alert's way 53% of the time (+5.6 pts on average, give or take 5). The wall broke on a 5-min close 48% of the
  time, against 40% when writers stayed. Waiting for that close first: 57% and +8.8 pts. After 15:00 only 20% broke.
  The biggest OI walls themselves held no better than other strikes once price reached them (34% vs 36%).
- Every alert carries the way it points for Nifty: **▲ RISE**, **▼ FALL** or **↕ SWING** (VIX jumps and upcoming events have
  no direction). It is saved as `dir` (1 / -1 / 0) in the day's log. It is a lean, not a forecast.
- Alerts reach you as pop-up cards (critical ones stay until you close them), a red flash bar, Windows desktop
  notifications (click the small "🔔 Enable" button next to "Alerts today" once), and the "Alerts today" log. There is no sound.
- Desktop notifications need the browser running with the dashboard tab open. The tab can be in the background.
- Thresholds are in `alert_settings.json` (edits apply within 30 s). The day's alerts and zone memory are saved
  in `data/alerts_YYYY-MM-DD.json`.

## Intraday OI trend tabs (section 09)
- **Options OI (PCR):** PCR and Nifty spot from the server's 5-min option-chain snapshots (current weekly expiry).
- **Nifty futures OI:** OI and price of the near-month Nifty future from Upstox 5-min candles (contract shown in the
  chart titles), refreshed with market data. The hover shows each bar's OI change and its read (long build-up, short
  covering, ...).
- The line above the charts compares the last ~30 min of both: **Confirmed bullish/bearish** when futures build-up
  and the PCR move agree, **Conflict** when they disagree. It is a lean only and has not been backtested.

## Pre-market marking sheet (section 9)
Three copy-ready blocks: **rectangles** (demand/supply zones), **lines** (previous day/week high and low, CPR,
pivots, round numbers) and **watch live** (OI walls, which are not worth drawing because they move). Before 9:15
the sheet is built for the current day. After 9:15 it is built for the next session.

## Token
Reads `UPSTOX_ACCESS_TOKEN` from the environment, or from the `.env` file described under Set up.
Upstox tokens expire daily. When yours expires the page shows a red banner: update the `.env` file and
reload the page. You don't need to restart the server.

## Files you can edit
- `events.json`: scheduled events (RBI, FOMC, CPI ...). Weekly expiries are added automatically. Optional
  fields for the Early-warnings card: `at`, `react`, `expected`, `scenarios`, `playbook` (see the `_note` in the file).
  Edits show up without a restart.
- `nifty50_weights.json`: approximate index weights, used for each stock's "Nifty points" contribution.

Educational tool. It is not investment advice.
