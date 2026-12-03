# Polymarket BTC 5-Minute Trading Bot

The strategy compares settlement probability with executable order-book prices.
It evaluates YES and NO together and buys the side with the larger positive net
edge, subject to a fixed dollar budget and execution/account constraints.

## Decision rule

For each side:

```text
net edge = estimated settlement probability - executable buy VWAP - fee reserve
maximum buy limit = floor_to_tick(probability - fee reserve - minimum net edge)
shares = floor_to_0.01(budget / (maximum buy limit + fee reserve))
```

The order book must contain enough shares at or below that limit to fill the
entire target quantity. VWAP consumes multiple ask levels. Insufficient depth
rejects the trade; the bot never increases its budget to satisfy minimum size.
The budget is a maximum spend, so an inexpensive fill can leave part unspent.
The highest allowed execution price, not just the average price, must retain
the required edge.

Only raw market inputs, probability estimates and net edge are recorded.
There is no direction score, composite score, time score, confidence tier or
momentum confirmation calculation. Trade decisions and logs carry net edge
directly in dollars per share.

## Probability and data requirements

The existing model estimates:

```text
P(Up) = normal_cdf(log(current/start) / (sigma_per_s * sqrt(seconds_remaining)))
```

Trading requires a fresh Chainlink price (at most 10 seconds old), a Chainlink
window-start reference and at least 30 distinct sampled seconds spanning
60 seconds for volatility estimation. Exchange fallback remains available for
observational snapshots, but cannot authorize entry or a value-based exit.
A volatility floor still applies.

This is an uncalibrated model estimate, not a demonstrated statistical edge.
The new execution rule does not fit a new probability model or establish
profitability. Use chronological out-of-sample evaluation of independent market
windows before treating its probabilities as reliable.

Books older than 3 seconds, missing tick metadata, crossed/wide spreads, invalid
prices, insufficient depth and unsupported neg-risk markets cannot authorize
entry. CLOB timestamps are used when present. Quotes are re-fetched and value,
size and price cap are recalculated after live wallet/client setup and
immediately before submission. New entries stop with 15 seconds remaining to
leave time for order handling; there is no preferred entry-window midpoint.

## Position sizing and account risk

`EDGE_TRADE_BUDGET_USD` defaults to **$5 per entry including a fee reserve**.
It is independent of the old `TRADE_SIZE_USD` environment variable, so a legacy
large position-size setting does not silently carry over.

Existing position-count, daily-loss, balance, pause and one-trade-per-market
checks remain. The daily realized-loss limit also requests risk exits on open
positions when executable depth permits. Empty books do not produce simulated
sales. Risk limits cannot guarantee a fill or cap losses through market gaps.

## Execution and exits

Paper entry uses the executable VWAP for the target shares and adds the fee
reserve. Live entry places a GTC limit at the edge-derived price cap and cancels
unfilled remainder after the existing fill timeout. A limit is not an execution
guarantee, and model value can change while an order is pending.

Holding to official settlement is the baseline. A value exit requires enough
bid depth for the entire position, with a sell price floor:

```text
minimum sell limit = ceil_to_tick(updated holding probability + fee + exit margin)
```

Paper sells at bid-side VWAP minus the fee reserve. Live exits use price-bounded
FOK orders: fill the entire position immediately or do not sell. Failed orders
leave the position open and later evaluations recompute the exit decision.
No automatic sale occurs at 30 seconds remaining, at a fixed percentage loss,
or at a fixed gain. Account risk exits may override model value.

Settlement accounting waits for Polymarket's resolved UP/DOWN outcome. It does
not invent a result from a last trade or a 0.50 fallback. An unresolved position
continues to occupy risk capacity. Local settlement accounting does not submit
an on-chain redemption transaction; redeeming settled tokens remains a separate
wallet operation.

## Fees and accounting

Set `FEE_PER_SHARE` to an explicit nonnegative **upper bound in dollars per share,
per execution**, covering applicable platform/builder costs for buys and sells.
Live entry refuses to run if this setting was omitted. Zero is appropriate only
for a verified fee-free market. The code does not discover or validate the
current fee schedule automatically; an underestimate invalidates the net-edge
and all-in-budget guarantees. Paper defaults to zero when omitted.

For new positions, persisted `entry_price` includes the configured buy fee
reserve and `exit_price` deducts the sell fee reserve (settlement is 0 or 1).
This lets existing P&L and daily-loss accounting include the reserve without
a schema migration. Old rows retain their old accounting convention.
The SDK order-status price may be the limit rather than actual fill VWAP, so live
local P&L can be conservative; authoritative exchange/wallet statements remain
the source for actual fill fees and realized returns.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
python main.py
```

Configure `PRIVATE_KEY` and, for proxy wallets, `FUNDER_ADDRESS` for live mode.
Keep private keys out of logs and version control. Default `PAPER_TRADING=true`
does not place real orders.

| Setting | Default | Meaning |
|---|---:|---|
| `EDGE_TRADE_BUDGET_USD` | 5.0 | Maximum all-in USD budget per entry |
| `FAIR_VALUE_MIN_EDGE` | 0.03 | Minimum net expected dollars per share |
| `EDGE_EXIT_MARGIN` | 0.02 | Net sale premium over holding value |
| `FEE_PER_SHARE` | 0.0 in paper | Explicit cost upper bound required for live entry |
| `MAX_DAILY_LOSS_USD` | 10000.0 | Existing realized-loss limit; configure for your account |
| `MAX_CONCURRENT_POSITIONS` | 2 | Existing position cap in config.py |

Old strategy modules and configuration definitions have been deleted. Existing
environment variables for those strategies have no effect. Existing databases
retain any historical scoring columns and values, but the application neither
reads nor writes them. Newly created databases do not contain those columns.

## Code and verification

The dashboard trading-log panel, console and `bot.log` display only structured
trading events: SIGNAL, EDGE, ORDER, OPEN, CLOSE and SETTLE. Signals include
probability, executable VWAP, fee reserve and net edge; order events include
submission, rejection and cancellation. Startup, connection and database
messages are excluded. Untagged warnings/errors, including credential and feed
failures, remain in `errors.log` with diagnostic details. Old untagged dashboard
logs are excluded when restoring history. Keep `LOG_LEVEL=INFO` to see events.
The panel shows up to 300 lines and follows new lines only when scrolled to the
bottom; trade and position backup files remain available.

- `main.py`: raw market snapshots, both-side decision and market deduplication.
- `execution/edge.py`: depth-aware quotes, tick-safe price caps and value exits.
- `execution/order_manager.py`: refreshed entry, paper/live execution and settlement.
- `filters/fair_value.py`: probability and tradable-data validation.
- `execution/risk.py`: account constraints.
- `utils/snapshot.py`: market observations for future calibration.
- `tests/test_edge_strategy.py`: strategy and execution regression tests.

```bash
python -m pip install pytest
python -m pytest tests -q
```

Tests use mocked exchange access and do not place live orders.

## Dashboard connectivity indicators

The top card shows server-side connectivity checks for Polymarket CLOB, Gamma,
and the configured BTC exchange's REST API (Binance or OKX). Checks run every
15 seconds using the bot's proxy configuration. Green means a successful response
under 1,000 ms; yellow means a successful response taking at least 1,000 ms; red
means an HTTP error, connection failure, or 5-second timeout. Each indicator shows
the response time or failure reason. Stale results also turn red. These public
REST probes do not validate order submission or WebSocket market-data delivery.
