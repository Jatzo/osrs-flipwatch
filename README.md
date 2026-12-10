# OSRS Flipwatch

[![CI](https://github.com/Jatzo/osrs-flipwatch/actions/workflows/ci.yml/badge.svg)](https://github.com/Jatzo/osrs-flipwatch/actions/workflows/ci.yml)

Flipwatch finds Grand Exchange flips in Old School RuneScape that still pay once tax, buy limits and thin trading are counted, and backtests flipping strategies against stored price history with a deliberately pessimistic fill model.

![The opportunities page, listing flips with their margin, volume, potential profit and confidence](docs/dashboard.png)

## What this demonstrates

- **API client.** Per-endpoint caching (item data for 24 hours, latest prices and hourly averages for 60 seconds, item history for 5 minutes) behind a lock so dashboard threads can share it, and a client that refuses to start without a descriptive user agent. Built against saved real responses in [`tests/fixtures/`](tests/fixtures/). See [`flipwatch/api.py`](flipwatch/api.py) and `require_user_agent` in [`flipwatch/config.py`](flipwatch/config.py).
- **SQLite without an ORM.** Schema versions applied in order inside a transaction and tracked with `PRAGMA user_version`, WAL mode so the dashboard reads while the collector writes, and an alert cooldown enforced by a single `INSERT ... WHERE NOT EXISTS` statement. See `_migrate` and `save_alert` in [`flipwatch/store.py`](flipwatch/store.py).
- **Exact tax arithmetic.** The Grand Exchange tax is computed in whole coins with integer division, so rounding matches the game: 49 gp pays nothing, 50 gp pays 1. See [`flipwatch/tax.py`](flipwatch/tax.py) and [`tests/test_tax.py`](tests/test_tax.py).
- **Explainable confidence score.** Log-scaled liquidity multiplied by price stability, each from 0 to 1, so a big margin on a handful of trades scores low and the reason is visible. See `confidence` in [`flipwatch/scanner.py`](flipwatch/scanner.py).
- **Pessimistic backtester.** Offers fill only in later windows, at their own price, against a capped share of the matching side's volume, with rolling buy limits, reserved capital and tax. See `_fillable` and `_Portfolio.fill` in [`flipwatch/backtest.py`](flipwatch/backtest.py).
- **No-lookahead test.** It rewrites every price after a cutoff to absurd values and fails if any decision before the cutoff changes. See `test_changing_the_future_does_not_change_past_decisions` in [`tests/test_backtest.py`](tests/test_backtest.py).
- **Deterministic thread race test.** It forces the exact interleaving that breaks an unlocked cache, using events rather than sleeps, so it fails every time without the lock instead of now and then. See `test_cache_expiry_is_safe_across_threads` in [`tests/test_api.py`](tests/test_api.py).
- **Cross-site request protection.** Form posts are refused when the browser's `Origin` or `Sec-Fetch-Site` header shows they came from another site, and redirects only go to paths on the dashboard. See `refuse_cross_site_posts` in [`flipwatch/web/routes.py`](flipwatch/web/routes.py) and `TestCrossSiteRequests` in [`tests/test_web.py`](tests/test_web.py).

There are 522 `pytest` tests, with `respx` standing in for HTTP. GitHub Actions runs `ruff` and the tests on Python 3.12 and 3.13 for every push and pull request.

## Architecture

```mermaid
flowchart LR
    API[OSRS Wiki prices API] --> Client[api.py<br/>cached client]
    Client --> Scanner[scanner.py<br/>planner.py]
    Client --> Collector[collector.py]
    Collector --> DB[(SQLite<br/>WAL mode)]
    DB --> Backtester[backtest.py<br/>strategies.py]
    Backtester --> DB
    Scanner --> CLI[cli.py]
    Scanner --> Web[Flask dashboard]
    DB --> Web
```

The scanner works on live prices and needs no database. The collector saves five minute averages to SQLite, and the backtester replays them. The command line and the dashboard call the same scanner, planner and backtester, so they always agree.

## Design decisions

**Why a pessimistic fill model.** The stored data holds average prices and volumes per window, not individual trades, so fills have to be estimated. A generous guess makes every strategy look profitable and hides the difference between them. A cautious one errs low, so a strategy that pays under these rules has room to do worse in the real game and still pay.

**Why bulk endpoints only.** The OSRS Wiki prices API is a free service that asks clients to avoid needless requests. The `/latest`, `/5m` and `/1h` endpoints return the whole market in one response, so a scan of every item costs three requests, or two once item data is cached. The per-item `/timeseries` endpoint is only used to seed up to 10 items at a time and to draw a single item's chart.

**Why volume on the thinner side.** A flip needs two fills. The buy offer fills against people selling instantly and the sell offer fills against people buying instantly, so whichever side traded less in the last hour limits how much you can turn over. Using the busier side would overstate every quantity.

**Why no ORM.** The schema is a handful of tables and every query is plain, parameterised SQL in one file. The alert cooldown is a single SQL statement, which reads more clearly as SQL than through an ORM. The standard library `sqlite3` module covers it with no extra dependency.

## Quick start

You need Python 3.12 or later. On Windows:

```
git clone https://github.com/Jatzo/osrs-flipwatch.git
cd osrs-flipwatch
python -m venv .venv
.venv\Scripts\activate
pip install -e ".[dev]"
copy .env.example .env
```

On macOS or Linux, activate with `source .venv/bin/activate` and copy with `cp .env.example .env`.

Set `FLIPWATCH_USER_AGENT` in `.env` by replacing `USERNAME` with your own contact, such as your GitHub name. The wiki blocks requests that do not identify themselves, and Flipwatch refuses to call it while the placeholder is still there.

```
flipwatch scan
flask --app flipwatch.web run
```

The dashboard runs at http://127.0.0.1:5000. Run the checks with `pytest`, `ruff check .` and `ruff format --check .`.

## Finding flips

```
flipwatch scan
flipwatch scan --sort roi --min-roi 2 --max-price 5000000
flipwatch scan --f2p --top 50
```

The scan places a buy offer at the latest instant sell price and a sell offer at the latest instant buy price. The margin is the gap minus the 2% Grand Exchange tax, which is rounded down, capped at 5,000,000 coins per item and waived for a short list of exempt items.

Items are skipped when either price is more than 10 minutes old, when the margin after tax is under 10 coins, when fewer than 50 trades happened on the thinner side in the last hour, or when the potential profit is under 500,000 coins. A margin of a few coins vanishes the moment someone undercuts by one, and a small profit is not worth tying up an offer slot for four hours. Pass `--min-margin 0 --min-profit 0 --min-volume 0` to drop those floors. On a quiet market nothing may clear the profit floor, in which case the scan says so and `--min-profit 0` shows what there is. Items with no listed buy limit are skipped unless you pass `--no-limit-policy volume`. Old school bonds are always left out, because a bond bought on the Grand Exchange becomes untradeable and costs 10% of its value to make tradeable again.

Quantity is the lower of the buy limit and 10% of last hour's volume on the thinner side, and potential profit is margin times quantity.

The confidence score runs from 0 to 100 and is liquidity multiplied by stability. Liquidity rises with the logarithm of hourly volume and reaches full marks at 500 trades an hour. Stability measures how far the latest prices sit from last hour's averages and drops to zero once either side has moved 10%. A one coin difference is ignored so cheap items are not marked down for rounding.

Run `flipwatch scan --help` for every option.

## Planning your slots

```
flipwatch plan
flipwatch plan --capital 20m --slots 3 --f2p
```

What matters is what all your offer slots make together, so the plan fills each slot in turn with the flip that adds the most profit for the cash left. When the cash cannot cover an item's full quantity it buys fewer rather than skipping it, and each item takes one slot at most. Flips with a confidence below 40 are left out, and the 500,000 coin profit floor does not apply, since a smaller flip can still be the best use of a spare slot. The defaults are 50,000,000 coins and 8 slots.

It shows each flip, the cash used and left over, the profit for one round and a rough hourly figure that assumes every offer fills within the four hour buy limit window. The dashboard has the same plan on its Plan page.

## Collecting price history

```
flipwatch collect
flipwatch collect --once
flipwatch seed 4151 11802 --timestep 1h
flipwatch status
```

`flipwatch collect` runs until you stop it with Ctrl+C. It wakes 30 seconds after each five minute boundary, stores the window that has just closed and fetches any window it missed in the last hour. Use `--once` to run a single pass from cron or Task Scheduler. A window the API has not published yet is left for the next run rather than stored as empty, so `flipwatch status` can report real gaps.

`flipwatch seed` fills in up to 365 recent windows for each of up to 10 items from the timeseries endpoint.

Storing the whole market takes roughly 30 MB a day, so about 3 GB at the default retention of 90 days. Older data is deleted on each run. Change this with `FLIPWATCH_RETENTION_DAYS`, or set it to 0 to keep everything.

## Backtesting

```
flipwatch backtest
flipwatch backtest --strategy dip --days 3 --capital 20m
flipwatch backtest --items 4151 11802 --timestep 1h --start 2026-09-01
```

A backtest replays stored history through a strategy and reports realised profit, profit per hour, fill rate, peak capital used, maximum drawdown and a breakdown per item. Each run is saved. By default it covers the last 7 days of the 50 most traded items, starting with 50,000,000 coins.

Two example strategies are included. `margin` buys at the last window's average low and sells at its average high when the gap clears 10 coins and 1% after tax, on items with at least 10 trades on the thinner side. `dip` buys when the average low falls 3% below its mean over the last 24 windows and sells at the mean average high. Writing your own means implementing one `decide` method that takes the market and your portfolio and returns the offers to place.

A strategy only ever sees windows that have already closed. The data it is handed does not contain anything later, and the lookahead test above checks that.

### Fill model assumptions

- An offer can only fill in windows after the one it was placed in.
- A buy fills only in a window whose average low price is at or below the offer price, and a sell only in a window whose average high is at or above it.
- An offer can take at most 10% of the volume on the matching side of each window, shared between all offers on that item. Change this with `--fill-share`.
- Fills happen at the offer price, never better.
- Buy limits apply over a rolling four hours from the first purchase. Items without a listed limit are left out.
- Coins for a buy are set aside when the offer is placed, sales pay the 2% tax, and only stock you hold can be sold. At most 8 offers can be open at once.
- Unfilled offers are cancelled after 4 hours. Change this with `--offer-hours`.
- Stock still held at the end is valued at its last average low price after tax and is not counted as profit.

## Dashboard

```
flask --app flipwatch.web run
```

Open http://127.0.0.1:5000. Opportunities shows the scan as a table you can filter and sort by any column. Each item has a page with a chart of average high and low prices, volume underneath, the current margin numbers and, when it is not listed as a flip, the filter it failed. Plan fills your offer slots. The watchlist follows items whether or not they pass the filters. Backtests lists saved runs with their equity curve and per item results, and has a form to start a new run.

Charts use stored history when it covers the chosen range, and otherwise make one timeseries request for that item, cached for five minutes. The dashboard has no login and is meant for your own machine, so do not expose it to a network you do not trust.

## Alerts

While any dashboard page is open, it checks for new flips once a minute. When a flip meets the alert rules, the Alerts link in the header shows an unread count and a banner appears. On the Alerts page you can turn on desktop notifications, so alerts reach you while the tab is in the background.

By default an alert needs a margin of at least 10 coins, 1% ROI, 500,000 coins of potential profit, 50 trades an hour on the thinner side and a confidence of 40. You can also limit alerts to your watchlist. Each item alerts at most once an hour, and the Alerts page lists every alert beside the item's current numbers, so you can see whether the margin still holds. Alerts are only raised while a dashboard tab is open.

## Limitations

A backtest is an estimate, not a promise. Averages hide the spread of prices inside a window, so a real offer may fill more or less than the model says. Other flippers compete for the same volume, prices react to your own trades on thin items, and the buy limits come from the wiki rather than the game itself. The model also knows nothing about game updates or news that moved prices in the past. Use the results to compare strategies with each other, not to predict what you will earn.

The scan and the alerts depend on the wiki's data being current, and items with no listed buy limit are skipped by default.

## Configuration

Settings come from environment variables or a `.env` file. See [`.env.example`](.env.example) for the full list with defaults.

`FLIPWATCH_USER_AGENT` should name the project and give a contact. Anything that calls the API (the scan, the plan, the collector, seeding and the dashboard) refuses to run without it, while `flipwatch status` and backtests work offline. `FLIPWATCH_DB_PATH` sets where the database lives (default `flipwatch.sqlite3`) and `FLIPWATCH_RETENTION_DAYS` sets how long price data is kept (default 90). The `FLIPWATCH_ALERT_` variables set the alert rules and cooldown.

## Data source

Price data comes from the [OSRS Wiki real-time prices API](https://prices.runescape.wiki/).

This project is not affiliated with Jagex.

## Licence

MIT. See [LICENSE](LICENSE).
