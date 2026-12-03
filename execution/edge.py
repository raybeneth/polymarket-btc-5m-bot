"""Executable, fee-adjusted quotes for settlement-value trading."""
import math
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
from typing import Optional

from config import (
    EDGE_MAX_BOOK_AGE_SECONDS, EDGE_MIN_ENTRY_REMAINING,
    EDGE_TRADE_BUDGET_USD, EDGE_EXIT_MARGIN, FAIR_VALUE_MIN_EDGE,
    FEE_PER_SHARE, SPREAD_MAX_ALLOWED, TradeDecision,
)
from filters import fair_value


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


def buy_quote(book, fair: float, budget: float, now: float) -> Optional[Quote]:
    if not fresh_book(book, now) or book.neg_risk:
        return None
    if not all(math.isfinite(value) for value in (fair, budget, FEE_PER_SHARE, FAIR_VALUE_MIN_EDGE)):
        return None
    if not 0 < fair < 1 or budget <= 0 or FEE_PER_SHARE < 0 or FAIR_VALUE_MIN_EDGE <= 0:
        return None
    if book.spread is None or not 0 <= book.spread <= SPREAD_MAX_ALLOWED:
        return None
    limit = tick_price(fair - FEE_PER_SHARE - FAIR_VALUE_MIN_EDGE, book.tick_size)
    if not 0 < limit < 1:
        return None
    shares = math.floor(budget / (limit + FEE_PER_SHARE) * 100) / 100
    if shares < (book.min_order_size or 0):
        return None
    return sweep(book.asks, shares, limit, buy=True)


def entry_decision(market, yes_book, no_book) -> Optional[TradeDecision]:
    now = time.time()
    if not EDGE_MIN_ENTRY_REMAINING < market.end_timestamp - now <= 300:
        return None
    valuation = fair_value.check(market.end_timestamp, "YES", 0.0, now=now, require_tradable=True)
    if not valuation.passed:
        return None
    probability = valuation.details["p_up"]
    candidates = []
    for side, book, fair in (("YES", yes_book, probability), ("NO", no_book, 1 - probability)):
        quote = buy_quote(book, fair, EDGE_TRADE_BUDGET_USD, now)
        if quote is None:
            continue
        net_edge = fair - quote.average - FEE_PER_SHARE
        details = {**valuation.details, "fair": fair, "edge": net_edge,
                   "average": quote.average, "limit": quote.limit, "fee": FEE_PER_SHARE}
        candidates.append(TradeDecision(
            should_trade=True, side=side, market_id=market.market_id,
            token_id=book.token_id, entry_price=quote.average, net_edge=net_edge,
            valuation_details=details, market_end_ts=market.end_timestamp,
            trade_size_usd=EDGE_TRADE_BUDGET_USD, tick_size=book.tick_size,
            min_order_size=book.min_order_size or 0.0, neg_risk=bool(book.neg_risk),
            limit_price=quote.limit, shares=quote.shares, fee_per_share=FEE_PER_SHARE,
            evaluated_at=now, fair_probability=fair,
        ))
    return max(candidates, key=lambda candidate: candidate.net_edge,
               default=None)


def exit_quote(pos, book, now: float, *, risk_exit: bool = False) -> Optional[Quote]:
    if pos.market_end_ts <= now or not fresh_book(book, now) or not book.bids:
        return None
    if not math.isfinite(FEE_PER_SHARE) or FEE_PER_SHARE < 0:
        return None
    if risk_exit:
        limit = min(level.price for level in book.bids)
    else:
        valuation = fair_value.check(pos.market_end_ts, pos.side, 0.0,
                                     now=now, require_tradable=True)
        if not valuation.passed or not math.isfinite(EDGE_EXIT_MARGIN) or EDGE_EXIT_MARGIN <= 0:
            return None
        limit = valuation.details["fair"] + FEE_PER_SHARE + EDGE_EXIT_MARGIN
    limit = tick_price(limit, book.tick_size, up=True)
    if not 0 < limit < 1:
        return None
    return sweep(book.bids, pos.shares, limit, buy=False)
