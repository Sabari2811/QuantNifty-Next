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
POLL_SECONDS=15
# NIFTY_EXPIRY=2026-12-16   # optional: pin an expiry, otherwise the nearest one is used
```

With a token, a background poller starts automatically and fetches the NIFTY option chain every `POLL_SECONDS` during 09:15–15:30 IST on NSE trading days (weekends and the 2026 NSE F&O holidays are skipped). Without a token, or outside market hours, the live pages show "market closed" and you can still use **Backtest & Replay**.

| Setting | Default | Meaning |
| --- | --- | --- |
| `INDSTOCKS_API_TOKEN` | — | INDstocks market-data token (read-only GET calls) |
| `POLL_SECONDS` | 15 | Seconds between option-chain fetches (minimum 2) |
| `CONFIRMATION_LOOKBACK_SECONDS` | 60 | Trade confirmation compares against the snapshot this many seconds earlier |
| `QUANTNIFTY_SQLITE_PATH` | `.quantnifty/quantnifty.sqlite3` | Local durable store for snapshots, decisions, paper trades |
| `QUANTNIFTY_AUTOSTART` | 1 | Start the poller automatically when a token is present |
| `QUANTNIFTY_LOT_SIZE` | 65 | NIFTY lot size for paper trades and backtests; change it when NSE revises the lot |
| `QUANTNIFTY_EXTRA_HOLIDAYS` | — | Extra market closures, comma-separated ISO dates (e.g. 2027 holidays once NSE publishes them) |
| `QUANTNIFTY_STALE_FEED_SECONDS` | 120 | If the whole option chain is unchanged this long, new entries are blocked as stale data |
| `DATABASE_URL` | — | Only if you want Postgres instead of SQLite |

Storage grows by roughly 35 KB per snapshot (the full option chain is kept for replay): about 50 MB per trading day at a 15-second poll.

## Pages

- **Live Market** — spot, PCR, ATM IV, expected move, max pain, OI-wall support/resistance, gamma flip, the option chain and OI charts.
- **Market Brain** — the final action (TAKE_TRADE / WAIT_CONFIRMATION / HOLD_ACTIVE_TRADE / NO_TRADE), signal votes, every risk gate and confirmation check with pass/fail, and the read-only execution plan.
- **Paper Trades** — the open paper position (delta-based premium stop/target, reversal guard), the one-way daily kill switch, and the day's ledger.
- **Backtest & Replay** — replay a stored day or an uploaded recorder export (`data_Review.txt`) or snapshots JSON. **Live paper rules** runs the real paper engine (lot, 3-trade cap, cooldown, premium stop/target, reversal guard, session close) in an isolated in-memory store, so it never touches your live journal; **Research model** is the older spot-% backtest. Compare strategies in either.
- **Trade Audit** — why each paper trade opened and closed.

## Safety rules kept

No order placement code exists. Paper trades are one NIFTY lot (65), one at a time, at most three a day; entries 09:20–15:14 IST, CAS re-entry 15:15–15:27, forced exit by 15:29. Decisions use only data available at the decision time; missing quotes or Greeks stay missing.

## Market holidays

`apps/api/src/quantnifty/exchange_calendar.py` holds the 2026 NSE F&O holidays from NSE circulars NSE/FAOP/71777 and NSE/FAOP/72262. Years NSE has not published yet are not guessed: the sidebar warns that the calendar is not loaded, and you can add closures with `QUANTNIFTY_EXTRA_HOLIDAYS` until the file is updated.
