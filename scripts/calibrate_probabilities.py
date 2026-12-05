"""Offline, chronological, market-grouped calibration. Never promotes a model to trading.
Usage: python scripts/calibrate_probabilities.py --db EXPORT.db --output calibration.json
"""
import argparse
import json
import math
import sqlite3
import time
from pathlib import Path
try:
    from scripts.export_reader import open_export, sha256
except ModuleNotFoundError:
    from export_reader import open_export, sha256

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


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--db',required=True)
    parser.add_argument('--output',required=True)
    parser.add_argument('--fee-per-share',type=float,default=0.0)
    args=parser.parse_args()
    source=Path(args.db).resolve()
    with open_export(source) as db:
        result=build(db, fee_per_share=args.fee_per_share)
    result['source_sha256'] = sha256(source)
    result['script_sha256'] = sha256(__file__)
    result['implementation_sha256'] = sha256(Path(__file__).with_name('calibration_report.py'))
    result['entry_diagnostics_sha256'] = sha256(Path(__file__).with_name('entry_validation.py'))
    Path(args.output).write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    print('markets train/validation/test:',result['market_counts'])
    print('候选校准文件已生成；各组 qualified=false，不自动授权交易。')


try:
    from scripts.calibration_report import build
except ModuleNotFoundError:
    from calibration_report import build


if __name__=='__main__':
    main()
