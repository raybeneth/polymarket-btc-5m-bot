"""Read-only position and entry-edge attribution for a zipped SQLite backup."""
import argparse
import csv
import json
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone, timedelta
from pathlib import Path
from statistics import mean, median


def analyze(connection):
    positions = [dict(row) for row in connection.execute('SELECT * FROM positions ORDER BY opened_at')]
    audits = {}
    for row in connection.execute("SELECT * FROM decision_audit WHERE stage IN ('entry_refresh','exit_evaluation') ORDER BY ts,id"):
        audits.setdefault((row['market_id'], row['stage']), []).append((row['ts'], json.loads(row['payload'])))
    outcomes = {row['window_start']: dict(row) for row in connection.execute('SELECT * FROM market_outcomes')}
    results = []
    for position in positions:
        entries = [(timestamp, payload) for timestamp, payload in audits.get((position['market_id'], 'entry_refresh'), [])
                   if 0 <= position['opened_at']-timestamp < 10 and payload.get('quote')]
        entry = entries[-1][1] if entries else {}
        valuation = entry.get('valuation', {})
        risk = entry.get('risk', {})
        probability = valuation.get('p_up')
        fair = (probability if position['side'] == 'YES' else 1-probability) if probability is not None else None
        effective = risk.get('conservative_probability', fair)
        fills = [dict(row) for row in connection.execute('SELECT * FROM position_fills WHERE order_id=? ORDER BY ts', (position['order_id'],))]
        outcome = outcomes.get(int(position['market_end_ts'])-300)
        payout = int((position['side'] == 'YES') == (outcome['outcome'] == 'UP')) if outcome and outcome['source'] == 'polymarket' else None
        exits = [(timestamp, payload) for timestamp, payload in audits.get((position['market_id'], 'exit_evaluation'), [])
                 if payload.get('order_id') == position['order_id'] and payload.get('quote')]
        first = exits[0] if exits else None
        results.append(dict(order_id=position['order_id'], side=position['side'],
            opened_bj=datetime.fromtimestamp(position['opened_at'], timezone(timedelta(hours=8))).isoformat(),
            entry=position['entry_price'], cost=position['usd_size'], shares=position['shares'],
            exit=position['exit_price'], pnl=position['pnl'], remaining=position['market_end_ts']-position['opened_at'],
            raw_fair=fair, effective_fair=effective,
            raw_edge=fair-position['entry_price'] if fair is not None else None,
            effective_edge=effective-position['entry_price'] if effective is not None else None,
            calibrated=risk.get('calibrated'), margin=risk.get('heuristic_margin'),
            single_cap=risk.get('validation_single_cap'), daily_limit=risk.get('daily_limit'),
            first_exit_seconds=first[0]-position['opened_at'] if first else None,
            first_exit_fair=first[1].get('valuation', {}).get('fair') if first else None,
            value_pnl=sum(fill['pnl'] for fill in fills if fill['reason']=='VALUE_EXIT'),
            settle_pnl=sum(fill['pnl'] for fill in fills if fill['reason']=='SETTLE'),
            fees=sum(fill['fee'] for fill in fills), fills=len(fills),
            hold_pnl=position['shares']*payout-position['usd_size'] if payout is not None else None,
            outcome=outcome['outcome'] if outcome else None))
    return results


def summary(rows):
    edges = [row['raw_edge'] for row in rows if row['raw_edge'] is not None]
    return dict(n=len(rows), wins=sum(row['pnl']>0 for row in rows), pnl=sum(row['pnl'] for row in rows),
                cost=sum(row['cost'] for row in rows), mean_edge=mean(edges) if edges else None,
                median_edge=median(edges) if edges else None,
                min_edge=min(edges) if edges else None, max_edge=max(edges) if edges else None)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--zip', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        with zipfile.ZipFile(args.zip) as archive:
            members = [name for name in archive.namelist() if name.endswith('.db')]
            if len(members) != 1:
                raise ValueError('Expected one SQLite database')
            path = Path(directory)/'analysis.db'
            path.write_bytes(archive.read(members[0]))
        connection = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)
        connection.row_factory = sqlite3.Row
        try:
            print('integrity', connection.execute('PRAGMA quick_check').fetchone()[0])
            rows = analyze(connection)
        finally:
            connection.close()
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print('ALL', json.dumps(summary(rows)))
    for name, selected in [('WIN', [row for row in rows if row['pnl']>0]), ('LOSS', [row for row in rows if row['pnl']<0])]:
        print(name, json.dumps(summary(selected)))
    for lower, upper in [(0,.04),(.04,.05),(.05,.06),(.06,.08),(.08,1)]:
        print('EDGE', lower, upper, summary([row for row in rows if row['raw_edge'] is not None and lower <= row['raw_edge'] < upper]))
    for side in ['YES', 'NO']:
        print('SIDE', side, summary([row for row in rows if row['side']==side]))
    for row in sorted(rows, key=lambda row: row['pnl'])[:10]+sorted(rows, key=lambda row: row['pnl'], reverse=True)[:10]:
        print('DETAIL', json.dumps(row))
    print('HOLD',sum(row['hold_pnl'] for row in rows if row['hold_pnl'] is not None), 'missing',sum(row['hold_pnl'] is None for row in rows))
    print('CAPS',sorted(set(str((row['single_cap'], row['daily_limit'], row['margin'])) for row in rows)))


if __name__ == '__main__':
    main()
