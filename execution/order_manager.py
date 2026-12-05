"""
Order manager — places and tracks limit orders on Polymarket CLOB.

Two modes:
  PAPER_TRADING=true  → logs trade intent, simulates fill at entry price
  PAPER_TRADING=false → submits real order via polymarket-client's AsyncSecureClient.
                        py-clob-client-v2 (CLOB V2's first SDK) has a still-open
                        upstream bug where L1 auth always binds the API key to
                        the signer EOA regardless of signature_type/funder,
                        which rejects every order for proxy/deposit-wallet
                        accounts ("maker address not allowed" / "order signer
                        address has to be the address of the API KEY" — see
                        github.com/Polymarket/py-clob-client-v2 issues #48-90).
                        polymarket-client is Polymarket's newer unified SDK and
                        resolves the funder/wallet correctly.

Order strategy:
  - Buy limit capped by settlement probability minus fees and required net edge
  - GTC with manual cancel after ORDER_FILL_TIMEOUT_SECONDS
  - On rejection / timeout → cancel and skip
"""
import asyncio
import logging
import math
import time
import uuid
from typing import Optional

import aiohttp

from config import (
    PAPER_TRADING,
    PRIVATE_KEY,
    FUNDER_ADDRESS,
    POLYGON_RPC_URL,
    PUSD_CONTRACT_ADDRESS,
    ORDER_FILL_TIMEOUT_SECONDS,
    TradeDecision,
    EDGE_FEES_CONFIGURED,
    EDGE_TRADE_BUDGET_USD,
    EDGE_MAX_BOOK_AGE_SECONDS,
    EDGE_MIN_ENTRY_REMAINING,
    FAIR_VALUE_MIN_EDGE,
    FEE_PER_SHARE,
    MAX_DAILY_LOSS_USD,
)
from execution import edge
from filters import fair_value
from execution.risk import OpenPosition, get_state
from storage import db
from utils.logger import log_trade, log_position_open, log_position_close

log = logging.getLogger(__name__)
trade_log = logging.LoggerAdapter(log, {"trading_event": "ORDER"})


# ─────────────────────────────────────────────
# CLOB client (lazy init, only when live)
# ─────────────────────────────────────────────
_clob_client = None
_clob_client_lock = asyncio.Lock()

# Backoff for failed client construction. AsyncSecureClient.create() performs
# network I/O (credential derivation against POST /auth/api-key), so when the
# CLOB is unhealthy it fails by *timeout* — ~10s per attempt, not instantly.
# Without this gate every caller re-ran the full handshake and paid that 10s
# again; since reconcile_positions() is awaited from the main loop, a sustained
# CLOB outage stalled the loop rather than degrading gracefully. Observed
# 2026-08-19: the CLOB accepted the HTTP/2 handshake, ACKed SETTINGS, then never
# sent response headers for the signed POST — client-side there is nothing to
# fix, so the only sane response is to stop hammering it.
_CLOB_CLIENT_RETRY_COOLDOWN = 60.0
_clob_client_last_failure = 0.0


def _describe_exc(exc: BaseException) -> str:
    """
    Render an exception with its type and cause chain.

    The polymarket client raises `TransportError(str(error) or "Request failed")`,
    so a timeout — whose str() is empty — collapses to the bare literal
    "Request failed" with no type, no cause and no URL. Logging just `{exc}`
    therefore made a CLOB read-timeout indistinguishable from any other
    transport fault; this keeps the underlying httpx/httpcore type visible.
    """
    parts = [f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__]
    cause = exc.__cause__
    depth = 0
    while cause is not None and depth < 3:
        label = type(cause).__name__
        parts.append(f"{label}: {cause}" if str(cause) else label)
        cause = cause.__cause__
        depth += 1
    return " <- ".join(parts)


async def _get_clob_client():
    """
    Lazily build the shared CLOB client.

    Raises RuntimeError while inside the post-failure cooldown so callers get a
    cheap, immediate error instead of each re-paying the ~10s handshake timeout.
    """
    global _clob_client, _clob_client_last_failure
    if _clob_client is None:
        async with _clob_client_lock:
            if _clob_client is None:  # re-check: another coroutine may have won the race
                since_failure = time.time() - _clob_client_last_failure
                if since_failure < _CLOB_CLIENT_RETRY_COOLDOWN:
                    raise RuntimeError(
                        f"CLOB客户端初始化冷却中，还需"
                        f"{_CLOB_CLIENT_RETRY_COOLDOWN - since_failure:.0f}s"
                    )
                from polymarket import AsyncSecureClient
                try:
                    _clob_client = await AsyncSecureClient.create(
                        private_key=PRIVATE_KEY,
                        wallet=FUNDER_ADDRESS or None,
                    )
                except BaseException as exc:
                    _clob_client_last_failure = time.time()
                    log.warning(
                        f"[实盘] CLOB客户端初始化失败，{_CLOB_CLIENT_RETRY_COOLDOWN:.0f}s内不再重试: "
                        f"{_describe_exc(exc)}"
                    )
                    raise
                _clob_client_last_failure = 0.0
    return _clob_client


async def get_wallet_balance_usdc() -> Optional[float]:
    """
    Fallback balance source via CLOB's /balance-allowance endpoint. Only used
    when get_funder_onchain_balance_usdc() can't run (no FUNDER_ADDRESS / RPC
    failure). Confirmed working correctly against polymarket-client (returns
    the real pUSD balance/allowances) — py-clob-client-v2's version of this
    same call was unusable due to its L1-auth-binding bug (see module docstring).
    """
    try:
        client = await _get_clob_client()
        resp = await client.get_balance_allowance(asset_type="COLLATERAL")
        return resp.balance / 1_000_000 if resp.balance is not None else None  # USDC = 6 decimals
    except Exception as exc:
        log.warning(f"[实盘] 查询钱包USDC余额失败: {_describe_exc(exc)}")
        return None


def _encode_balance_of_call(address: str) -> str:
    """ABI-encodes an ERC20 balanceOf(address) call for eth_call."""
    selector = "70a08231"
    padded = address.lower().removeprefix("0x").rjust(64, "0")
    return "0x" + selector + padded


async def _fetch_funder_onchain_balance(session: aiohttp.ClientSession) -> Optional[float]:
    if not FUNDER_ADDRESS:
        return None
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_call",
        "params": [
            {"to": PUSD_CONTRACT_ADDRESS, "data": _encode_balance_of_call(FUNDER_ADDRESS)},
            "latest",
        ],
    }
    try:
        async with session.post(
            POLYGON_RPC_URL, json=payload, timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            resp.raise_for_status()
            body = await resp.json()
        result = body.get("result")
        if not result or result == "0x":
            return None
        return int(result, 16) / 1_000_000  # USDC = 6 decimals
    except Exception as exc:
        log.warning(f"[实盘] 链上查询钱包USDC余额失败: {_describe_exc(exc)}")
        return None


async def get_funder_onchain_balance_usdc(session: Optional[aiohttp.ClientSession] = None) -> Optional[float]:
    """
    Live mode's real balance: FUNDER_ADDRESS's actual pUSD balance (Polymarket's
    collateral token since the April 2026 CLOB V2 upgrade), read directly
    on-chain via a Polygon RPC eth_call — this is what polymarket.com's UI
    shows, and unlike get_wallet_balance_usdc() it doesn't depend on the CLOB
    backend correctly deriving the funder from the signer.
    Used both for the dashboard (main loop passes its long-lived `session`)
    and as the pre-trade sufficient-funds gate in _live_execute() (no session
    to hand in there, so one is created just for this call).
    Paper mode has its own DB-backed balance instead (execution.risk.RiskState.balance).
    """
    if session is not None:
        return await _fetch_funder_onchain_balance(session)
    from feeds.polymarket_clob import create_session
    async with create_session() as owned_session:
        return await _fetch_funder_onchain_balance(owned_session)


# ─────────────────────────────────────────────
# Paper trading
# ─────────────────────────────────────────────

async def _paper_execute(decision: TradeDecision) -> bool:
    """Simulate a fill and record a paper position."""
    if not await _refresh_entry(decision):
        return False
    state = get_state()
    actual_size = decision.shares * (decision.entry_price + decision.fee_per_share)
    ok, reason = state.can_trade(actual_size)
    if not ok:
        trade_log.warning(f"[模拟] 风控拦截: {reason}")
        return False

    simulated_fill_price = decision.entry_price + decision.fee_per_share
    shares = decision.shares

    order_id = f"PAPER-{uuid.uuid4().hex[:8]}"
    pos = OpenPosition(
        market_id=decision.market_id,
        token_id=decision.token_id,
        side=decision.side,
        entry_price=simulated_fill_price,
        shares=shares,
        opened_at=time.time(),
        order_id=order_id,
        market_end_ts=decision.market_end_ts,
        usd_size=actual_size,
    )
    from execution import audit
    audit.record(decision.decision_id, decision.market_id, "entry_fill", position=pos)
    db.open_with_balance(pos, 'paper', actual_size)
    state.record_open(pos)
    log_trade({
        "mode": "paper",
        "order_id": order_id,
        "market_id": decision.market_id,
        "side": decision.side,
        "token_id": decision.token_id,
        "entry_price": simulated_fill_price,
        "shares": shares,
        "usd_size": actual_size,
        "net_edge": decision.net_edge,
        "valuation": decision.valuation_details,
        "timestamp": time.time(),
    })
    log_position_open(
        order_id=order_id,
        market_id=decision.market_id,
        side=decision.side,
        entry_price=simulated_fill_price,
        shares=shares,
        mode="模拟",
        net_edge=decision.net_edge,
    )
    return True


# ─────────────────────────────────────────────
# Live trading
# ─────────────────────────────────────────────

async def _live_execute(decision: TradeDecision) -> bool:
    """Place a real limit order on Polymarket CLOB."""
    if not EDGE_FEES_CONFIGURED:
        trade_log.warning("实盘入场需要显式配置 FEE_PER_SHARE 每股手续费上界")
        return False
    # negRisk markets use a different exchange contract; this bot's live path
    # has never been exercised against one, so refuse rather than assume it
    # works. BTC 5-min Up/Down markets are plain binary markets and should
    # always read neg_risk=False — this is a safety net, not expected to fire.
    if decision.neg_risk:
        trade_log.warning(
            f"[实盘] 跳过: 市场为 negRisk 合约(neg_risk=True)，实盘下单尚未针对此类型验证 "
            f"token={decision.token_id[:12]}…"
        )
        return False

    state = get_state()
    # trade_size_usd=0 here deliberately skips can_trade()'s internal balance
    # check — that check compares against state.balance, which is the paper-
    # mode simulated ledger and has no meaning in live mode. Concurrent-
    # position and daily-loss gates still apply below.
    ok, reason = state.can_trade(0)
    if not ok:
        trade_log.warning(f"[实盘] 风控拦截: {reason}")
        return False

    actual_size = decision.trade_size_usd
    real_balance = await get_funder_onchain_balance_usdc()
    if real_balance is None:
        real_balance = await get_wallet_balance_usdc()
    if real_balance is None:
        trade_log.warning("[实盘] 无法查询钱包USDC余额，为安全起见跳过本次下单")
        return False
    if real_balance < actual_size:
        trade_log.warning(f"[实盘] 钱包USDC余额不足: 现有{real_balance:.2f} < 需要{actual_size:.2f}")
        return False

    client = await _get_clob_client()
    if not await _refresh_entry(decision, cash=real_balance):
        return False
    ok, reason = state.can_trade(0)
    if not ok or state.position_for_market(decision.market_id):
        return False
    limit_price = decision.limit_price

    shares = decision.shares

    min_size = decision.min_order_size or 0.0
    if min_size > 0 and shares < min_size:
        trade_log.warning(
            f"[实盘] 跳过: 下单量 {shares:.2f} 低于该市场最小下单量 {min_size:.2f}"
        )
        return False

    trade_log.info(
        f"[实盘] 提交买单 {decision.side} | "
        f"代币={decision.token_id[:12]}… | "
        f"限价={limit_price:.4f}(tick={decision.tick_size or '0.01'}) | "
        f"数量={shares:.2f} | ${actual_size:.2f}"
    )

    db.reserve_entry(decision.decision_id, decision.trade_size_usd, decision.market_id)
    try:
        response = await client.place_limit_order(
            token_id=decision.token_id,
            price=limit_price,
            size=shares,
            side="BUY",
        )
    except Exception as exc:
        trade_log.error(f"[实盘] 订单提交失败: {_describe_exc(exc)}")
        return False

    if not response.ok:
        db.release_entry(decision.decision_id)
        trade_log.warning(f"[实盘] 订单被拒绝: {response.code} — {response.message}")
        return False

    order_id = response.order_id
    db.reserve_entry(decision.decision_id, decision.trade_size_usd, decision.market_id, order_id)
    trade_log.info(f"[实盘] 订单已提交: {order_id}")

    # Poll for fill/partial-fill or timeout
    fill_price, filled_shares = await _wait_for_fill(client, order_id, limit_price, shares)
    if filled_shares <= 0:
        trade_log.warning(f"[实盘] 订单 {order_id} 在 {ORDER_FILL_TIMEOUT_SECONDS}s 内未成交 — 正在撤单")
        await client.cancel_order(order_id=order_id)
        final = await client.get_order(order_id=order_id)
        if str(final.status).lower() in ('unmatched', 'canceled', 'cancelled') and float(final.size_matched) == 0:
            db.release_entry(decision.decision_id)
        return False

    if filled_shares < shares - 1e-6:
        trade_log.warning(
            f"[实盘] 订单 {order_id} 仅部分成交: {filled_shares:.2f}/{shares:.2f} 份 — "
            f"撤销剩余未成交部分，按实际成交量建仓"
        )
        await client.cancel_order(order_id=order_id)

    # Cost basis reflects what actually filled, not the originally requested
    # size — a partial fill should not be booked/risk-tracked as a full position.
    fill_price += decision.fee_per_share
    actual_cost = filled_shares * fill_price
    pos = OpenPosition(
        market_id=decision.market_id,
        token_id=decision.token_id,
        side=decision.side,
        entry_price=fill_price,
        shares=filled_shares,
        opened_at=time.time(),
        order_id=order_id,
        market_end_ts=decision.market_end_ts,
        usd_size=actual_cost,
    )
    db.insert_open(pos, 'live', actual_cost)
    state.record_open(pos)
    final = await client.get_order(order_id=order_id)
    if (str(final.status).lower() in ('matched', 'unmatched', 'canceled', 'cancelled')
            and abs(float(final.size_matched) - filled_shares) <= 1e-8):
        db.release_entry(decision.decision_id)
    from execution import audit
    audit.record(decision.decision_id, decision.market_id, "entry_fill", position=pos)
    log_trade({
        "mode": "live",
        "order_id": order_id,
        "market_id": decision.market_id,
        "side": decision.side,
        "token_id": decision.token_id,
        "entry_price": fill_price,
        "shares": filled_shares,
        "usd_size": actual_cost,
        "net_edge": decision.net_edge,
        "valuation": decision.valuation_details,
        "timestamp": time.time(),
    })
    log_position_open(
        order_id=order_id,
        market_id=decision.market_id,
        side=decision.side,
        entry_price=fill_price,
        shares=filled_shares,
        mode="实盘",
        net_edge=decision.net_edge,
    )
    return True


async def _wait_for_fill(
    client, order_id: str, limit_price: float, requested_size: float
) -> tuple[Optional[float], float]:
    """
    Poll order status until filled, partially filled, dead, or timeout.

    Returns (fill_price, filled_size):
      - filled_size == 0            → nothing matched (fill_price is None)
      - 0 < filled_size < requested  → partial fill; caller cancels the rest
      - filled_size >= requested     → fully matched

    The CLOB's own status strings are lowercase ("matched"/"live"/"delayed"/
    "unmatched"/"cancelled") — this used to compare against "MATCHED" (upper-
    case), which never matched, so every live fill was silently treated as a
    timeout and the (possibly already-filled) order was cancelled afterwards.
    """
    deadline = time.time() + ORDER_FILL_TIMEOUT_SECONDS
    size_matched = 0.0
    fill_price = limit_price
    while time.time() < deadline:
        try:
            status = await client.get_order(order_id=order_id)
            status_val = str(status.status or "").lower()
            size_matched = float(status.size_matched or 0)
            fill_price = float(status.price or limit_price)
            if status_val == "matched" or size_matched >= requested_size - 1e-6:
                return fill_price, min(size_matched, requested_size)
            if status_val in ("unmatched", "cancelled", "canceled"):
                return (fill_price, size_matched) if size_matched > 0 else (None, 0.0)
        except Exception:
            pass
        await asyncio.sleep(1.0)
    # Timed out still "live" on the book — report whatever matched so far;
    # caller cancels the unfilled remainder.
    return (fill_price, size_matched) if size_matched > 0 else (None, 0.0)


# ─────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────

def _entry_valid(decision: TradeDecision) -> bool:
    now = time.time()
    values = (decision.limit_price, decision.entry_price, decision.shares,
              decision.fee_per_share, decision.fair_probability, decision.evaluated_at,
              decision.trade_size_usd, EDGE_TRADE_BUDGET_USD, FAIR_VALUE_MIN_EDGE)
    if not all(math.isfinite(value) for value in values):
        return False
    return (
        decision.should_trade and decision.side in ("YES", "NO")
        and not decision.neg_risk
        and 0 <= now - decision.evaluated_at <= EDGE_MAX_BOOK_AGE_SECONDS
        and EDGE_MIN_ENTRY_REMAINING < decision.market_end_ts - now <= 300
        and 0 < decision.entry_price <= decision.limit_price < 1
        and decision.shares > 0
        and decision.shares >= decision.min_order_size
        and decision.fee_per_share >= 0
        and 0 < decision.fair_probability < 1
        and FAIR_VALUE_MIN_EDGE > 0
        and decision.fair_probability - decision.limit_price - decision.fee_per_share
            >= FAIR_VALUE_MIN_EDGE - 1e-10
        and decision.shares * (decision.limit_price + decision.fee_per_share)
            <= min(decision.trade_size_usd, EDGE_TRADE_BUDGET_USD) + 1e-10
        and edge.tick_price(decision.limit_price, decision.tick_size) == decision.limit_price
    )


async def _refresh_entry(decision: TradeDecision, cash=None) -> bool:
    from feeds.polymarket_clob import create_session, fetch_order_book

    async with create_session() as session:
        book = await fetch_order_book(session, decision.token_id)
    now = time.time()
    if not EDGE_MIN_ENTRY_REMAINING < decision.market_end_ts - now <= 300:
        return False
    valuation = fair_value.check(decision.market_end_ts, decision.side, 0.0,
                                 now=now, require_tradable=True, market_id=decision.market_id)
    if not valuation.passed:
        trade_log.info("取消入场 %s: %s", decision.market_id[:12], valuation.reason)
        return False
    from execution import sizing, audit
    budget, fair, risk = sizing.budget(valuation.details["p_up"], decision.side,
                                      decision.market_end_ts-now,
                                      (book.best_ask + FEE_PER_SHARE) if book and book.best_ask else 1.0, cash)
    budget = min(budget, decision.trade_size_usd)
    quote = edge.buy_quote(book, fair, budget, now) if fair is not None and budget > 0 else None
    audit.record(decision.decision_id, decision.market_id, "entry_refresh", valuation=valuation.details,
                 risk=risk, budget=budget, book=audit.book_data(book), quote=quote)
    if quote is None:
        trade_log.info("取消入场 %s: 最新盘口不满足净 edge 或成交约束", decision.market_id[:12])
        return False
    decision.entry_price = quote.average
    decision.limit_price = quote.limit
    decision.shares = quote.shares
    decision.tick_size = book.tick_size
    decision.min_order_size = book.min_order_size or 0.0
    decision.neg_risk = bool(book.neg_risk)
    decision.trade_size_usd = budget
    decision.fee_per_share = FEE_PER_SHARE
    decision.fair_probability = fair
    decision.evaluated_at = now
    decision.net_edge = fair - quote.average - FEE_PER_SHARE
    valuation.details.update({"edge": decision.net_edge, "average": quote.average,
                             "limit": quote.limit, "fee": FEE_PER_SHARE})
    decision.valuation_details = valuation.details
    valid = _entry_valid(decision)
    if valid:
        log.info(
            "下单前重估 %s %s | fair=%.4f VWAP=%.4f fee=%.4f edge=%+.4f limit=%.4f shares=%.2f",
            decision.market_id[:12], decision.side, fair, quote.average,
            FEE_PER_SHARE, decision.net_edge, quote.limit, quote.shares,
            extra={"trading_event": "EDGE"},
        )
    return valid


_entry_lock = asyncio.Lock()


async def execute(decision: TradeDecision) -> bool:
    """Execute a current, cost-bounded decision; never apply score-based sizing."""
    async with _entry_lock:
        if db._fetchone('SELECT 1 FROM entry_reservations LIMIT 1'):
            return False
        if not _entry_valid(decision) or get_state().position_for_market(decision.market_id):
            return False
        if PAPER_TRADING:
            return await _paper_execute(decision)
        return await _live_execute(decision)


# Live-mode exits in flight: pos.order_id -> {pos, sell_order_id, exit_reason,
# submitted_at}. A position stays in state.open_positions (i.e. still counted
# as real risk) until its SELL order is confirmed matched — closing it out
# the instant we submit the order would desync our book from the exchange
# the moment a sell fails to fill (illiquid market, price moved, etc.),
# leaving us thinking we're flat while still holding real shares.
_pending_exits: dict = {}
_position_lock = asyncio.Lock()


def restore_pending_exits(state):
    _pending_exits.clear()
    _pending_exits.update(db.load_pending_exits())


def _commit_exit(state, pos, fill_id, shares, price, fee, reason, sell_order_id=None):
    result = db.apply_exit_fill(pos.order_id, fill_id, shares, price, fee,
                                reason, sell_order_id)
    if result is None:
        return None
    pnl = state.record_exit(pos.order_id, shares, result['net_price'])
    trade_log.info('%s %s | 本次=%.2f股 已实现=%+.4f 剩余=%.2f股 剩余成本=%.4f 累计盈亏=%+.4f',
                   '平仓完成' if result['closed'] else '部分退出', pos.order_id,
                   shares, pnl, pos.shares, pos.usd_size, pos.realized_pnl)
    return pnl


def _finish_pending(key):
    db.delete_pending_exit(key)
    _pending_exits.pop(key, None)


async def _submit_exit(state, pos, exit_reason: str, best_bid: float, decision_id="", shares=None) -> None:
    """Submit a SELL order for a live position that hit an exit trigger and
    track it in _pending_exits until the fill is confirmed by _poll_pending_exits."""
    if pos.order_id in _pending_exits:
        return
    shares = pos.shares if shares is None else shares
    if not 0 < shares <= pos.shares:
        raise ValueError('卖单数量无效')
    info = dict(sell_order_id=None, exit_reason=exit_reason, submitted_at=time.time(),
                fee_per_share=FEE_PER_SHARE, limit_price=best_bid,
                decision_id=decision_id, requested_shares=shares)
    db.save_pending_exit(pos.order_id, info)
    _pending_exits[pos.order_id] = info
    try:
        client = await _get_clob_client()
        response = await client.place_market_order(
            token_id=pos.token_id,
            min_price=best_bid,
            shares=shares,
            side="SELL",
            order_type="FOK",
        )
        if response.ok:
            info['sell_order_id'] = response.order_id
            db.save_pending_exit(pos.order_id, info)
        else:
            _finish_pending(pos.order_id)
        from execution import audit
        if decision_id:
            audit.record(decision_id, pos.market_id, "live_exit_response", order_id=pos.order_id,
                         sell_order_id=response.order_id if response.ok else None, accepted=response.ok)
        if not response.ok:
            trade_log.warning(f"[实盘] {exit_reason} 卖单被拒绝 {pos.order_id}: {response.code} — {response.message}")
            return
        sell_order_id = response.order_id
        trade_log.info(f"[实盘] {exit_reason} 卖单已提交 {pos.order_id} -> {sell_order_id} @ {best_bid:.3f}")
    except Exception as exc:
        trade_log.warning(f"[实盘] {exit_reason} 卖出结果待核实，冻结重试 {pos.order_id}: {_describe_exc(exc)}")


async def _poll_pending_exits(state) -> None:
    """Book confirmed trade IDs once; cancellation never erases unmatched accounting."""
    if not _pending_exits:
        return
    client = await _get_clob_client()
    for key, info in list(_pending_exits.items()):
        pos = next((item for item in state.open_positions if item.order_id == key), None)
        if pos is None:
            _finish_pending(key)
            continue
        sell_order_id = info["sell_order_id"]
        if not sell_order_id:
            trade_log.error('卖单提交结果未知，需交易所对账后解除冻结: %s', key)
            continue
        exit_reason = info["exit_reason"]
        try:
            status = await client.get_order(order_id=sell_order_id)
            status_val = str(status.status or "").lower()
            size_matched = float(status.size_matched or 0)
            if not math.isfinite(size_matched) or not 0 <= size_matched <= info['requested_shares'] + 1e-8:
                raise ValueError('交易所成交数量超出提交数量，保留对账状态')
            # OpenOrder.price is the limit, not the execution VWAP.
            async for trade in client.list_account_trades(token_id=pos.token_id,
                                                         after=str(int(info['submitted_at'])-60)):
                if trade.taker_order_id != sell_order_id or str(trade.status).upper() != 'CONFIRMED':
                    continue
                quantity, price = float(trade.size), float(trade.price)
                _commit_exit(state, pos, f'live:{sell_order_id}:{trade.id}', quantity,
                             price, quantity * info['fee_per_share'], exit_reason, sell_order_id)
        except Exception as exc:
            trade_log.warning(f"[实盘] 查询卖单状态失败 {sell_order_id}: {_describe_exc(exc)}")
            continue

        accounted = db._fetchone('SELECT COALESCE(SUM(shares),0) FROM position_fills '
                                 'WHERE sell_order_id=?', (sell_order_id,))[0]
        terminal = status_val in ('matched', 'unmatched', 'cancelled', 'canceled')
        if terminal and abs(accounted - size_matched) <= 1e-8:
            _finish_pending(key)
        elif time.time() - info["submitted_at"] > ORDER_FILL_TIMEOUT_SECONDS * 3:
            trade_log.warning(f"[实盘] 卖单 {sell_order_id} 长时间未确认，撤单后继续核实最终成交")
            await client.cancel_order(order_id=sell_order_id)


async def check_early_exits(session) -> None:
    async with _position_lock:
        await _check_early_exits(session)


async def _check_early_exits(session) -> None:
    """Hold to settlement unless executable net sale value is better, or risk requires exit."""
    from feeds.polymarket_clob import fetch_order_book

    state = get_state()
    if not PAPER_TRADING:
        try:
            if state.open_positions:
                await _get_clob_client()
            await _poll_pending_exits(state)
        except Exception as exc:
            log.warning("卖单管理暂不可用，保留仓位: %s", _describe_exc(exc))
            return
    state._refresh_day()
    risk_exit = state.daily_pnl <= -MAX_DAILY_LOSS_USD
    for pos in list(state.open_positions):
        if pos.order_id in _pending_exits or pos.market_end_ts <= time.time():
            continue
        book = await fetch_order_book(session, pos.token_id)
        now = time.time()
        from execution import audit
        decision_id = audit.new_id()
        quote = edge.exit_quote(pos, book, now, risk_exit=risk_exit, decision_id=decision_id)
        exit_reason = ("RISK_EXIT" if risk_exit else "VALUE_EXIT") if quote else None
        await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: db.insert_book_snapshot(
                pos.order_id, pos.side, pos.entry_price,
                book.best_bid if book else None, book.best_ask if book else None,
                book.spread if book else None, int(pos.market_end_ts - now),
                exit_reason, now,
            ),
        )
        if (quote is None or not edge.fresh_book(book, time.time())
                or pos.market_end_ts <= time.time()):
            continue
        if PAPER_TRADING:
            exit_price = quote.average - FEE_PER_SHARE
            audit.record(decision_id, pos.market_id, "paper_exit_fill", order_id=pos.order_id,
                         shares=quote.shares, exit_price=exit_price)
            pnl = _commit_exit(state, pos, f'paper:{decision_id}', quote.shares,
                               quote.average, quote.shares * FEE_PER_SHARE, exit_reason)
            if pos.shares <= 1e-8:
                log_position_close(
                    order_id=pos.order_id, market_id=pos.market_id, side=pos.side,
                    entry_price=pos.entry_price, exit_price=exit_price, shares=quote.shares,
                    pnl=pnl if pnl is not None else 0.0,
                    result=f"{'WIN' if pos.realized_pnl > 0 else 'LOSS'}({exit_reason})",
                    mode="模拟",
                )
        else:
            audit.record(decision_id, pos.market_id, "live_exit_submit", order_id=pos.order_id,
                         shares=quote.shares, limit=quote.limit)
            await _submit_exit(state, pos, exit_reason, quote.limit, decision_id, quote.shares)


async def reconcile_positions(session: aiohttp.ClientSession) -> None:
    """
    Compare our internal open-position book (DB + RiskState) against actual
    on-chain holdings via Polymarket's public Data API. Nothing else in this
    bot catches desync: a partial fill, a sell that _pending_exits thinks is
    still live but actually got cancelled by Polymarket, or a crash between
    order submission and DB write would otherwise go unnoticed indefinitely.
    Live mode only — paper mode has no on-chain positions to compare against.
    """
    if PAPER_TRADING:
        return

    try:
        client = await _get_clob_client()
        # client.wallet is the funder/proxy address that actually holds the
        # on-chain positions — client.signer (the EOA) does not.
        wallet = client.wallet
    except Exception as exc:
        log.warning(f"[对账] 无法获取钱包地址: {_describe_exc(exc)}")
        return

    # Data API v1 (/positions) was retired (HTTP 410). v2 returns
    # {"data": [...], "pagination": {...}}; rows carry token_id / current_size,
    # paging is cursor-only (the cursor needs the same `user` re-sent), and
    # status defaults to OPEN, which also includes settled-but-unredeemed
    # winners that still hold tokens.
    onchain_rows: list = []
    cursor = None
    try:
        for _ in range(10):
            params = {"user": wallet, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            async with session.get(
                "https://data-api.polymarket.com/v2/positions",
                params=params,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                resp.raise_for_status()
                body = await resp.json()
            rows = body.get("data") if isinstance(body, dict) else None
            onchain_rows.extend(rows if isinstance(rows, list) else [])
            cursor = ((body.get("pagination") or {}).get("next_cursor")
                      if isinstance(body, dict) else None)
            if not cursor:
                break
    except Exception as exc:
        log.warning(f"[对账] 查询链上持仓失败: {exc}")
        return

    onchain_by_token: dict[str, float] = {}
    for p in onchain_rows:
        token = p.get("token_id")
        if not token:
            continue
        try:
            size = float(p.get("current_size", 0) or 0)
        except (TypeError, ValueError):
            size = 0.0
        if size > 1e-6:
            onchain_by_token[token] = onchain_by_token.get(token, 0.0) + size

    state = get_state()
    tracked_by_token = {pos.token_id: pos for pos in state.open_positions}

    mismatches = 0
    for token, onchain_size in onchain_by_token.items():
        tracked = tracked_by_token.get(token)
        if tracked is None:
            mismatches += 1
            log.warning(
                f"[对账] 发现未跟踪的链上持仓: token={token[:12]}… "
                f"size={onchain_size:.2f} — 本地DB/state中无对应记录"
            )
        elif abs(tracked.shares - onchain_size) > 0.5:
            mismatches += 1
            log.warning(
                f"[对账] 持仓数量不一致 {tracked.order_id}: "
                f"本地记录={tracked.shares:.2f} 链上实际={onchain_size:.2f}"
            )

    for token, pos in tracked_by_token.items():
        if token not in onchain_by_token:
            mismatches += 1
            log.warning(
                f"[对账] 本地记录持仓 {pos.order_id} (token={token[:12]}…) "
                f"但链上未查到对应余额 — 可能已平仓但本地未同步，或订单从未真正成交"
            )

    if mismatches == 0 and (onchain_by_token or tracked_by_token):
        log.info(f"[对账] 本地持仓与链上一致 ({len(tracked_by_token)} 个仓位)")


# Paper settlement: last Gamma outcome query per order_id, to poll at most
# every _OUTCOME_POLL_INTERVAL s while waiting for Polymarket to resolve.
_outcome_last_poll: dict[str, float] = {}
_OUTCOME_POLL_INTERVAL = 10.0


async def resolve_expired_positions(session: Optional[aiohttp.ClientSession] = None) -> None:
    async with _position_lock:
        await _resolve_expired_positions(session)


async def _resolve_expired_positions(session: Optional[aiohttp.ClientSession] = None) -> None:
    """Record settlement only from an authoritative resolved market outcome."""
    from feeds.polymarket_clob import fetch_market_outcome

    if session is None:
        return
    state = get_state()
    now = time.time()
    for pos in list(state.open_positions):
        if (pos.market_end_ts <= 0 or now < pos.market_end_ts + 5
                or pos.order_id in _pending_exits):
            continue
        last = _outcome_last_poll.get(pos.order_id, 0.0)
        if now - last < _OUTCOME_POLL_INTERVAL:
            continue
        _outcome_last_poll[pos.order_id] = now
        outcome = await fetch_market_outcome(session, int(pos.market_end_ts - 300))
        if outcome not in ("UP", "DOWN"):
            continue
        exit_price = 1.0 if (pos.side == "YES") == (outcome == "UP") else 0.0
        shares = pos.shares
        pnl = _commit_exit(state, pos, f'settle:{pos.order_id}', shares, exit_price, 0, 'SETTLE')
        _outcome_last_poll.pop(pos.order_id, None)
        log_position_close(
            order_id=pos.order_id, market_id=pos.market_id, side=pos.side,
            entry_price=pos.entry_price, exit_price=exit_price, shares=shares,
            pnl=pnl if pnl is not None else 0.0, result=f"{outcome}(SETTLE)",
            mode="模拟" if PAPER_TRADING else "实盘",
        )
