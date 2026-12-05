"""Fixed-time market sampling, temporal label availability and grouped validation."""
import math
import random
import time

MODEL = 'twap60_arithmetic_diffusion'

TARGETS = {'early': 180, 'middle': 45, 'late': 20}


def paired_interval(rows, predict, baseline):
    if len(rows) < 20:
        return None
    differences = [(predict(row)-row['y'])**2-(baseline(row)-row['y'])**2 for row in rows]
    generator = random.Random(20261205)
    width = min(12, len(rows))
    means = []
    for _ in range(500):
        sample = []
        while len(sample) < len(rows):
            start = generator.randrange(len(rows)-width+1)
            sample.extend(differences[start:start+width])
        means.append(sum(sample[:len(rows)])/len(rows))
    means.sort()
    return dict(block_markets=width, draws=500, lower=means[12], upper=means[487],
                interpretation='负值表示校准模型 Brier 更好；区间跨零则证据不足')


def build(connection, fee_per_share=0.0):
    try:
        from scripts.entry_validation import diagnose
    except ModuleNotFoundError:
        from entry_validation import diagnose
    if not math.isfinite(fee_per_share) or fee_per_share < 0:
        raise ValueError('费用必须为非负有限数')
    try:
        from scripts.calibrate_probabilities import fit, metrics, logistic, logit
    except ModuleNotFoundError:
        from calibrate_probabilities import fit, metrics, logistic, logit
    markets = {(row['window_start'], row['market_id']) for row in connection.execute('''
      SELECT window_start,market_id FROM market_snapshots GROUP BY window_start,market_id
      UNION SELECT window_start,market_id FROM market_outcomes
    ''')}
    outcomes = {(row['window_start'], row['market_id']): dict(row)
                for row in connection.execute('SELECT * FROM market_outcomes')}
    conflicts = {row['market_id'] for row in connection.execute('SELECT market_id FROM settlement_terms WHERE conflict=1')}
    selected = {}
    valid_counts = {key: 0 for key in markets}
    for row in connection.execute('SELECT * FROM market_snapshots ORDER BY ts'):
        row = dict(row)
        key = (row['window_start'], row['market_id'])
        outcome = outcomes.get(key)
        numeric = ('ts', 'secs_to_expiry', 'p_up', 'price_to_beat', 'cl_age')
        if (not outcome or outcome['source'] != 'polymarket' or outcome['outcome'] not in ('UP', 'DOWN')
                or key[1] in conflicts or row['settlement_model'] != MODEL or row['price_source'] != 'chainlink'
                or not all(isinstance(row.get(name), (int, float)) and math.isfinite(row[name]) for name in numeric)
                or not 0 <= row['p_up'] <= 1 or row['price_to_beat'] <= 0 or not 0 <= row['cl_age'] <= 5
                or not 0 < row['secs_to_expiry'] <= 300
                or abs(row['ts']+row['secs_to_expiry']-(key[0]+300)) > 2):
            continue
        valid_counts[key] += 1
        row['y'] = int(outcome['outcome'] == 'UP')
        row['resolved_at'] = outcome['resolved_at']
        for horizon, target in TARGETS.items():
            if target <= row['secs_to_expiry'] <= target+5:
                selected[key, horizon] = row
    windows = sorted({key[0] for key in markets})
    first, second = int(len(windows)*.6), int(len(windows)*.8)
    partitions = [set(windows[:first]), set(windows[first:second]), set(windows[second:])]
    validation_start = min(partitions[1], default=float('inf'))
    test_start = min(partitions[2], default=float('inf'))
    coverage = []
    for key in sorted(markets,key=lambda item: (item[0],str(item[1]))):
        outcome = outcomes.get(key)
        reason = ('missing_outcome' if not outcome else 'invalid_outcome_source' if outcome['source'] != 'polymarket'
                  else 'settlement_conflict' if key[1] in conflicts else 'no_valid_snapshot' if not valid_counts[key]
                  else 'eligible')
        coverage.append(dict(window_start=key[0], market_id=key[1], reason=reason,
                             valid_snapshots=valid_counts[key], horizons=[h for h in TARGETS if (key,h) in selected]))
    output = dict(version=2, model=MODEL, trained_at=time.time(), test_end=max(windows, default=0)+300,
                  expires_at=max(windows, default=0)+300+7*86400, targets=TARGETS,
                  sample_tolerance_seconds=5, market_counts=[len(part) for part in partitions],
                  split_windows=[sorted(part) for part in partitions], coverage=coverage, groups={},
                  approval='candidate_only', limitations=[
                      '固定时点结果不代表时间段内任意时刻已验证',
                      '概率评分不是交易收益验证；不生成可交易的误差上界',
                      '仅覆盖已采集市场；按连续市场块估计区间'])
    for horizon in TARGETS:
        groups = [[row for (key,h),row in selected.items() if h == horizon and key[0] in part]
                  for part in partitions]
        train = [row for row in groups[0] if row['resolved_at'] < validation_start]
        validation = [row for row in groups[1] if row['resolved_at'] < test_start]
        test = groups[2]
        intercept, slope = fit(train)
        calibrated = lambda row: logistic(intercept+slope*logit(row['p_up']))
        paired = [row for row in test if all(isinstance(row.get(name),(int,float)) and math.isfinite(row[name])
                                           for name in ('yes_bid','yes_ask'))
                  and 0 < row['yes_bid'] <= row['yes_ask'] < 1]
        baseline = lambda row: (row['yes_bid']+row['yes_ask'])/2
        rolling = []
        pretest = windows[:second]
        for fraction in (.4,.6):
            cut = int(len(pretest)*fraction)
            end = min(len(pretest),cut+max(1,len(pretest)//5))
            if not pretest or cut >= len(pretest):
                continue
            rolling_train = [row for (key,h),row in selected.items() if h == horizon
                             and key[0] in pretest[:cut] and row['resolved_at'] < pretest[cut]]
            rolling_test = [row for (key,h),row in selected.items() if h == horizon and key[0] in pretest[cut:end]]
            roll_a,roll_b = fit(rolling_train)
            rolling.append(dict(train_n=len(rolling_train), test_windows=pretest[cut:end],
                calibrated=metrics(rolling_test,lambda row: logistic(roll_a+roll_b*logit(row['p_up']))),
                raw=metrics(rolling_test,lambda row: row['p_up'])))
        output['groups'][horizon] = dict(a=intercept,b=slope,margin=None,qualified=False,
            reason='候选模型：样本及独立交易验证未批准',counts=[len(train),len(validation),len(test)],
            label_delay_exclusions=[len(groups[0])-len(train),len(groups[1])-len(validation)],
            minimum_sample_gate=len(train)>=200 and len(validation)>=50 and len(test)>=50,
            pooled_fit=False,validation=metrics(validation,calibrated),test=metrics(test,calibrated),
            entry_diagnostics={name: diagnose(rows, fee_per_share)
                               for name, rows in (('train', train), ('validation', validation), ('test', test))},
            raw_test=metrics(test,lambda row: row['p_up']),paired_model_test=metrics(paired,calibrated),
            market_baseline_test=metrics(paired,baseline),paired_brier_interval=paired_interval(paired,calibrated,baseline),
            rolling=rolling,observations=[dict(window_start=row['window_start'],market_id=row['market_id'],
                ts=row['ts'],remaining=row['secs_to_expiry']) for group in groups for row in group])
    return output
