-- Position storage schema (SQLite).
-- Applied automatically by storage.db.init_schema() on startup (idempotent),
-- kept here for reference / manual inspection (sqlite3 polymarket_bot.db).
--
-- All *_at / *_ts / ts columns are unix timestamps (REAL, UTC seconds) —
-- inspect with e.g. datetime(opened_at, 'unixepoch').

CREATE TABLE IF NOT EXISTS positions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        TEXT NOT NULL UNIQUE,
    market_id       TEXT NOT NULL,
    token_id        TEXT NOT NULL,
    side            TEXT NOT NULL CHECK (side IN ('YES','NO')),
    mode            TEXT NOT NULL CHECK (mode IN ('paper','live')),
    status          TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','CLOSED')),

    entry_price     REAL NOT NULL,
    shares          REAL NOT NULL,
    usd_size        REAL NOT NULL,

    opened_at       REAL NOT NULL,
    market_end_ts   REAL NULL,

    exit_price      REAL NULL,
    closed_at       REAL NULL,
    exit_reason     TEXT NULL,

    -- SQL computes P&L and result, not Python.
    pnl REAL GENERATED ALWAYS AS (
        CASE WHEN exit_price IS NULL THEN NULL
             ELSE ROUND((exit_price - entry_price) * shares, 6) END
    ) STORED,
    result TEXT GENERATED ALWAYS AS (
        CASE WHEN exit_price IS NULL THEN NULL
             WHEN (exit_price - entry_price) * shares > 0 THEN 'WIN'
             ELSE 'LOSS' END
    ) STORED,

    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_positions_status    ON positions (status);
CREATE INDEX IF NOT EXISTS idx_positions_closed_at ON positions (closed_at);
CREATE INDEX IF NOT EXISTS idx_positions_market_id ON positions (market_id);

-- Dashboard "Live Log" persistence. Each row is one already-formatted log line
-- as shown in the UI, plus a timestamp for ordering/retention. Reloaded into the
-- in-memory buffer on startup so the log survives restarts.
CREATE TABLE IF NOT EXISTS logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    line       TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Dashboard nav menu: links to other running strategy instances (different
-- ports/domains). Managed by hand (INSERT/UPDATE directly) — no admin UI.
CREATE TABLE IF NOT EXISTS strategy_links (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    url        TEXT    NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Per-poll order-book observations and value/risk exit decisions.
CREATE TABLE IF NOT EXISTS position_book_snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       TEXT NOT NULL,
    side           TEXT NOT NULL CHECK (side IN ('YES','NO')),
    entry_price    REAL NOT NULL,
    best_bid       REAL NULL,
    best_ask       REAL NULL,
    spread         REAL NULL,
    secs_to_expiry INTEGER NULL,
    triggered      TEXT NULL,
    ts             REAL NOT NULL,
    created_at     TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_snapshots_order_id ON position_book_snapshots (order_id);
CREATE INDEX IF NOT EXISTS idx_snapshots_ts       ON position_book_snapshots (ts);

-- Paper-trading account balance — a single row (id=1), seeded once from
-- ACCOUNT_BALANCE_USD on first-ever startup, then the DB is authoritative.
-- Debited on open (by the position's usd_size), credited back (usd_size +
-- pnl) on close. Not used in live mode — that reads the real wallet balance.
CREATE TABLE IF NOT EXISTS account_state (
    id         INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    balance    REAL NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Per-evaluation market snapshots for calibration / backtests
-- (docs/EDGE_IMPROVEMENT_TODO.md section 1). One row per active market per
-- evaluation cycle (~2s), written whether or not a trade happens. Prices are
-- YES (Up) / NO (Down) token quotes; *_bids/_asks are JSON [[price,size],...]
-- (top 3 levels). cl_* = Chainlink, ex_* = exchange feed. edge_* = model fair
-- probability minus ask minus FEE_PER_SHARE, computed for BOTH sides, with no
-- filter applied. Trades are joined later via positions.market_id/opened_at.
CREATE TABLE IF NOT EXISTS market_snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts             REAL NOT NULL,
    window_start   INTEGER NOT NULL,
    market_id      TEXT NOT NULL,
    secs_to_expiry REAL NOT NULL,
    yes_bid        REAL NULL,
    yes_ask        REAL NULL,
    no_bid         REAL NULL,
    no_ask         REAL NULL,
    yes_bids       TEXT NULL,
    yes_asks       TEXT NULL,
    no_bids        TEXT NULL,
    no_asks        TEXT NULL,
    tick_size      TEXT NULL,
    price_source   TEXT NULL,
    cl_now         REAL NULL,
    cl_start       REAL NULL,
    cl_age         REAL NULL,
    ex_now         REAL NULL,
    ex_start       REAL NULL,
    sigma_per_s    REAL NULL,
    z              REAL NULL,
    p_up           REAL NULL,
    edge_yes       REAL NULL,
    edge_no        REAL NULL,
    settlement_model TEXT NULL,
    price_to_beat REAL NULL,
    twap_lookback_seconds INTEGER NULL,
    expected_twap REAL NULL,
    twap_stddev REAL NULL,
    known_twap_seconds REAL NULL,
    execution_context TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_msnap_window ON market_snapshots (window_start);
CREATE INDEX IF NOT EXISTS idx_msnap_ts     ON market_snapshots (ts);

-- Final resolved outcome per 5m window, backfilled after expiry from
-- Polymarket's own Gamma result (feeds.polymarket_clob.fetch_market_outcome).
CREATE TABLE IF NOT EXISTS market_outcomes (
    window_start INTEGER PRIMARY KEY,
    market_id    TEXT NULL,
    outcome      TEXT NOT NULL CHECK (outcome IN ('UP','DOWN')),
    source       TEXT NOT NULL,
    resolved_at  REAL NOT NULL
);

-- Immutable verified settlement identity; conflicts latch until investigation.
CREATE TABLE IF NOT EXISTS settlement_terms (
 market_id TEXT PRIMARY KEY, window_start INTEGER NOT NULL, payload TEXT NOT NULL,
 conflict INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS decision_audit (
 id INTEGER PRIMARY KEY AUTOINCREMENT, decision_id TEXT NOT NULL,
 ts REAL NOT NULL, market_id TEXT NOT NULL, stage TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_decision ON decision_audit(decision_id);
CREATE TABLE IF NOT EXISTS risk_day (
 day TEXT PRIMARY KEY, equity REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS position_fills (
 fill_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, ts REAL NOT NULL,
 shares REAL NOT NULL, gross_price REAL NOT NULL, fee REAL NOT NULL,
 cost REAL NOT NULL, pnl REAL NOT NULL, reason TEXT NOT NULL,
 sell_order_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_fills_position ON position_fills(order_id);
CREATE INDEX IF NOT EXISTS idx_fills_ts ON position_fills(ts);
CREATE TABLE IF NOT EXISTS pending_exits (
 order_id TEXT PRIMARY KEY, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entry_reservations (
 decision_id TEXT PRIMARY KEY, amount REAL NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_reports (
 day TEXT NOT NULL, mode TEXT NOT NULL, status TEXT NOT NULL,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, threshold REAL NOT NULL,
 model TEXT NOT NULL, evidence TEXT NOT NULL, report TEXT NOT NULL DEFAULT '',
 error TEXT NOT NULL DEFAULT '', PRIMARY KEY(day,mode)
);
CREATE TABLE IF NOT EXISTS ai_settings (
 id INTEGER PRIMARY KEY CHECK(id=1), model TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_attempts (
 day TEXT NOT NULL, mode TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(day,mode)
);
