"""As-of entry diagnostics at fixed horizons, never an execution backtest."""
import math


def summarize(rows):
    if not rows:
        return {'n': 0}
    count = len(rows)
    return dict(n=count, mean_probability=sum(row['fair'] for row in rows)/count,
                win_rate=sum(row['won'] for row in rows)/count,
                mean_model_edge=sum(row['edge'] for row in rows)/count,
                mean_settlement_edge=sum(row['won']-row['cost'] for row in rows)/count,
                model_brier=sum((row['fair']-row['won'])**2 for row in rows)/count,
                market_brier=sum((row['mid']-row['won'])**2 for row in rows)/count)


def diagnose(rows, fee, margin=.02, minimum_edge=.03):
    observations = []
    excluded = 0
    for row in rows:
        candidates = []
        for side in ('yes', 'no'):
            bid, ask = row.get(side+'_bid'), row.get(side+'_ask')
            if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in (bid, ask)):
                continue
            if not 0 < bid <= ask < 1 or ask-bid > .04+1e-10:
                continue
            fair = row['p_up'] if side == 'yes' else 1-row['p_up']
            candidates.append(dict(window_start=row['window_start'], side=side, fair=fair,
                                   cost=ask+fee, mid=(bid+ask)/2, edge=fair-ask-fee,
                                   won=row['y'] if side == 'yes' else 1-row['y']))
        if not candidates:
            excluded += 1
            continue
        observations.append(max(candidates, key=lambda item: item['edge']))
    policies = {}
    for name, buffer in (('raw', 0), ('buffered', margin)):
        selected = [row for row in observations if row['edge']-buffer >= minimum_edge-1e-10]
        policies[name] = dict(summary=summarize(selected), by_price={}, by_probability={})
        for lower, upper in ((0,.5),(.5,.7),(.7,.9),(.9,1.01)):
            label = f'{lower:.2f}-{upper:.2f}'
            policies[name]['by_price'][label] = summarize([row for row in selected if lower <= row['cost'] < upper])
            policies[name]['by_probability'][label] = summarize([row for row in selected if lower <= row['fair'] < upper])
    return dict(policies=policies, excluded_quotes=excluded, fee_per_share=fee,
                heuristic_margin=margin, minimum_edge=minimum_edge,
                limitation='每市场每固定时点最多选一个方向；使用卖一，无深度成交保证；结算edge不是账户收益')
