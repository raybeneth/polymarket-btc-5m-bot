"""Offline, chronological, market-grouped calibration. Never promotes a model to trading.
Usage: python scripts/calibrate_probabilities.py --db EXPORT.db --output calibration.json
"""
import argparse
import json
import math
import sqlite3
import time
from pathlib import Path

MODEL = 'twap60_arithmetic_diffusion'


def bucket(seconds):
    return 'early' if seconds > 60 else 'middle' if seconds >= 30 else 'late'


def logistic(x):
    return 1/(1+math.exp(-max(-40, min(40, x))))


def logit(p):
    p = max(1e-6, min(1-1e-6, p))
    return math.log(p/(1-p))


def fit(rows):
    # Ridge-regularised logistic calibration, constrained to monotonic predictions.
    a, b = 0.0, 1.0
    for _ in range(1500):
        da = db = 0.0
        for row in rows:
            x = logit(row['p_up'])
            error = logistic(a+b*x)-row['y']
            da += error
            db += error*x
        n = max(1, len(rows))
        a -= 0.03*(da/n + 0.01*a)
        b = max(0, b-0.03*(db/n + 0.01*(b-1)))
    return a, b


def metrics(rows, predict):
    if not rows:
        return None
    pairs = [(max(1e-8, min(1-1e-8, predict(r))), r['y']) for r in rows]
    return {'n': len(rows), 'brier': sum((p-y)**2 for p,y in pairs)/len(pairs),
            'log_loss': -sum(y*math.log(p)+(1-y)*math.log(1-p) for p,y in pairs)/len(pairs),
            'reliability': [{'range': [i/10,(i+1)/10],
                'n': len(g), 'predicted': sum(p for p,y in g)/len(g) if g else None,
                'observed': sum(y for p,y in g)/len(g) if g else None}
                for i in range(10) for g in [[(p,y) for p,y in pairs if i/10<=p<(i+1)/10]]]}


def build(db):
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute('''
      SELECT s.*, o.outcome FROM market_snapshots s JOIN market_outcomes o
      ON s.window_start=o.window_start AND s.market_id=o.market_id
      WHERE s.settlement_model=? AND s.price_to_beat>0 AND s.p_up BETWEEN 0 AND 1
      AND s.secs_to_expiry>0 ORDER BY s.ts''', (MODEL,))]
    # One observation per market per horizon, chosen without consulting outcome.
    selected = {}
    for r in rows:
        if not all(isinstance(r.get(k),(int,float)) and math.isfinite(r[k])
                   for k in ('p_up','secs_to_expiry','ts')):
            continue
        key = (r['window_start'], bucket(r['secs_to_expiry']))
        if key not in selected:
            r['y'] = int(r['outcome']=='UP')
            selected[key] = r
    windows = sorted({key[0] for key in selected})
    n = len(windows)
    train_end, validation_end = int(n*.6), int(n*.8)
    partitions = [set(windows[:train_end]),set(windows[train_end:validation_end]),set(windows[validation_end:])]
    output = {'version':1,'model':MODEL,'trained_at':time.time(),
              'test_end':max(windows, default=0)+300,'expires_at':time.time()+7*86400,
              'market_counts':[len(p) for p in partitions], 'groups':{}}
    pooled = [r for (window,_),r in selected.items() if window in partitions[0]]
    for horizon in ('early','middle','late'):
        groups = [[r for (window,b),r in selected.items() if b==horizon and window in part] for part in partitions]
        train, validation, test = groups
        a,b = fit(train if len(train)>=200 else pooled)
        calibrated = lambda r: logistic(a+b*logit(r['p_up']))
        residuals = [abs(r['y']-calibrated(r)) for r in validation]
        # Conservative validation diagnostic, never an automatic live approval.
        margin = min(.49, math.sqrt(math.log(40)/(2*max(1,len(validation)))))
        baseline = [r for r in test if r.get('yes_bid') is not None and r.get('yes_ask') is not None]
        output['groups'][horizon] = {'a':a,'b':b,'margin':margin,'qualified':False,
          'reason':'需独立费用/深度/退出回放验证，禁止自动启用实盘',
          'counts':list(map(len,groups)), 'pooled_fit':len(train)<200,
          'validation':metrics(validation,calibrated), 'test':metrics(test,calibrated),
          'raw_test':metrics(test,lambda r:r['p_up']),
          'paired_model_test':metrics(baseline,calibrated),
          'market_baseline_test':metrics(baseline,lambda r:(r['yes_bid']+r['yes_ask'])/2)}
    return output


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--db',required=True)
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    source=Path(args.db).resolve()
    with sqlite3.connect(source.as_uri()+'?mode=ro',uri=True) as db:
        result=build(db)
    Path(args.output).write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    print('markets train/validation/test:',result['market_counts'])
    print('候选校准文件已生成；各组 qualified=false，不自动授权交易。')


if __name__=='__main__':
    main()
