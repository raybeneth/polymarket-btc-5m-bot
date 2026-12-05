"""Loss caps use cash plus committed cost, not optimistic unrealised profits."""
import math
from datetime import datetime, timezone
from config import (PAPER_TRADING, PAPER_VALIDATION_BUDGET, EDGE_TRADE_BUDGET_USD,
                    RISK_SINGLE_FRACTION, RISK_TOTAL_FRACTION, RISK_DAILY_FRACTION,
                    MAX_DAILY_LOSS_USD)
from config import (PAPER_VALIDATION_SINGLE_CAP, PAPER_VALIDATION_TOTAL_CAP,
                    PAPER_VALIDATION_DAILY_CAP, PAPER_VALIDATION_MARGIN)
from execution.risk import get_state
from filters.calibration import probability
from storage import db


def budget(raw_probability, side, remaining, cost, cash=None):
    state = get_state()
    state._refresh_day()
    reserved = db._fetchone('SELECT COALESCE(SUM(amount),0) FROM entry_reservations')[0]
    if reserved > 0:
        return 0.0, None, {'reason': '存在待确认买单，保留风险额度', 'reserved': reserved}
    cash = state.balance if PAPER_TRADING and cash is None else cash
    if cash is None or not math.isfinite(cash) or cash <= 0:
        return 0.0, None, {'reason': '账户资金未就绪'}
    if (not math.isfinite(raw_probability) or not 0 <= raw_probability <= 1
            or side not in ('YES', 'NO') or not math.isfinite(remaining) or remaining <= 0):
        return 0.0, None, {'reason': '概率、方向或时间无效'}
    exposure = sum(max(p.usd_size, p.entry_price * p.shares) for p in state.open_positions)
    if not math.isfinite(exposure) or exposure < 0:
        return 0.0, None, {'reason': '持仓风险数据无效'}
    equity = cash + exposure
    fractions = (RISK_SINGLE_FRACTION, RISK_TOTAL_FRACTION, RISK_DAILY_FRACTION)
    if not all(math.isfinite(v) and 0 < v <= 1 for v in fractions):
        return 0.0, None, {'reason': '风险比例无效'}
    day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    opening_equity = db.day_equity(day, equity - state.daily_pnl)
    daily_limit = min(MAX_DAILY_LOSS_USD, opening_equity * RISK_DAILY_FRACTION)
    if not all(math.isfinite(v) and v > 0 for v in (EDGE_TRADE_BUDGET_USD, PAPER_VALIDATION_BUDGET,
                                                       MAX_DAILY_LOSS_USD, opening_equity)):
        return 0.0, None, {'reason': '资金限额无效'}
    available = min(EDGE_TRADE_BUDGET_USD, equity * RISK_SINGLE_FRACTION,
                    equity * RISK_TOTAL_FRACTION - exposure, cash,
                    daily_limit + min(0, state.daily_pnl) - exposure)
    details = dict(equity=equity, exposure=exposure, daily_limit=daily_limit)
    if state.daily_pnl <= -daily_limit:
        return 0.0, None, {**details, 'reason': '比例日亏损上限触发'}
    calibrated = probability(raw_probability, remaining)
    if calibrated is None:
        # Gather observations with bounded paper cost only. No uncalibrated live entries.
        if not PAPER_TRADING:
            return 0.0, None, {**details, 'reason': '缺少通过验证的校准概率，禁止实盘入场'}
        fair = raw_probability if side == 'YES' else 1-raw_probability
        if not math.isfinite(PAPER_VALIDATION_MARGIN) or not 0 <= PAPER_VALIDATION_MARGIN < .5:
            return 0.0, None, {**details, 'reason': '验证概率缓冲无效'}
        conservative = max(0, fair - PAPER_VALIDATION_MARGIN)
        caps = (PAPER_VALIDATION_SINGLE_CAP, PAPER_VALIDATION_TOTAL_CAP, PAPER_VALIDATION_DAILY_CAP)
        if not all(math.isfinite(value) and value > 0 for value in caps):
            return 0.0, None, {**details, 'reason': '验证额度无效'}
        losses = max(state.daily_losses, -state.daily_pnl, 0)
        approved = max(0, min(available, PAPER_VALIDATION_BUDGET, PAPER_VALIDATION_SINGLE_CAP,
                             PAPER_VALIDATION_TOTAL_CAP - exposure,
                             PAPER_VALIDATION_DAILY_CAP - losses - exposure))
        return approved, conservative, {
            **details, 'reason': '未校准模拟交易', 'calibrated': False,
            'raw_fair': fair, 'conservative_probability': conservative,
            'heuristic_margin': PAPER_VALIDATION_MARGIN,
            'requested_budget': PAPER_VALIDATION_BUDGET, 'approved_budget': approved,
            'validation_single_cap': PAPER_VALIDATION_SINGLE_CAP,
            'validation_total_cap': PAPER_VALIDATION_TOTAL_CAP,
            'validation_daily_cap': PAPER_VALIDATION_DAILY_CAP, 'consumed_losses': losses}
    fair = calibrated['p_up'] if side == 'YES' else 1-calibrated['p_up']
    conservative = max(0, fair - calibrated['margin'])
    if not math.isfinite(cost) or not 0 < cost < 1:
        return 0.0, None, {**details, 'reason': '成本无效'}
    fraction = 0.1 * max(0, (conservative-cost)/(1-cost))
    return max(0, min(available, equity*fraction)), conservative, {
        **details, **calibrated, 'conservative_probability': conservative,
        'kelly_fraction': fraction, 'calibrated': True}
