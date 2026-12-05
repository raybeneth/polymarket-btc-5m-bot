"""Fixed-entry exit comparison on recorded books; missing paths stay explicitly conditional."""
import argparse
import json
import math
from decimal import Decimal, ROUND_FLOOR, ROUND_CEILING
from pathlib import Path

try:
    from scripts.export_reader import open_export, sha256
except ModuleNotFoundError:
    from export_reader import open_export, sha256


def eligible_quote(payload, remaining, partial):
    book = payload.get('book') or {}
    now = payload.get('evaluated_at', 0)
    fetched = book.get('fetched_at', 0)
    limit = payload.get('minimum_sell_price')
    if (not isinstance(limit, (int,float)) or not math.isfinite(limit) or not 0 < limit < 1
            or not 0 <= now-fetched <= 3):
        return None
    levels = [level for level in book.get('bids', [])
              if all(isinstance(level.get(key), (int,float)) and math.isfinite(level[key]) for key in ('price','size'))
              and limit <= level['price'] < 1 and level['size'] > 0]
    available = sum(level['size'] for level in levels)
    if not partial and available+1e-8 < remaining:
        return None
    quantity = float(Decimal(str(min(remaining, available))).quantize(Decimal('.01'), rounding=ROUND_FLOOR))
    if quantity < max(book.get('min_order_size') or 0, .01):
        return None
    needed, proceeds = quantity, 0.0
    for level in sorted(levels,key=lambda level: level['price'],reverse=True):
        taken = min(needed,level['size'])
        proceeds += taken*level['price']
        needed -= taken
    fee = payload.get('fee',0)
    return quantity, proceeds-quantity*fee


def replay(position, records, payout, policy, delay=0):
    remaining = position['shares']
    events = []
    first_signal = previous_book = previous_time = None
    confirmations = 0
    pending = None
    seen_books = set()
    consumed = {}
    for payload in records:
        timestamp = payload['evaluated_at']
        if timestamp >= position['market_end_ts'] or timestamp < position['opened_at']:
            continue
        book_time = (payload.get('book') or {}).get('fetched_at')
        if book_time is None or book_time in seen_books:
            continue
        seen_books.add(book_time)
        adjusted = {**payload, 'book': {**payload['book'], 'bids': [
            {**level, 'size': max(0, level['size']-consumed.get(level['price'],0))}
            for level in payload['book'].get('bids',[])]}}
        quote = eligible_quote(adjusted, remaining, policy != 'full')
        if quote is None:
            first_signal = previous_book = previous_time = None
            confirmations = 0
            pending = None
            continue
        if policy == 'confirmed' and not payload.get('risk_exit'):
            if previous_time is None or timestamp-previous_time > 5:
                first_signal, confirmations = timestamp, 0
            confirmations += 1
            previous_book, previous_time = book_time,timestamp
            if confirmations < 3 or timestamp-first_signal < 4:
                continue
        if delay:
            if pending is None:
                pending = timestamp
                continue
            if timestamp-pending < delay:
                continue
            if timestamp-pending > delay+3:
                pending = timestamp
                continue
        quantity, proceeds = quote
        unallocated = quantity
        for level in sorted(adjusted['book']['bids'],key=lambda item:item['price'],reverse=True):
            if not payload['minimum_sell_price'] <= level['price'] < 1:
                continue
            taken = min(unallocated,level['size'])
            consumed[level['price']] = consumed.get(level['price'],0)+taken
            unallocated -= taken
            if unallocated <= 1e-8:
                break
        events.append(dict(ts=timestamp,shares=quantity,net_proceeds=proceeds,
                           pnl=proceeds-quantity*position['usd_size']/position['shares'],reason='EXIT'))
        remaining = max(0,remaining-quantity)
        pending = None
        first_signal = previous_time = previous_book = None
        confirmations = 0
        if remaining <= 1e-8:
            break
    last_observed = max((row['evaluated_at'] for row in records),default=position['opened_at'])
    gaps = any(right['evaluated_at']-left['evaluated_at'] > 5 for left,right in zip(records,records[1:]))
    incomplete = remaining > 1e-8 and (last_observed < position['market_end_ts']-5 or gaps)
    if remaining > 1e-8:
        events.append(dict(ts=position['market_end_ts'],shares=remaining,net_proceeds=remaining*payout,
                           pnl=remaining*(payout-position['usd_size']/position['shares']),reason='SETTLE'))
    return dict(pnl=sum(event['pnl'] for event in events),events=events,
                residual_settled=remaining,incomplete_exit_path=incomplete,
                assumption='仅在已记录盘口模拟成交；未记录时段假设不卖，剩余持有至结算')


def summarize(rows):
    pnl = [row['pnl'] for row in rows]
    events = sorted((event for row in rows for event in row['events']),key=lambda event:event['ts'])
    equity = peak = drawdown = 0.0
    for event in events:
        equity += event['pnl']
        peak = max(peak,equity)
        drawdown = max(drawdown,peak-equity)
    return dict(trades=len(rows),pnl=sum(pnl),wins=sum(value>0 for value in pnl),
                gross_gains=sum(max(0,value) for value in pnl),gross_losses=sum(min(0,value) for value in pnl),
                worst_trade=min(pnl,default=0),realized_curve_max_drawdown=drawdown,
                liquidation_value_drawdown=None,
                incomplete_paths=sum(row.get('incomplete_exit_path',False) for row in rows))


def build(connection):
    positions = [dict(row) for row in connection.execute("SELECT * FROM positions WHERE status='CLOSED' ORDER BY opened_at")]
    outcomes = {row['market_id']:row['outcome'] for row in connection.execute(
        "SELECT * FROM market_outcomes WHERE source='polymarket'")}
    audits = {}
    for row in connection.execute("SELECT payload FROM decision_audit WHERE stage='exit_evaluation' ORDER BY ts,id"):
        payload = json.loads(row['payload'])
        audits.setdefault(payload['order_id'],[]).append(payload)
    snapshots = {}
    columns = {row[1] for row in connection.execute('PRAGMA table_info(market_snapshots)')}
    if 'execution_context' in columns:
        for row in connection.execute('SELECT * FROM market_snapshots WHERE execution_context IS NOT NULL ORDER BY ts'):
            snapshots.setdefault(row['market_id'], []).append(dict(row))
    has_fills = connection.execute("SELECT 1 FROM sqlite_master WHERE name='position_fills'").fetchone()
    trades,excluded = [],[]
    for position in positions:
        outcome = outcomes.get(position['market_id'])
        if outcome not in ('UP','DOWN'):
            excluded.append(dict(order_id=position['order_id'],reason='missing_official_outcome'))
            continue
        payout = float((position['side']=='YES') == (outcome=='UP'))
        actual_events = [dict(row) for row in connection.execute(
            'SELECT ts,pnl FROM position_fills WHERE order_id=? ORDER BY ts', (position['order_id'],))] if has_fills else []
        actual = dict(pnl=position['pnl'],events=actual_events or [dict(ts=position['closed_at'],pnl=position['pnl'])])
        hold_pnl = position['shares']*payout-position['usd_size']
        hold = dict(pnl=hold_pnl,events=[dict(ts=position['market_end_ts'],pnl=hold_pnl)])
        policies = dict(actual=actual,hold=hold)
        records = list(audits.get(position['order_id'], []))
        audit_times = {row['evaluated_at'] for row in records}
        for snapshot in snapshots.get(position['market_id'], []):
            if not position['opened_at'] <= snapshot['ts'] < position['market_end_ts'] or snapshot['ts'] in audit_times:
                continue
            context = json.loads(snapshot['execution_context'])
            side = 'yes' if position['side']=='YES' else 'no'
            metadata = context.get(side)
            if not metadata or not context.get('valuation_passed') or snapshot['p_up'] is None:
                continue
            fair = snapshot['p_up'] if side=='yes' else 1-snapshot['p_up']
            tick = Decimal(snapshot['tick_size'])
            if not 0 < tick < 1:
                continue
            limit = float((Decimal(str(fair+context['fee_per_share']+context['exit_margin']))/tick)
                          .to_integral_value(rounding=ROUND_CEILING)*tick)
            records.append(dict(evaluated_at=snapshot['ts'],minimum_sell_price=limit,
                fee=context['fee_per_share'],risk_exit=False,book={**metadata,
                'bids':[dict(price=price,size=size) for price,size in json.loads(snapshot[side+'_bids'] or '[]')]}))
        records.sort(key=lambda row: row['evaluated_at'])
        for name in ('full','partial','confirmed'):
            for delay in (0,1):
                policies[f'{name}_delay{delay}'] = replay(position,records,payout,name,delay)
        trades.append(dict(order_id=position['order_id'],market_id=position['market_id'],side=position['side'],
                           actual_reason=position['exit_reason'],policies=policies,
                           baseline_difference=policies['full_delay0']['pnl']-actual['pnl'],
                           actual_minus_hold=actual['pnl']-hold_pnl))
    names = list(trades[0]['policies']) if trades else []
    return dict(version=1,cohort='固定相同历史入场；不模拟资金释放后的新入场',trades=trades,excluded=excluded,
                summaries={name:summarize([trade['policies'][name] for trade in trades]) for name in names},
                confirmation=dict(seconds=4,distinct_books=3,max_gap_seconds=5,selected_by='预先固定诊断参数，未经优化'),
                limitations=['盘口可见不保证成交；延迟场景仍不模拟排队及竞争',
                    '退出审计在实际平仓后停止；缺失路径的结果是条件场景，不可用于自动选择赢家',
                    '每个盘口时间戳最多消费一次；同价位扣除先前模拟消耗，不假定隐含补单，可能低估后续流动性',
                    '回撤仅为已实现收益曲线；完整账户回放和可清算价值回撤尚不具备足够数据',
                    '结算回放时间使用市场结束时间，不等于实际到账时间',
                    '新快照提供平仓后的持续观测；旧快照没有执行时间与数量约束时不补造路径'],
                approved_for_trading=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True)
    parser.add_argument('--output',required=True)
    args = parser.parse_args()
    with open_export(args.db) as connection:
        result = build(connection)
    result['source_sha256'] = sha256(args.db)
    result['script_sha256'] = sha256(__file__)
    Path(args.output).write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    print(json.dumps(result['summaries'],ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
