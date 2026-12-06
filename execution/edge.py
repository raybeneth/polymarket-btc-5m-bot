"""Executable, fee-adjusted quotes for settlement-value trading."""
import math
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
from typing import Optional

from config import (
    EDGE_MAX_BOOK_AGE_SECONDS, EDGE_MIN_ENTRY_REMAINING,
    EDGE_TRADE_BUDGET_USD, EDGE_EXIT_MARGIN, FAIR_VALUE_MIN_EDGE,
    FEE_PER_SHARE, SPREAD_MAX_ALLOWED, PAPER_TRADING, TradeDecision,
    EDGE_EXIT_CONFIRM_BOOKS, EDGE_EXIT_CONFIRM_SECONDS,
    EDGE_FAST_STOP_WINDOW, EDGE_FAST_STOP_THRESHOLD, EDGE_Z_REVERSAL_THRESHOLD,
    EDGE_FORCE_CLOSE_BEFORE_EXPIRY, EDGE_DYNAMIC_EXIT_THRESHOLD, EDGE_MIN_HOLD_SECONDS,
)
from filters import fair_value
from execution import sizing, audit
from execution.confirmation import Confirmation


_exit_confirmations = {}


@dataclass(frozen=True)
class Quote:
    shares: float
    average: float
    limit: float


def tick_price(price: float, tick_size, *, up: bool = False) -> float:
    try:
        tick = Decimal(str(tick_size))
        if not tick.is_finite() or not 0 < tick < 1:
            return 0.0
        units = (Decimal(str(price)) / tick).to_integral_value(
            rounding=ROUND_CEILING if up else ROUND_FLOOR)
        return float(units * tick)
    except (ValueError, ArithmeticError):
        return 0.0


def fresh_book(book, now: float) -> bool:
    return book is not None and 0 <= now - book.fetched_at <= EDGE_MAX_BOOK_AGE_SECONDS


def sweep(levels, shares: float, limit: float, *, buy: bool) -> Optional[Quote]:
    if not math.isfinite(shares) or shares <= 0:
        return None
    remaining, cost = shares, 0.0
    for level in sorted(levels, key=lambda level: level.price, reverse=not buy):
        if not (math.isfinite(level.price) and math.isfinite(level.size)
                and 0 < level.price < 1 and level.size > 0):
            continue
        if (buy and level.price > limit) or (not buy and level.price < limit):
            continue
        taken = min(remaining, level.size)
        cost += taken * level.price
        remaining -= taken
        if remaining <= 1e-8:
            return Quote(shares, cost / shares, limit)
    return None


def buy_quote(book, fair: float, budget: float, now: float,
              checks: Optional[list] = None) -> Optional[Quote]:
    def report(code, message):
        if checks is not None:
            checks.append((code, message))

    if not fresh_book(book, now) or book.neg_risk:
        report("book", "盘口缺失、超过3秒未更新或市场类型不支持")
        return None
    if not all(math.isfinite(value) for value in (fair, budget, FEE_PER_SHARE, FAIR_VALUE_MIN_EDGE)):
        report("parameters", "概率或预算/费用/edge参数不是有限值")
        return None
    if not 0 < fair < 1 or budget <= 0 or FEE_PER_SHARE < 0 or FAIR_VALUE_MIN_EDGE <= 0:
        report("parameters", "概率或预算/费用/edge参数范围无效")
        return None
    if book.spread is None or not 0 <= book.spread <= SPREAD_MAX_ALLOWED:
        report("spread", f"买卖价差不合格: spread={book.spread} 上限={SPREAD_MAX_ALLOWED:.4f}")
        return None
    limit = tick_price(fair - FEE_PER_SHARE - FAIR_VALUE_MIN_EDGE, book.tick_size)
    if not 0 < limit < 1:
        report("limit", "净edge不足以形成合法限价，或tick无效")
        return None
    shares = math.floor(budget / (limit + FEE_PER_SHARE) * 100) / 100
    if shares < (book.min_order_size or 0):
        report("size", f"预算不足以满足最小数量: 目标={shares:.2f} 最小={book.min_order_size}")
        return None
    quote = sweep(book.asks, shares, limit, buy=True)
    if quote is None:
        report("edge_depth", f"限价内深度不足或净edge不够: fair={fair:.4f} ask={book.best_ask} "
               f"费用={FEE_PER_SHARE:.4f} 限价={limit:.4f} 目标={shares:.2f}股 最低edge={FAIR_VALUE_MIN_EDGE:.4f}")
    else:
        report("passed", f"通过 fair={fair:.4f} VWAP={quote.average:.4f} "
               f"净edge={fair - quote.average - FEE_PER_SHARE:+.4f} 数量={shares:.2f}")
    return quote


def entry_decision(market, yes_book, no_book, checks: Optional[list] = None, cash=None) -> Optional[TradeDecision]:
    now = time.time()
    remaining_seconds = market.end_timestamp - now
    if not EDGE_MIN_ENTRY_REMAINING < remaining_seconds <= 300:
        if checks is not None:
            checks.append(("time", f"剩余时间={remaining_seconds:.0f}s，不满足 >{EDGE_MIN_ENTRY_REMAINING:.0f}s 且≤300s"))
        return None

    # 新增：额外检查是否过于接近到期（防止临期入场）
    if remaining_seconds < EDGE_FORCE_CLOSE_BEFORE_EXPIRY:
        if checks is not None:
            checks.append(("near_expiry", f"距离到期仅{remaining_seconds:.0f}s，小于强制平仓阈值{EDGE_FORCE_CLOSE_BEFORE_EXPIRY:.0f}s，禁止入场"))
        return None
    valuation = fair_value.check(market.end_timestamp, "YES", 0.0, now=now,
                                 require_tradable=True, market_id=market.market_id)
    if not valuation.passed:
        audit.record(audit.new_id(), market.market_id, "entry_blocked", reason=valuation.reason)
        if checks is not None:
            checks.append(("valuation", valuation.reason))
        return None
    probability = valuation.details["p_up"]
    if checks is not None:
        checks.append(("probability", f"模型结算概率：上涨(YES)={probability:.2%}，下跌(NO)={1 - probability:.2%}"))
    candidates = []
    decision_id = audit.new_id()
    for side, book, fair in (("YES", yes_book, probability), ("NO", no_book, 1 - probability)):
        side_checks = [] if checks is not None else None
        cost = (book.best_ask + FEE_PER_SHARE) if book and book.best_ask else 1.0
        budget, sized_fair, risk = sizing.budget(probability, side, market.end_timestamp-now, cost, cash)
        if side_checks is not None and budget <= 0:
            side_checks.append(('risk', risk.get('reason', '剩余风险额度不足')))
        quote = buy_quote(book, sized_fair, budget, now, side_checks) if sized_fair is not None and budget > 0 else None
        audit.record(decision_id, market.market_id, "entry_evaluation", side=side,
                     valuation=valuation.details, risk=risk, budget=budget,
                     book=audit.book_data(book), quote=quote, checks=side_checks)
        if sized_fair is not None:
            fair = sized_fair
        if checks is not None:
            checks.extend((f"{side}:{code}", f"{side} {message}") for code, message in side_checks)
        if quote is None:
            continue
        net_edge = fair - quote.average - FEE_PER_SHARE
        details = {**valuation.details, "fair": fair, "edge": net_edge,
                   "average": quote.average, "limit": quote.limit, "fee": FEE_PER_SHARE}
        candidates.append(TradeDecision(
            should_trade=True, side=side, market_id=market.market_id,
            token_id=book.token_id, entry_price=quote.average, net_edge=net_edge,
            valuation_details=details, market_end_ts=market.end_timestamp,
            trade_size_usd=budget, tick_size=book.tick_size,
            min_order_size=book.min_order_size or 0.0, neg_risk=bool(book.neg_risk),
            limit_price=quote.limit, shares=quote.shares, fee_per_share=FEE_PER_SHARE,
            evaluated_at=now, fair_probability=fair, decision_id=decision_id,
        ))
    return max(candidates, key=lambda candidate: candidate.net_edge,
               default=None)


def exit_quote(pos, book, now: float, *, risk_exit: bool = False, decision_id=None) -> Optional[Quote]:
    details = {"reason": "盘口、时间或参数无效"}

    # 新增：强制平仓检查（临期市场）
    force_close, force_reason = should_force_close(pos, now)
    if force_close:
        details["reason"] = force_reason
        details["force_close"] = True
        quote = _exit_quote(pos, book, now, risk_exit=True, details=details)
        audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                     order_id=pos.order_id, position=pos, evaluated_at=now,
                     book=audit.book_data(book), risk_exit=True, force_close=True,
                     fee=FEE_PER_SHARE, margin=EDGE_EXIT_MARGIN, quote=quote, **details)
        return quote

    # 获取当前估值（用于快速止损和动态退出判断）
    valuation = None
    if pos.market_end_ts > now:
        valuation = fair_value.check(pos.market_end_ts, pos.side, 0.0,
                                     now=now, require_tradable=True, market_id=pos.market_id)
        if valuation and valuation.passed:
            details["valuation"] = valuation.details

    # 新增：快速止损检查
    fast_stop, fast_reason = should_fast_stop(pos, valuation.details if valuation and valuation.passed else {}, now)
    if fast_stop:
        details["reason"] = fast_reason
        details["fast_stop"] = True
        quote = _exit_quote(pos, book, now, risk_exit=True, details=details)
        audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                     order_id=pos.order_id, position=pos, evaluated_at=now,
                     book=audit.book_data(book), risk_exit=True, fast_stop=True,
                     fee=FEE_PER_SHARE, margin=EDGE_EXIT_MARGIN, quote=quote, **details)
        return quote

    # 新增：动态退出检查（edge接近0立即退出，不等待确认）
    dynamic_exit, dynamic_reason = should_dynamic_exit(pos, valuation.details if valuation and valuation.passed else {}, now)
    if dynamic_exit:
        details["reason"] = dynamic_reason
        details["dynamic_exit"] = True
        quote = _exit_quote(pos, book, now, risk_exit=False, details=details)
        audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                     order_id=pos.order_id, position=pos, evaluated_at=now,
                     book=audit.book_data(book), risk_exit=False, dynamic_exit=True,
                     fee=FEE_PER_SHARE, margin=EDGE_EXIT_MARGIN, quote=quote, **details)
        return quote

    # 新增：最短持仓时间保护（避免过早退出潜在盈利仓位）
    time_held = now - pos.opened_at
    if time_held < EDGE_MIN_HOLD_SECONDS and not risk_exit:
        details["reason"] = f"持仓时间{time_held:.1f}秒不足最短持仓{EDGE_MIN_HOLD_SECONDS:.0f}秒"
        details["min_hold_pending"] = True
        audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                     order_id=pos.order_id, position=pos, evaluated_at=now,
                     book=audit.book_data(book), risk_exit=risk_exit,
                     fee=FEE_PER_SHARE, margin=EDGE_EXIT_MARGIN, quote=None, **details)
        return None

    # 原有退出逻辑（带确认机制）
    quote = _exit_quote(pos, book, now, risk_exit=risk_exit, details=details)
    for key, (_, tracker) in list(_exit_confirmations.items()):
        if now-tracker.previous > 5:
            _exit_confirmations.pop(key, None)
    if quote is None or risk_exit:
        _exit_confirmations.pop(pos.order_id, None)
    elif EDGE_EXIT_CONFIRM_BOOKS != 1 or EDGE_EXIT_CONFIRM_SECONDS != 0:
        valid = (EDGE_EXIT_CONFIRM_BOOKS >= 1 and math.isfinite(EDGE_EXIT_CONFIRM_SECONDS)
                 and EDGE_EXIT_CONFIRM_SECONDS >= 0)
        signature = (pos.market_id, pos.opened_at, pos.shares)
        previous_signature, tracker = _exit_confirmations.get(pos.order_id, (None, Confirmation()))
        if previous_signature != signature:
            tracker = Confirmation()
        confirmed = valid and tracker.observe(now, book.fetched_at,
                                              EDGE_EXIT_CONFIRM_BOOKS, EDGE_EXIT_CONFIRM_SECONDS)
        _exit_confirmations[pos.order_id] = (signature, tracker)
        details.update(confirmation_count=tracker.count, confirmation_required=EDGE_EXIT_CONFIRM_BOOKS,
                       confirmation_seconds=EDGE_EXIT_CONFIRM_SECONDS, confirmation_passed=confirmed)
        if not confirmed:
            details['reason'] = '等待连续可执行盘口确认' if valid else '退出确认参数无效'
            quote = None
    audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                 order_id=pos.order_id, position=pos, evaluated_at=now,
                 book=audit.book_data(book), risk_exit=risk_exit, fee=FEE_PER_SHARE,
                 margin=EDGE_EXIT_MARGIN, quote=quote, **details)
    return quote


def should_force_close(pos, now: float) -> tuple:
    """强制平仓检查：临近到期必须平仓"""
    time_to_expiry = pos.market_end_ts - now
    if time_to_expiry < EDGE_FORCE_CLOSE_BEFORE_EXPIRY:
        return True, f"临期强制平仓：距离到期仅{time_to_expiry:.0f}秒"
    return False, ""


def should_fast_stop(pos, valuation_details, now: float) -> tuple:
    """快速止损检查：入场后短时间内edge快速恶化或z值反转"""
    if not valuation_details:
        return False, ""

    time_since_entry = now - pos.opened_at

    # 检查1：入场后EDGE_FAST_STOP_WINDOW秒内，edge转负或低于阈值
    if time_since_entry <= EDGE_FAST_STOP_WINDOW:
        current_edge = valuation_details.get("edge_yes" if pos.side == "YES" else "edge_no", 0.0)
        if current_edge < EDGE_FAST_STOP_THRESHOLD:
            return True, f"快速止损：入场{time_since_entry:.1f}秒内edge={current_edge:.4f}低于阈值{EDGE_FAST_STOP_THRESHOLD:.4f}"

    # 检查2：Z值快速反转（需要从position的valuation_details获取入场时z值）
    entry_z = getattr(pos, 'entry_z', None)
    current_z = valuation_details.get("z", None)

    if entry_z is not None and current_z is not None and time_since_entry <= EDGE_FAST_STOP_WINDOW:
        z_reversal = abs(current_z - entry_z)
        # Z值从正转负或从负转正，且变化超过阈值
        if (entry_z * current_z < 0) and z_reversal > EDGE_Z_REVERSAL_THRESHOLD:
            return True, f"Z值反转止损：入场z={entry_z:.2f}，当前z={current_z:.2f}，反转幅度={z_reversal:.2f}σ"

    return False, ""


def should_dynamic_exit(pos, valuation_details, now: float) -> tuple:
    """动态退出检查：edge接近0或已转负，不等待确认立即退出"""
    if not valuation_details:
        return False, ""

    current_edge = valuation_details.get("edge_yes" if pos.side == "YES" else "edge_no", 0.0)

    # edge低于动态退出阈值，立即退出
    if current_edge < EDGE_DYNAMIC_EXIT_THRESHOLD:
        return True, f"动态退出：当前edge={current_edge:.4f}低于阈值{EDGE_DYNAMIC_EXIT_THRESHOLD:.4f}"

    return False, ""


def exit_quote(pos, book, now: float, *, risk_exit: bool = False, decision_id=None) -> Optional[Quote]:
    details = {"reason": "盘口、时间或参数无效"}
    quote = _exit_quote(pos, book, now, risk_exit=risk_exit, details=details)
    for key, (_, tracker) in list(_exit_confirmations.items()):
        if now-tracker.previous > 5:
            _exit_confirmations.pop(key, None)
    if quote is None or risk_exit:
        _exit_confirmations.pop(pos.order_id, None)
    elif EDGE_EXIT_CONFIRM_BOOKS != 1 or EDGE_EXIT_CONFIRM_SECONDS != 0:
        valid = (EDGE_EXIT_CONFIRM_BOOKS >= 1 and math.isfinite(EDGE_EXIT_CONFIRM_SECONDS)
                 and EDGE_EXIT_CONFIRM_SECONDS >= 0)
        signature = (pos.market_id, pos.opened_at, pos.shares)
        previous_signature, tracker = _exit_confirmations.get(pos.order_id, (None, Confirmation()))
        if previous_signature != signature:
            tracker = Confirmation()
        confirmed = valid and tracker.observe(now, book.fetched_at,
                                              EDGE_EXIT_CONFIRM_BOOKS, EDGE_EXIT_CONFIRM_SECONDS)
        _exit_confirmations[pos.order_id] = (signature, tracker)
        details.update(confirmation_count=tracker.count, confirmation_required=EDGE_EXIT_CONFIRM_BOOKS,
                       confirmation_seconds=EDGE_EXIT_CONFIRM_SECONDS, confirmation_passed=confirmed)
        if not confirmed:
            details['reason'] = '等待连续可执行盘口确认' if valid else '退出确认参数无效'
            quote = None
    audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                 order_id=pos.order_id, position=pos, evaluated_at=now,
                 book=audit.book_data(book), risk_exit=risk_exit, fee=FEE_PER_SHARE,
                 margin=EDGE_EXIT_MARGIN, quote=quote, **details)
    return quote


def _exit_quote(pos, book, now, *, risk_exit, details):
    if pos.market_end_ts <= now or not fresh_book(book, now) or not book.bids:
        return None
    if not math.isfinite(FEE_PER_SHARE) or FEE_PER_SHARE < 0:
        return None
    if risk_exit:
        limit = min(level.price for level in book.bids)
    else:
        valuation = fair_value.check(pos.market_end_ts, pos.side, 0.0,
                                     now=now, require_tradable=True, market_id=pos.market_id)
        details.update(valuation=valuation.details, reason=valuation.reason)
        if not valuation.passed or not math.isfinite(EDGE_EXIT_MARGIN) or EDGE_EXIT_MARGIN <= 0:
            return None
        limit = valuation.details["fair"] + FEE_PER_SHARE + EDGE_EXIT_MARGIN
    limit = tick_price(limit, book.tick_size, up=True)
    if not 0 < limit < 1:
        return None
    details.update(minimum_sell_price=limit, reason="价值/风控报价检查")
    available = sum(level.size for level in book.bids
                    if math.isfinite(level.size) and level.size > 0
                    and math.isfinite(level.price) and limit <= level.price < 1)
    shares = float(Decimal(str(min(pos.shares, available))).quantize(
        Decimal('0.01'), rounding=ROUND_FLOOR))
    if shares < max(book.min_order_size or 0, 0.01):
        details['reason'] = '可退出数量低于最小下单量'
        return None
    quote = sweep(book.bids, shares, limit, buy=False)
    details["reason"] = "满足退出条件" if quote else "最低卖价以上买盘深度不足"
    return quote
