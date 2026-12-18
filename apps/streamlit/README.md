# QuantNifty — local Streamlit app

A single-process, read-only version of QuantNifty-Next that runs in your browser on your own machine. It uses the same decision engine as the FastAPI service (`apps/api/src/quantnifty`), stores everything in one local SQLite file, and never places broker orders.

## Run it

From the repository root, with Python 3.11 or newer:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -e "./apps/api[ui]"
streamlit run apps/streamlit/streamlit_app.py
```

On Windows you can instead run `scripts\run_streamlit.ps1`.

The app opens at http://localhost:8501.

## Configure live data (optional)

Create `.env.local` in the repository root (it is git-ignored; never commit it):

```
INDSTOCKS_API_TOKEN=your-indstocks-token
POLL_SECONDS=5
# NIFTY_EXPIRY=2026-12-16   # optional: pin an expiry, otherwise the nearest one is used
```

With a token, a background poller starts automatically and fetches the NIFTY option chain every `POLL_SECONDS` during 09:15–15:30 IST on NSE trading days (weekends and the 2026 NSE F&O holidays are skipped). Without a token, or outside market hours, the live pages show "market closed" and you can still use **Backtest & Replay**.

| Setting | Default | Meaning |
| --- | --- | --- |
| `INDSTOCKS_API_TOKEN` | — | INDstocks market-data token (read-only GET calls) |
| `POLL_SECONDS` | 5 | Seconds between option-chain fetches (minimum 2). INDstocks allows 5 data requests a second, so 5 s polling uses well under that |
| `CONFIRMATION_LOOKBACK_SECONDS` | 60 | Trade confirmation compares against the snapshot this many seconds earlier |
| `QUANTNIFTY_SLOW_BREAK_SECONDS` | 300 | Slow-break window: if the 60 s check does not take a trade, the same checks are run against the snapshot this many seconds earlier, so a steady grind through a level can qualify. 0 turns it off |
| `QUANTNIFTY_MAX_DAILY_TRADES` | 0 | Most paper trades a day. 0 (the default) means no daily cap |
| `QUANTNIFTY_MAX_TRADES_PER_DIRECTION` | 0 | Most momentum paper trades a day in one direction (bullish or bearish). 0 (the default) means no cap. The 5-minute re-entry cooldown, one-position-at-a-time, entry cutoffs and kill switch still apply |
| `QUANTNIFTY_WRITER_CHECK_SECONDS` | 600 | Writers-leaving check on level-break entries: put OI at a broken support strike (call OI at a broken resistance) must have fallen since the snapshot this many seconds earlier, or the break is treated as fake. No break entries until that much history exists. 0 turns it off |
| `QUANTNIFTY_WRITER_EXIT_PCT` | 2 | How much (%) that OI must have fallen |
| `QUANTNIFTY_FAILED_BREAK_POINTS` | 10 | Failed-break exit: a trade entered on a level exits (FAILED_BREAK, or FAILED_BOUNCE for a bounce trade) once spot closes back this many points through that level. 0 turns it off |
| `QUANTNIFTY_FAILED_BREAK_SECONDS` | 60 | How long (and at least two snapshots) spot must stay back through the level before that exit |
| `QUANTNIFTY_BOUNCE_WINDOW_SECONDS` | 600 | Bounce/rejection entry lookback. Price must come to an OI wall, tag it (at most `QUANTNIFTY_BOUNCE_MAX_POKE`=20 pts through), then move `QUANTNIFTY_BOUNCE_MIN_MOVE`=25 to `QUANTNIFTY_BOUNCE_MAX_EXTENSION`=60 pts away, with fresh writing or opposite-side unwinding at the wall strike and the turning option's premium or volume rising. 0 turns it off |
| `QUANTNIFTY_SQLITE_PATH` | `.quantnifty/quantnifty.sqlite3` | Local durable store for snapshots, decisions, paper trades |
| `QUANTNIFTY_AUTOSTART` | 1 | Start the poller automatically when a token is present |
| `QUANTNIFTY_LOT_SIZE` | 65 | NIFTY lot size for paper trades and backtests; change it when NSE revises the lot |
| `QUANTNIFTY_EXTRA_HOLIDAYS` | — | Extra market closures, comma-separated ISO dates (e.g. 2027 holidays once NSE publishes them) |
| `QUANTNIFTY_STALE_FEED_SECONDS` | 120 | If the whole option chain is unchanged this long, new entries are blocked as stale data |
| `DATABASE_URL` | — | Only if you want Postgres instead of SQLite |

Storage grows by roughly 35 KB per snapshot (the full option chain is kept for replay): about 50 MB per trading day at a 15-second poll.

## Pages

The app has three pages. Nothing was dropped when the six original pages were merged: every tile, chart, table and control is still there.

- **Live** — refreshes every 5 s. A switch at the top picks one view; only that view is drawn each poll.
  - **Market** — spot, PCR, ATM IV, expected move, max pain, OI-wall support/resistance, gamma flip, DEX/GEX, OI by strike and the IV skew panel.
  - **Chain Showboard** — see below.
  - **Market Brain** — the final action (TAKE_TRADE / WAIT_CONFIRMATION / HOLD_ACTIVE_TRADE / NO_TRADE), signal votes, every risk gate and confirmation check with pass/fail, and the read-only execution plan.
- **Paper Trades & Audit** — the open paper position (delta-based premium stop/target, reversal guard) and the one-way daily kill switch, then one day picker for that day's ledger and the trade audit (why each paper trade opened and closed).
- **Backtest & Replay** — replay a stored day or an uploaded recorder export (`data_Review.txt`) or snapshots JSON. **Live paper rules** runs the real paper engine (lot, 3-trade cap, cooldown, premium stop/target, reversal guard, session close) in an isolated in-memory store, so it never touches your live journal; **Research model** is the older spot-% backtest. Compare strategies in either.

## Safety rules kept

No order placement code exists. Paper trades are one NIFTY lot (65), one at a time, at most three a day; entries 09:20–15:14 IST, CAS re-entry 15:15–15:27, forced exit by 15:29. Decisions use only data available at the decision time; missing quotes or Greeks stay missing.

## Market holidays

`apps/api/src/quantnifty/exchange_calendar.py` holds the 2026 NSE F&O holidays from NSE circulars NSE/FAOP/71777 and NSE/FAOP/72262. Years NSE has not published yet are not guessed: the sidebar warns that the calendar is not loaded, and you can add closures with `QUANTNIFTY_EXTRA_HOLIDAYS` until the file is updated.

## Chain Showboard

The **Chain Showboard** view (on the Live page) shows what is happening at each ITM and ATM strike in words: long buildup, short buildup, short covering and long unwinding, plus 💪 "buyers/writers holding" when OI kept building in one direction over a short window (5–30 min). It compares consecutive snapshots, so it needs the live poller or a recording. The holding-window history is collected on every poll while the Live page is open, whichever view is showing. Changes under one lot or one tick are treated as noise.

It does not label aggressive vs passive buying: the INDstocks option chain has no trade-by-trade aggressor side. Top-of-book hints ("last trade at offer", "bids stacked") are shown in grey as hints only.

To record snapshots for the replay mode:

```bash
python scripts/record_chain_snapshots.py --seconds 5 --minutes 10
```
