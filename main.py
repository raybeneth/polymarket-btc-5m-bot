"""
Polymarket BTC 5-min Bot — Main Loop
=====================================

Architecture:
  1. BTC price feed (Binance WS) starts in background
  2. Market scanner polls Gamma API for active BTC 5-min markets
  3. For each active market, every ~2 seconds:
       a. Fetch YES + NO order books from CLOB
       b. Calculate both sides' executable net edge
       c. Trade the better side within a fixed risk budget
  4. Expired positions are resolved periodically
  5. Risk state is checked before every trade
  6. Web dashboard served on port 8080

One trade per market per market-lifetime (deduplication via `_traded_markets`).
"""
import asyncio
import logging
import time
from typing import Optional

import aiohttp

from config import (
    PAPER_TRADING, ACCOUNT_BALANCE_USD,
    TOTAL_DEPOSITS_USD,
)
from feeds import btc_price, chainlink_price
from config import FUNDER_ADDRESS
from feeds.polymarket_clob import (
    run_scanner, get_active_markets, fetch_both_books, create_session,
    fetch_user_pnl_series,
)
from execution import edge
from execution import order_manager
from execution.risk import get_state
from storage import db
from utils.logger import setup_logging, attach_web_logger, log_entry_check
from utils import snapshot
from web import server as web_server

log = logging.getLogger(__name__)

# Markets we've already traded in this run (prevents double-entry per market)
_traded_markets: set[str] = set()


# Historical stats (loaded once at startup)
_history: dict = {}
_start_time: float = 0.0

# Most recently closed positions, newest first (refreshed each loop cycle)
_recent_closed: list = []

# Cache of btc_target per 5-min window_start timestamp, so the dashboard
# target price doesn't jitter as ticks enter/leave the rolling buffer.
_target_cache: dict[int, float] = {}


# Live mode's wallet USDC balance, polled periodically (see main_loop) — paper
# mode uses the DB-backed RiskState.balance instead, no polling needed.
_wallet_balance: Optional[float] = None

# Live mode's cumulative P&L series straight from Polymarket's own P&L API
# (see feeds.polymarket_clob.fetch_user_pnl_series), polled periodically so the
# dashboard's Profit/Loss curve/number match polymarket.com exactly. None until
# the first successful fetch — live mode never falls back to the local series,
# the dashboard shows a loading state instead. Paper mode leaves it None and
# uses the locally computed series.
_pnl_series_remote: Optional[list] = None
# True when the latest live-mode fetch failed; the last good series is kept.
_pnl_series_stale: bool = False


async def evaluate_market(session: aiohttp.ClientSession, market) -> None:
    """Record market inputs and trade executable settlement-value discrepancies."""
    yes_book, no_book = await fetch_both_books(session, market)
    if yes_book is None or no_book is None:
        log_entry_check(market.market_id, "book_fetch", "开仓检查：YES/NO盘口获取失败，等待下一轮")
        return
    snapshot.record(market, yes_book, no_book)
    state = get_state()
    if web_server.is_trading_paused():
        log_entry_check(market.market_id, "paused", "开仓检查：交易已暂停")
        return
    if state.position_for_market(market.market_id):
        log_entry_check(market.market_id, "holding", "开仓检查：已有持仓，继续持仓管理，不重复开仓")
        return
    if market.market_id in _traded_markets:
        log_entry_check(market.market_id, "traded", "开仓检查：本轮市场已交易，等待下一轮市场")
        return
    checks = []
    decision = edge.entry_decision(market, yes_book, no_book, checks,
                                   cash=None if PAPER_TRADING else _wallet_balance)
    account_ok, account_reason = state.can_trade(0)
    status = ",".join(code for code, _ in checks) + f":account={account_ok}"
    summary = "；".join(message for _, message in checks)
    log_entry_check(market.market_id, status,
                    f"开仓检查：剩余={market.end_timestamp - time.time():.0f}s；{summary}；"
                    f"账户持仓/日亏损={'通过' if account_ok else account_reason}；余额及下单前复核待执行")
    if decision is None:
        return
    log.info(
        "市场=%s %s fair=%.4f VWAP=%.4f fee=%.4f edge=%+.4f limit=%.4f shares=%.2f budget=$%.2f",
        market.market_id[:12], decision.side, decision.fair_probability, decision.entry_price,
        decision.fee_per_share, decision.net_edge,
        decision.limit_price, decision.shares, decision.trade_size_usd,
        extra={"trading_event": "SIGNAL"},
    )
    if await order_manager.execute(decision):
        _traded_markets.add(market.market_id)


def _build_web_state() -> dict:
    """Build state dict for web dashboard."""
    state = get_state()
    now = time.time()

    positions = []
    for pos in state.open_positions:
        remaining = max(0, int(pos.market_end_ts - now)) if pos.market_end_ts > 0 else 0
        # Target = BTC price at the start of this market's own 5-min window —
        # the same reference point resolve_expired_positions() settles against,
        # i.e. the level BTC needs to stay above (YES) / below (NO) to win.
        # Cached so it doesn't jitter as ticks rotate through the buffer.
        if pos.market_end_ts > 0:
            tgt_key = int(pos.market_end_ts - 300)
            target = _target_cache.get(tgt_key)
            if target is None:
                target = (chainlink_price.get_price_at(pos.market_end_ts - 300)
                          or btc_price.get_price_at(pos.market_end_ts - 300))
                if target is not None:
                    _target_cache[tgt_key] = target
        else:
            target = None
        positions.append({
            "side": pos.side,
            "entry": pos.entry_price,
            "qty": pos.shares,
            "hold": int(now - pos.opened_at),
            "expiry": remaining,
            "order_id": pos.order_id,
            "target": round(target, 2) if target is not None else None,
        })

    # Persistent chart reference: the open price of the CURRENT 5-min window
    # (the level BTC must stay above/below for the ongoing up/down market to
    # resolve). Always available even when we hold no position, so the dashboard
    # can always show a target line — not only while a trade is open.
    # Cached per window so the target doesn't jitter as ticks enter/leave the buffer.
    # DISABLED 2026-08-01: the target line was a chart-only overlay.
    # window_start = (int(now) // 300) * 300
    # btc_target = _target_cache.get(window_start)
    # if btc_target is None:
    #     btc_target = btc_price.get_price_at(window_start)
    #     if btc_target is not None:
    #         _target_cache[window_start] = btc_target

    # Cumulative P&L over time for the dashboard's Profit/Loss chart.
    # Live mode: Polymarket's own P&L series only (authoritative — matches the
    # site's widget exactly, and unlike the local figure it accounts for trades
    # the bot never recorded, on-chain settlements, and fees). No local
    # fallback: None until the first fetch lands, and the dashboard shows a
    # loading state. Paper mode: computed from the local positions table.
    if not PAPER_TRADING:
        pnl_series = _pnl_series_remote
    else:
        # _recent_closed is newest-first (closed_at DESC); walk it in chronological
        # order to build a running total, one point per closed trade. Two trades
        # closing in the same second collapse into one point (last value wins) —
        # the chart library requires strictly increasing, unique timestamps.
        pnl_series = []
        running = 0.0
        for h in reversed(_recent_closed):
            running += h["pnl"] or 0.0
            ts = h["closed_at"] or h["opened_at"]
            if not ts:
                continue
            ts = int(ts)
            if pnl_series and pnl_series[-1]["t"] == ts:
                pnl_series[-1]["v"] = round(running, 4)
            else:
                pnl_series.append({"t": ts, "v": round(running, 4)})

    return {
        "btc_price": btc_price.get_latest(),
        "btc_connected": btc_price.is_connected(),
        # DISABLED 2026-08-01: both fields fed only the BTC candlestick chart,
        # now commented out. btc_history in particular re-bucketed ~300 points
        # on every 2s broadcast while no frontend code ever read it.
        # "btc_history": btc_price.get_chart_series(),
        # "btc_target": round(btc_target, 2) if btc_target is not None else None,
        "paper_trading": PAPER_TRADING,
        "trading_paused": web_server.is_trading_paused(),
        "total_deposits": TOTAL_DEPOSITS_USD,
        "account_balance": state.balance if PAPER_TRADING else _wallet_balance,
        "markets_count": len(get_active_markets()),
        "today": {
            "trades": state.trades_today,
            "wins": state.wins_today,
            "losses": state.losses_today,
            "pnl": round(state.daily_pnl, 4),
        },
        "all_time": {
            "trades": _history.get("total_trades", 0),
            "wins": _history.get("wins", 0),
            "losses": _history.get("losses", 0),
            "pnl": round(_history.get("total_pnl", 0.0), 4),
        },
        "positions": positions,
        "pnl_series": pnl_series,
        "pnl_series_stale": (not PAPER_TRADING) and _pnl_series_stale,
        "history": [
            {
                "side": h["side"],
                "mode": h["mode"],
                "entry": h["entry_price"],
                "exit": h["exit_price"],
                "qty": h["shares"],
                "pnl": round(h["pnl"], 4),
                "result": h["result"],
                "reason": h["exit_reason"],
                "hold": int(h["closed_at"] - h["opened_at"]) if h["closed_at"] and h["opened_at"] else 0,
                "closed_ago": int(now - h["closed_at"]) if h["closed_at"] else 0,
                "opened_at": h["opened_at"],
                "market_end_ts": h.get("market_end_ts", 0.0),
                "order_id": h["order_id"],
            }
            for h in _recent_closed
        ],
        "uptime": int(now - _start_time),
    }


async def main_loop() -> None:
    global _history, _start_time, _recent_closed, _wallet_balance, _pnl_series_remote, _pnl_series_stale
    _start_time = time.time()

    loop = asyncio.get_event_loop()

    # Ensure the positions + logs tables exist, then load historical stats via SQL
    await loop.run_in_executor(None, db.init_schema)

    # Restore the dashboard's Live Log from previous runs so it isn't empty on
    # restart (core logs are sparse; persisting them keeps continuity).
    try:
        prior_logs = await loop.run_in_executor(None, db.get_recent_logs)
        if prior_logs:
            web_server.preload_logs(prior_logs)
            log.info(f"已从 SQLite 恢复 {len(prior_logs)} 条历史日志")
    except Exception as exc:
        log.debug(f"历史日志加载失败: {exc}")

    _history = await loop.run_in_executor(None, db.get_stats)
    log.info(
        f"历史记录已加载: 共{_history['total_trades']}笔, "
        f"W={_history['wins']} L={_history['losses']} "
        f"PnL={_history['total_pnl']:+.2f}"
    )

    # Sync RiskState with today's history
    state = get_state()
    state.trades_today = _history.get("today_trades", 0)
    state.wins_today = _history.get("today_wins", 0)
    state.losses_today = _history.get("today_losses", 0)
    state.daily_pnl = _history.get("today_pnl", 0.0)

    # Paper-mode virtual balance: seeded from ACCOUNT_BALANCE_USD only on the
    # very first-ever startup — the DB row is authoritative after that, so
    # restarts don't reset it back to the starting value.
    state.balance = await loop.run_in_executor(None, db.get_or_init_balance, ACCOUNT_BALANCE_USD)
    log.info(f"账户余额已加载: ${state.balance:.2f}")

    # Restore any positions still OPEN in the DB (e.g. after a restart)
    state.open_positions = await loop.run_in_executor(None, db.load_open_positions)
    if state.open_positions:
        log.info(f"已从 SQLite 恢复 {len(state.open_positions)} 个未平仓仓位")

    _recent_closed = await loop.run_in_executor(None, db.get_recent_closed, None)

    # Start web server
    await web_server.start_web_server()

    # Start BTC price feed
    await btc_price.start_feed()
    await chainlink_price.start_feed()

    async with create_session() as session:
        if not PAPER_TRADING:
            await order_manager.reconcile_positions(session)
        asyncio.create_task(run_scanner(session), name="market_scanner")
        snapshot.start(session)
        await asyncio.sleep(3.0)
        log.info("主循环已启动")

        loop_count = 0
        while True:
            loop_count += 1

            markets = get_active_markets()

            if not markets:
                log_entry_check("扫描", "no_markets", "主循环运行中，暂无可评估市场，等待扫描结果")
                web_server.update_state(_build_web_state())
                await web_server.broadcast()
                await asyncio.sleep(5.0)
                continue

            try:
                market_list = list(markets.values())
                tasks = [evaluate_market(session, m) for m in market_list]
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for m, result in zip(market_list, results):
                    if isinstance(result, Exception):
                        log_entry_check(m.market_id, "error", f"开仓检查异常：{type(result).__name__}，详见 errors.log")
                        log.error(f"[{m.market_id[:10]}] evaluate_market 异常: {result!r}", exc_info=result)
                await order_manager.check_early_exits(session)
                await order_manager.resolve_expired_positions(session)
                # Full closed-history is only for the dashboard — refresh it
                # every ~5 loops instead of every loop to keep the hot path lean.
                if loop_count % 5 == 1:
                    _recent_closed = await loop.run_in_executor(None, db.get_recent_closed, None)
                # Live mode's dashboard balance is the real wallet — a network
                # call, so poll it far less often than the hot path (~every 15
                # loops / 30s). Paper mode never touches this; its balance is
                # the DB-backed RiskState.balance, updated inline on open/close.
                if not PAPER_TRADING and loop_count % 15 == 1:
                    _wallet_balance = await order_manager.get_funder_onchain_balance_usdc(session)
                    if _wallet_balance is None:
                        _wallet_balance = await loop.run_in_executor(None, order_manager.get_wallet_balance_usdc)
                    # Refresh the authoritative P&L series alongside the balance
                    # (both are the same cadence of Polymarket network reads).
                    remote_pnl = await fetch_user_pnl_series(session, FUNDER_ADDRESS)
                    if remote_pnl is not None:
                        _pnl_series_remote = remote_pnl
                    _pnl_series_stale = remote_pnl is None
                # Periodic on-chain reconciliation (live mode only) — catches desync
                # from partial fills, crashes mid-order, or unconfirmed sells that
                # this loop's own bookkeeping can't detect on its own.
                if not PAPER_TRADING and loop_count % 30 == 1:
                    await order_manager.reconcile_positions(session)
            except (ConnectionResetError, aiohttp.ClientError, OSError) as exc:
                log.warning(f"网络异常，跳过本轮循环: {exc}")

            # Update web dashboard
            # Re-compute all_time to include new trades from this session
            _history["total_trades"] = (
                _history.get("total_trades", 0)
                + max(0, state.trades_today - _history.get("today_trades", 0))
            )
            _history["wins"] = (
                _history.get("wins", 0)
                + max(0, state.wins_today - _history.get("today_wins", 0))
            )
            _history["losses"] = (
                _history.get("losses", 0)
                + max(0, state.losses_today - _history.get("today_losses", 0))
            )
            _history["total_pnl"] = (
                _history.get("total_pnl", 0.0)
                + (state.daily_pnl - _history.get("today_pnl", 0.0))
            )
            # Sync today snapshot
            _history["today_trades"] = state.trades_today
            _history["today_wins"] = state.wins_today
            _history["today_losses"] = state.losses_today
            _history["today_pnl"] = state.daily_pnl

            web_server.update_state(_build_web_state())
            await web_server.broadcast()

            # Clean up expired traded markets
            active_ids = set(markets.keys())
            _traded_markets.difference_update(_traded_markets - active_ids)

            # Evict stale target cache entries (keep only last 10 minutes)
            cache_cutoff = int(time.time()) - 600
            for k in [k for k in _target_cache if k < cache_cutoff]:
                del _target_cache[k]


            await asyncio.sleep(2.0)


def main() -> None:
    setup_logging()
    attach_web_logger()

    mode = "PAPER" if PAPER_TRADING else "LIVE"
    log.info(f"Polymarket BTC 5分钟机器人启动中 ({mode} 模式)")

    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        state = get_state()
        w, l = state.wins_today, state.losses_today
        wr = w / (w + l) * 100 if (w + l) > 0 else 0
        log.info(
            f"已关闭 | 交易数={state.trades_today} "
            f"W={w} L={l} ({wr:.0f}%) | PnL={state.daily_pnl:+.2f} USD"
        )


if __name__ == "__main__":
    main()
