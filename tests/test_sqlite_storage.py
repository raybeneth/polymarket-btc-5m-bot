"""storage.db against a throwaway SQLite file: schema, P&L generated columns,
restart recovery, balance upsert, log pruning."""
import time

import pytest

from execution.risk import OpenPosition
from storage import db


@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "_conn", None)
    db.init_schema()
    db.init_schema()  # idempotent
    yield
    db._conn.close()


def _pos(order_id, entry=0.6, shares=10.0):
    now = time.time()
    return OpenPosition(
        market_id="m", token_id="t", side="YES", entry_price=entry,
        shares=shares, usd_size=entry * shares, opened_at=now,
        order_id=order_id, market_end_ts=now + 300,
    )


def test_open_close_pnl_and_stats():
    db.insert_open(_pos("0x" + "a" * 64), "paper", 6.0)
    db.insert_open(_pos("b"), "paper", 6.0)
    db.insert_open(_pos("c"), "paper", 6.0)

    assert db.close_position("0x" + "a" * 64, 1.0, "SETTLE") == {"pnl": 4.0, "result": "WIN"}
    assert db.close_position("b", 0.0, "SETTLE") == {"pnl": -6.0, "result": "LOSS"}
    assert db.close_position("missing", 1.0, "SETTLE") is None

    stats = db.get_stats()
    assert stats["total_trades"] == 3 and stats["today_trades"] == 3
    assert stats["wins"] == 1 and stats["losses"] == 1
    assert stats["total_pnl"] == pytest.approx(-2.0)

    closed = db.get_recent_closed(None)
    assert [r["order_id"] for r in closed] == ["b", "0x" + "a" * 64]
    assert closed[0]["closed_at"] > 0

    open_rows = db.load_open_positions()
    assert [p.order_id for p in open_rows] == ["c"]
    assert open_rows[0].market_end_ts > open_rows[0].opened_at


def test_balance_seed_then_update():
    assert db.get_or_init_balance(100.0) == 100.0
    db.update_balance(92.5)
    assert db.get_or_init_balance(100.0) == 92.5


def test_logs_prune_and_order():
    for i in range(10):
        db.insert_log(time.time(), f"line{i}")
    db.prune_logs(keep=3)
    assert db.get_recent_logs(200) == ["line7", "line8", "line9"]


def test_book_snapshots_and_links():
    db.insert_book_snapshot("c", "YES", 0.6, 0.59, 0.61, 0.02, 120, None, time.time())
    db.prune_book_snapshots(keep=1)
    assert db.get_strategy_links() == []


def test_existing_database_keeps_historical_values():
    db._execute("ALTER TABLE positions ADD COLUMN combined_score REAL NULL")
    db._execute("ALTER TABLE positions ADD COLUMN filter_scores TEXT NULL")
    db.insert_open(_pos("historical"), "paper", 6.0)
    db._execute("UPDATE positions SET combined_score = 55, filter_scores = ? WHERE order_id = ?",
                ('{"direction": 70}', "historical"))

    db.init_schema()
    db.insert_open(_pos("new"), "paper", 6.0)
    historical = db._fetchone("SELECT * FROM positions WHERE order_id = ?", ("historical",))
    current = db._fetchone("SELECT * FROM positions WHERE order_id = ?", ("new",))
    assert historical["combined_score"] == 55
    assert historical["filter_scores"] == '{"direction": 70}'
    assert current["combined_score"] is None
    assert current["filter_scores"] is None
    assert len(db.load_open_positions()) == 2
    assert db.close_position("historical", 1.0, "SETTLE")["pnl"] == 4.0


def test_market_snapshots_write_without_direction_fields(monkeypatch):
    from types import SimpleNamespace
    from config import Valuation
    from utils import snapshot

    now = time.time()
    market = SimpleNamespace(market_id="market", end_timestamp=now + 120)
    monkeypatch.setattr(snapshot.fair_value, "check", lambda *args, **kwargs: Valuation(
        True, "test", {"p_up": 0.65, "source": "chainlink", "sigma_per_s": 0.0001}))
    row = snapshot.build_row(market, None, None)
    with db._snapshot_buf_lock:
        db._snapshot_buf.clear()
    db.queue_snapshot(row)
    assert db.flush_snapshots() == 1
    stored = db._fetchone("SELECT * FROM market_snapshots WHERE market_id = ?", ("market",))
    assert stored["p_up"] == 0.65
    assert stored["yes_ask"] is None
    assert "dir_score" not in stored.keys()


def test_twap_schema_upgrade_preserves_old_snapshots():
    columns = ("settlement_model", "price_to_beat", "twap_lookback_seconds",
               "expected_twap", "twap_stddev", "known_twap_seconds")
    for column in columns:
        db._execute(f"ALTER TABLE market_snapshots DROP COLUMN {column}")
    db._execute("INSERT INTO market_snapshots (ts, window_start, market_id, secs_to_expiry, cl_start) "
                "VALUES (1, 0, 'old', 299, 53215)")
    db.init_schema()
    db.init_schema()
    old = db._fetchone("SELECT * FROM market_snapshots WHERE market_id='old'")
    assert old["cl_start"] == 53215
    assert old["price_to_beat"] is None
    with db._snapshot_buf_lock:
        db._snapshot_buf.clear()
    db.queue_snapshot({"ts": 2, "window_start": 0, "market_id": "new", "secs_to_expiry": 298,
                       "cl_start": 53215, "price_to_beat": 53042,
                       "settlement_model": "twap60_arithmetic_diffusion",
                       "twap_lookback_seconds": 60, "expected_twap": 53057,
                       "twap_stddev": 4, "known_twap_seconds": 50})
    assert db.flush_snapshots() == 1
    current = db._fetchone("SELECT * FROM market_snapshots WHERE market_id='new'")
    assert current["cl_start"] == 53215
    assert current["price_to_beat"] == 53042
    assert current["expected_twap"] == 53057
