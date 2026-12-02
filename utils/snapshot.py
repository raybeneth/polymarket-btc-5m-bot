"""
Market snapshot recorder (docs/EDGE_IMPROVEMENT_TODO.md section 1).

Purely observational: every active market is recorded on every evaluation
cycle (~2s) whether or not a trade happens, plus the final resolved outcome
after expiry. Nothing here may ever affect a trading decision, and nothing
here may raise into the main loop.

Public API:
  record(market, yes_book, no_book, dir_result=None)  - sync, no I/O (buffers a row)
  start(session)                                      - launch flush + outcome-backfill tasks
"""
import asyncio
import json
import logging
import math
import time
from typing import Optional

from config import (
    SNAPSHOT_ENABLED,
    SNAPSHOT_RETENTION_DAYS,
    SNAPSHOT_OUTCOME_BACKFILL_MAX_AGE_S,
    FEE_PER_SHARE,
    MARKET_DURATION_SECONDS,
)
from feeds import btc_price, chainlink_price
from feeds.polymarket_clob import fetch_market_outcome
from filters import fair_value
from storage import db

log = logging.getLogger(__name__)

_FLUSH_INTERVAL_S = 5.0
_OUTCOME_INTERVAL_S = 30.0
_PRUNE_INTERVAL_S = 3600.0
_OUTCOME_SETTLE_LAG_S = 20          # wait this long after expiry before asking Gamma
_OUTCOME_BATCH = 10


def _side_levels(levels, n: int = 3) -> Optional[str]:
    if not levels:
        return None
    return json.dumps([[lvl.price, lvl.size] for lvl in levels[:n]])


def build_row(market, yes_book, no_book, dir_result=None) -> dict:
    """Build one market_snapshots row (a dict keyed by db._SNAPSHOT_COLS)."""
    now = time.time()
    window_start = int(market.end_timestamp - MARKET_DURATION_SECONDS)
    remaining = max(0.0, market.end_timestamp - now)

    yes_ask = yes_book.best_ask if yes_book else None
    no_ask = no_book.best_ask if no_book else None

    # One model evaluation per row: ask=0.0 is a dummy so check() always
    # returns p_up; both sides' edge are derived below from that single p_up.
    fv = fair_value.check(market.end_timestamp, "YES", 0.0, now=now)
    d = fv.details or {}
    p_up = d.get("p_up")
    sigma = d.get("sigma_per_s")
    cl_start = d.get("start") if d.get("source") == "chainlink" else None

    z = None
    start, px_now = d.get("start"), d.get("now")
    if start and px_now and sigma and remaining > 0:
        z = math.log(px_now / start) / (sigma * math.sqrt(remaining))

    edge_yes = (p_up - yes_ask - FEE_PER_SHARE) if (p_up is not None and yes_ask is not None) else None
    edge_no = ((1.0 - p_up) - no_ask - FEE_PER_SHARE) if (p_up is not None and no_ask is not None) else None

    # Raw inputs from both feeds, independent of which one the model picked.
    cl_now = chainlink_price.get_latest()
    cl_age = chainlink_price.get_latest_age()
    if cl_start is None:
        cl_start = chainlink_price.get_price_at(window_start, tolerance=5.0)
    ex_now = btc_price.get_latest()
    ex_start = btc_price.get_price_at(window_start, tolerance=30.0)

    dir_score = mom_score = consistency = None
    if dir_result is not None:
        dd = dir_result.details or {}
        dir_score = dd.get("score_raw")
        mom_score = (dd.get("momentum") or {}).get("momentum_score")
        consistency = dd.get("consistency")

    return {
        "ts": now,
        "window_start": window_start,
        "market_id": market.market_id,
        "secs_to_expiry": remaining,
        "yes_bid": yes_book.best_bid if yes_book else None,
        "yes_ask": yes_ask,
        "no_bid": no_book.best_bid if no_book else None,
        "no_ask": no_ask,
        "yes_bids": _side_levels(yes_book.bids) if yes_book else None,
        "yes_asks": _side_levels(yes_book.asks) if yes_book else None,
        "no_bids": _side_levels(no_book.bids) if no_book else None,
        "no_asks": _side_levels(no_book.asks) if no_book else None,
        "tick_size": (yes_book.tick_size if yes_book else None) or (no_book.tick_size if no_book else None),
        "price_source": d.get("source"),
        "cl_now": cl_now,
        "cl_start": cl_start,
        "cl_age": None if cl_age == float("inf") else cl_age,
        "ex_now": ex_now,
        "ex_start": ex_start,
        "sigma_per_s": sigma,
        "z": z,
        "p_up": p_up,
        "edge_yes": edge_yes,
        "edge_no": edge_no,
        "dir_score": dir_score,
        "mom_score": mom_score,
        "consistency": consistency,
    }


def record(market, yes_book, no_book, dir_result=None) -> None:
    """Buffer one snapshot. Never raises; a no-op when SNAPSHOT_ENABLED is false."""
    if not SNAPSHOT_ENABLED:
        return
    try:
        db.queue_snapshot(build_row(market, yes_book, no_book, dir_result))
    except Exception as exc:
        log.warning(f"快照记录失败(忽略): {type(exc).__name__}: {exc}")


async def _flush_loop() -> None:
    loop = asyncio.get_event_loop()
    last_prune = 0.0
    while True:
        await asyncio.sleep(_FLUSH_INTERVAL_S)
        try:
            await loop.run_in_executor(None, db.flush_snapshots)
            if time.time() - last_prune >= _PRUNE_INTERVAL_S:
                deleted = await loop.run_in_executor(
                    None, db.prune_market_snapshots, SNAPSHOT_RETENTION_DAYS
                )
                last_prune = time.time()
                if deleted:
                    log.info(f"快照清理: 删除 {deleted} 行(保留 {SNAPSHOT_RETENTION_DAYS} 天)")
        except Exception as exc:
            log.warning(f"快照写入失败(本批丢弃): {type(exc).__name__}: {exc}")


async def _outcome_loop(session) -> None:
    loop = asyncio.get_event_loop()
    while True:
        await asyncio.sleep(_OUTCOME_INTERVAL_S)
        try:
            now = int(time.time())
            latest = now - MARKET_DURATION_SECONDS - _OUTCOME_SETTLE_LAG_S
            oldest = now - SNAPSHOT_OUTCOME_BACKFILL_MAX_AGE_S
            pending = await loop.run_in_executor(
                None, db.get_unresolved_windows, oldest, latest, _OUTCOME_BATCH
            )
            for window_start, market_id in pending:
                outcome = await fetch_market_outcome(session, window_start)
                if outcome is None:
                    continue   # not resolved yet; retried next round until the max age
                await loop.run_in_executor(
                    None, db.upsert_market_outcome, window_start, market_id, outcome, "polymarket"
                )
        except Exception as exc:
            log.warning(f"结算回填失败(下轮重试): {type(exc).__name__}: {exc}")


def start(session) -> None:
    """Launch the background flush + outcome-backfill tasks. Call once at startup."""
    if not SNAPSHOT_ENABLED:
        log.info("市场快照记录已关闭 (SNAPSHOT_ENABLED=false)")
        return
    asyncio.create_task(_flush_loop(), name="snapshot_flush")
    asyncio.create_task(_outcome_loop(session), name="snapshot_outcomes")
    log.info("市场快照记录已启动")
