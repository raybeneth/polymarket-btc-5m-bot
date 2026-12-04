"""
SQLite-backed position storage.

Single source of truth for trade records — replaces the old trades.jsonl /
positions.log files. P&L and win/loss are computed by generated columns in
SQL (see schema.sql), not hand-rolled in Python.

All functions here are synchronous (stdlib sqlite3). Async callers must wrap
them with `run_in_executor`, same pattern already used for the blocking
py-clob-client calls in execution/order_manager.py. Executor threads share
one connection guarded by a lock; WAL mode lets a separate web_only.py
process read the same file while the bot writes.

Timestamps are stored as unix seconds (REAL, UTC).
"""
import logging
import os
import sqlite3
import threading
import time
from typing import Optional

from config import SQLITE_PATH
from execution.risk import OpenPosition

log = logging.getLogger(__name__)

_SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "schema.sql")

_conn: Optional[sqlite3.Connection] = None
_lock = threading.RLock()


def _get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        parent = os.path.dirname(os.path.abspath(SQLITE_PATH))
        os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(
            SQLITE_PATH,
            timeout=10,                 # wait on another process's write lock
            check_same_thread=False,    # shared across executor threads (guarded by _lock)
            isolation_level=None,       # autocommit, same as the old MySQL pool
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        _conn = conn
    return _conn


def _execute(sql: str, params: tuple = ()) -> sqlite3.Cursor:
    with _lock:
        return _get_conn().execute(sql, params)


def _fetchone(sql: str, params: tuple = ()) -> Optional[sqlite3.Row]:
    with _lock:
        return _get_conn().execute(sql, params).fetchone()


def _fetchall(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        return _get_conn().execute(sql, params).fetchall()


def init_schema() -> None:
    """Create the positions + logs tables if missing. Call once at startup."""
    with open(_SCHEMA_PATH, "r", encoding="utf-8") as f:
        ddl = f.read()
    with _lock:
        conn = _get_conn()
        conn.executescript(ddl)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(market_snapshots)")}
        for name, kind in (("settlement_model", "TEXT"), ("price_to_beat", "REAL"),
                           ("twap_lookback_seconds", "INTEGER"), ("expected_twap", "REAL"),
                           ("twap_stddev", "REAL"), ("known_twap_seconds", "REAL")):
            if name not in columns:
                conn.execute(f"ALTER TABLE market_snapshots ADD COLUMN {name} {kind}")
    log.info(f"SQLite 表已就绪 ({SQLITE_PATH})")


def insert_open(pos: OpenPosition, mode: str, usd_size: float) -> None:
    """Insert a new OPEN position row."""
    _execute(
        """
        INSERT INTO positions
            (order_id, market_id, token_id, side, mode, status,
             entry_price, shares, usd_size,
             opened_at, market_end_ts)
        VALUES
            (?, ?, ?, ?, ?, 'OPEN',
             ?, ?, ?,
             ?, ?)
        """,
        (
            pos.order_id, pos.market_id, pos.token_id, pos.side, mode,
            pos.entry_price, pos.shares, usd_size,
            pos.opened_at, pos.market_end_ts or None,
        ),
    )


def close_position(order_id: str, exit_price: float, exit_reason: str) -> Optional[dict]:
    """
    Mark a position CLOSED. SQLite's generated `pnl`/`result` columns compute
    the outcome — we just read them back.

    Returns {"pnl": float, "result": "WIN"|"LOSS"} or None if order_id unknown.
    """
    with _lock:
        conn = _get_conn()
        conn.execute(
            """
            UPDATE positions
            SET exit_price = ?, closed_at = ?,
                exit_reason = ?, status = 'CLOSED'
            WHERE order_id = ?
            """,
            (exit_price, time.time(), exit_reason, order_id),
        )
        row = conn.execute(
            "SELECT pnl, result FROM positions WHERE order_id = ?", (order_id,)
        ).fetchone()
    if row is None or row["pnl"] is None:
        return None
    return {"pnl": float(row["pnl"]), "result": row["result"]}


def get_stats() -> dict:
    """
    Aggregate historical + today's (UTC) trade stats, entirely via SQL.
    Shape matches the old utils.logger.load_position_history() return value.
    """
    # "trades" counts every position ever opened (OPEN or CLOSED) — not just
    # resolved ones — so a still-open position (e.g. restored after a restart)
    # is reflected immediately instead of appearing as 0 until it settles.
    # wins/losses/pnl are naturally NULL on open rows (see generated columns
    # in schema.sql) so they don't need an extra status filter.
    overall = _fetchone(
        """
        SELECT COUNT(*) AS total_trades,
               COALESCE(SUM(result='WIN'), 0)  AS wins,
               COALESCE(SUM(result='LOSS'), 0) AS losses,
               COALESCE(SUM(pnl), 0) AS total_pnl
        FROM positions
        """
    )
    today = _fetchone(
        """
        SELECT COUNT(*) AS today_trades,
               COALESCE(SUM(result='WIN'), 0)  AS today_wins,
               COALESCE(SUM(result='LOSS'), 0) AS today_losses,
               COALESCE(SUM(pnl), 0) AS today_pnl
        FROM positions
        WHERE date(opened_at, 'unixepoch') = date('now')
        """
    )
    return {
        "total_trades": int(overall["total_trades"]),
        "wins": int(overall["wins"]),
        "losses": int(overall["losses"]),
        "total_pnl": float(overall["total_pnl"]),
        "today_trades": int(today["today_trades"]),
        "today_wins": int(today["today_wins"]),
        "today_losses": int(today["today_losses"]),
        "today_pnl": float(today["today_pnl"]),
    }


def get_recent_closed(limit: Optional[int] = 50) -> list[dict]:
    """
    Closed positions, newest first, for the dashboard.
    limit=None returns the full history (used by the cumulative P&L chart).
    """
    base_sql = """
        SELECT order_id, mode, side, entry_price, exit_price, shares,
               pnl, result, exit_reason, opened_at, closed_at, market_end_ts
        FROM positions
        WHERE status='CLOSED'
        ORDER BY closed_at DESC
    """
    if limit is None:
        rows = _fetchall(base_sql)
    else:
        rows = _fetchall(base_sql + " LIMIT ?", (limit,))

    return [
        {
            "order_id": row["order_id"],
            "mode": row["mode"],
            "side": row["side"],
            "entry_price": float(row["entry_price"]),
            "exit_price": float(row["exit_price"]) if row["exit_price"] is not None else None,
            "shares": float(row["shares"]),
            "pnl": float(row["pnl"]) if row["pnl"] is not None else 0.0,
            "result": row["result"],
            "exit_reason": row["exit_reason"],
            "opened_at": float(row["opened_at"] or 0.0),
            "closed_at": float(row["closed_at"] or 0.0),
            "market_end_ts": float(row["market_end_ts"] or 0.0),
        }
        for row in rows
    ]


def insert_log(ts: float, line: str) -> None:
    """Persist one dashboard log line (called from the web log-writer thread)."""
    _execute("INSERT INTO logs (ts, line) VALUES (?, ?)", (ts, line))


def get_recent_logs(limit: int = 200) -> list[str]:
    """Newest `limit` log lines, returned oldest-first for chronological display."""
    rows = _fetchall("SELECT line FROM logs ORDER BY id DESC LIMIT ?", (limit,))
    return [row["line"] for row in reversed(rows)]


def prune_logs(keep: int = 5000) -> None:
    """Delete all but the newest `keep` log rows to bound table growth."""
    _execute("DELETE FROM logs WHERE id <= (SELECT MAX(id) FROM logs) - ?", (keep,))


def insert_book_snapshot(order_id: str, side: str, entry_price: float,
                          best_bid: Optional[float], best_ask: Optional[float],
                          spread: Optional[float], secs_to_expiry: Optional[int],
                          triggered: Optional[str], ts: float) -> None:
    """Persist one per-poll order-book snapshot for an OPEN position (see
    position_book_snapshots in schema.sql). Called every loop from
    check_early_exits — keep it a single cheap INSERT."""
    _execute(
        """
        INSERT INTO position_book_snapshots
            (order_id, side, entry_price,
             best_bid, best_ask, spread, secs_to_expiry, triggered, ts)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (order_id, side, entry_price,
         best_bid, best_ask, spread, secs_to_expiry, triggered, ts),
    )


def prune_book_snapshots(keep: int = 50000) -> None:
    """Delete all but the newest `keep` snapshot rows to bound table growth."""
    _execute(
        "DELETE FROM position_book_snapshots "
        "WHERE id <= (SELECT MAX(id) FROM position_book_snapshots) - ?",
        (keep,),
    )


def load_open_positions() -> list[OpenPosition]:
    """Reload still-OPEN positions on startup (crash/restart recovery)."""
    rows = _fetchall(
        """
        SELECT order_id, market_id, token_id, side, entry_price, shares,
               usd_size, opened_at, market_end_ts
        FROM positions WHERE status='OPEN'
        """
    )
    return [
        OpenPosition(
            market_id=row["market_id"],
            token_id=row["token_id"],
            side=row["side"],
            entry_price=float(row["entry_price"]),
            shares=float(row["shares"]),
            usd_size=float(row["usd_size"]),
            opened_at=float(row["opened_at"] or 0.0),
            order_id=row["order_id"],
            market_end_ts=float(row["market_end_ts"] or 0.0),
        )
        for row in rows
    ]


def get_or_init_balance(seed: float) -> float:
    """First-ever startup: seed the account balance from `seed`. After that,
    the DB row is authoritative — restarts don't reset it."""
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT balance FROM account_state WHERE id = 1").fetchone()
        if row is not None:
            return float(row["balance"])
        conn.execute("INSERT INTO account_state (id, balance) VALUES (1, ?)", (seed,))
        return seed


def update_balance(balance: float) -> None:
    _execute(
        "INSERT INTO account_state (id, balance) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET balance = excluded.balance, "
        "updated_at = CURRENT_TIMESTAMP",
        (balance,),
    )


# -- Market snapshots (calibration / backtests; docs/EDGE_IMPROVEMENT_TODO.md section 1) --
_SNAPSHOT_COLS = (
    'ts', 'window_start', 'market_id', 'secs_to_expiry',
    'yes_bid', 'yes_ask', 'no_bid', 'no_ask',
    'yes_bids', 'yes_asks', 'no_bids', 'no_asks', 'tick_size',
    'price_source', 'cl_now', 'cl_start', 'cl_age', 'ex_now', 'ex_start',
    'sigma_per_s', 'z', 'p_up', 'edge_yes', 'edge_no',
    'settlement_model', 'price_to_beat', 'twap_lookback_seconds',
    'expected_twap', 'twap_stddev', 'known_twap_seconds',
)
_SNAPSHOT_BUF_MAX = 5000
_snapshot_buf: list = []
_snapshot_buf_lock = threading.Lock()


def queue_snapshot(row: dict) -> None:
    """Buffer one snapshot row in memory (no I/O). flush_snapshots() writes the batch."""
    with _snapshot_buf_lock:
        if len(_snapshot_buf) >= _SNAPSHOT_BUF_MAX:
            # DB stalled: drop the oldest half instead of growing without bound.
            del _snapshot_buf[:_SNAPSHOT_BUF_MAX // 2]
        _snapshot_buf.append(tuple(row.get(c) for c in _SNAPSHOT_COLS))


def flush_snapshots() -> int:
    """Write all buffered snapshot rows in ONE transaction. Run via run_in_executor.
    Returns the number of rows written; raises on DB error (rows are dropped)."""
    with _snapshot_buf_lock:
        rows = list(_snapshot_buf)
        _snapshot_buf.clear()
    if not rows:
        return 0
    sql = (
        f"INSERT INTO market_snapshots ({','.join(_SNAPSHOT_COLS)}) "
        f"VALUES ({','.join('?' * len(_SNAPSHOT_COLS))})"
    )
    with _lock:
        conn = _get_conn()
        try:
            conn.execute('BEGIN')
            conn.executemany(sql, rows)
            conn.execute('COMMIT')
        except Exception:
            try:
                conn.execute('ROLLBACK')
            except Exception:
                pass
            raise
    return len(rows)


def get_unresolved_windows(oldest_window_start: int, latest_window_start: int,
                           limit: int = 10) -> list[tuple[int, str]]:
    """Windows that have snapshots but no recorded outcome yet, oldest first.
    Returns [(window_start, market_id), ...]."""
    rows = _fetchall(
        '''
        SELECT s.window_start AS window_start, MIN(s.market_id) AS market_id
        FROM market_snapshots s
        LEFT JOIN market_outcomes o ON o.window_start = s.window_start
        WHERE o.window_start IS NULL
          AND s.window_start BETWEEN ? AND ?
        GROUP BY s.window_start
        ORDER BY s.window_start
        LIMIT ?
        ''',
        (oldest_window_start, latest_window_start, limit),
    )
    return [(int(r['window_start']), r['market_id']) for r in rows]


def upsert_market_outcome(window_start: int, market_id: Optional[str],
                          outcome: str, source: str) -> None:
    _execute(
        '''
        INSERT INTO market_outcomes (window_start, market_id, outcome, source, resolved_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(window_start) DO UPDATE SET
            market_id = excluded.market_id, outcome = excluded.outcome,
            source = excluded.source, resolved_at = excluded.resolved_at
        ''',
        (int(window_start), market_id, outcome, source, time.time()),
    )


def prune_market_snapshots(retention_days: int) -> int:
    """Delete snapshots older than retention_days. Returns rows deleted."""
    cur = _execute(
        'DELETE FROM market_snapshots WHERE ts < ?',
        (time.time() - retention_days * 86400,),
    )
    return cur.rowcount if cur.rowcount is not None else 0


def get_strategy_links() -> list[dict]:
    """Other running strategy instances for the dashboard nav menu."""
    rows = _fetchall(
        "SELECT name, url FROM strategy_links "
        "WHERE enabled = 1 ORDER BY sort_order ASC, id ASC"
    )
    return [dict(row) for row in rows]


def retain_settlement(market_id, window_start, payload=None, conflict=False):
    import json
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM settlement_terms WHERE market_id=?", (market_id,)).fetchone()
        if row and (row["window_start"] != window_start or
                    (payload is not None and json.loads(row["payload"]) != payload)):
            conflict = True
        if row:
            if conflict:
                conn.execute("UPDATE settlement_terms SET conflict=1, updated_at=? WHERE market_id=?",
                             (time.time(), market_id))
            return None if conflict or row["conflict"] else json.loads(row["payload"])
        if payload is not None:
            conn.execute("INSERT INTO settlement_terms VALUES (?,?,?,?,?)",
                         (market_id, window_start, json.dumps(payload), int(conflict), time.time()))
        return None if conflict else payload


def audit(decision_id, market_id, stage, payload):
    import json
    _execute("CREATE TABLE IF NOT EXISTS decision_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, decision_id TEXT NOT NULL, ts REAL NOT NULL, market_id TEXT NOT NULL, stage TEXT NOT NULL, payload TEXT NOT NULL)")
    _execute("INSERT INTO decision_audit(decision_id,ts,market_id,stage,payload) VALUES (?,?,?,?,?)",
             (decision_id, time.time(), market_id, stage,
              json.dumps(payload, ensure_ascii=False, allow_nan=False, default=str)))


def day_equity(day, equity):
    _execute("CREATE TABLE IF NOT EXISTS risk_day (day TEXT PRIMARY KEY, equity REAL NOT NULL)")
    _execute("INSERT OR IGNORE INTO risk_day VALUES (?,?)", (day, equity))
    return float(_fetchone("SELECT equity FROM risk_day WHERE day=?", (day,))[0])
