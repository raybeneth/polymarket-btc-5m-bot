"""
Market-price calibration from the backfilled history DB (scripts/backfill_history.py).
Stdlib only, read-only. Answers: when the market prices a side at p with N seconds
left, how often does that side actually win, and what is the mean EV per share of
buying it at p (win_rate - p, before fees/slippage)?

Limits (docs/EDGE_IMPROVEMENT_TODO.md 1.2): price comes from the last trade(s), not
the order book, so a buy at the ask is not modelled; no Chainlink / fair-value model
here. Rows at different checkpoints of the same window are correlated: the number of
WINDOWS is the real sample size, and the CI below treats rows as independent, so it
is too narrow. Treat it as a screening tool.

Usage:  python3 scripts/calibrate_market.py --db /Users/kangoshayne/polymarket_history.db
"""
import argparse
import math
import sqlite3
from collections import defaultdict

WINDOW = 300
CHECKPOINTS = (240, 210, 180, 150, 120, 90, 60)   # seconds remaining
MAX_STALE = 20          # trade must be within this many seconds before the checkpoint
PRICE_BUCKETS = [(0.0, 0.2), (0.2, 0.3), (0.3, 0.4), (0.4, 0.5), (0.5, 0.6),
                 (0.6, 0.7), (0.7, 0.8), (0.8, 0.9), (0.9, 1.0001)]


def up_price_series(db, ws, up_token):
    rows = db.execute('SELECT ts, token_id, price FROM trades WHERE window_start=? ORDER BY ts', (ws,)).fetchall()
    return [(ts, p if tok == up_token else 1.0 - p) for ts, tok, p in rows if p is not None]


def price_at(series, t):
    recent = [(ts, p) for ts, p in series if t - MAX_STALE <= ts <= t]
    if not recent:
        return None
    ps = sorted(p for _, p in recent[-3:])
    return ps[len(ps) // 2]


def bucket(p):
    for lo, hi in PRICE_BUCKETS:
        if lo <= p < hi:
            return (lo, hi)
    return None


def report(title, rows):
    print('\n== %s ==' % title)
    print('%-11s %6s %7s %9s %9s %9s %s' % ('price', 'n', 'wins', 'mean_p', 'win_rate', 'EV/share', '~95% CI of EV'))
    agg = defaultdict(list)
    for p, won in rows:
        b = bucket(p)
        if b:
            agg[b].append((p, won))
    for b in PRICE_BUCKETS:
        v = agg.get(b)
        if not v:
            continue
        n = len(v)
        wins = sum(w for _, w in v)
        mp = sum(p for p, _ in v) / n
        wr = wins / n
        se = math.sqrt(max(wr * (1 - wr), 1e-9) / n)
        print('%.2f-%.2f  %6d %7d %9.3f %9.3f %+9.3f %+.3f..%+.3f' %
              (b[0], min(b[1], 1.0), n, wins, mp, wr, wr - mp, wr - mp - 1.96 * se, wr - mp + 1.96 * se))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', required=True)
    a = ap.parse_args()
    db = sqlite3.connect(a.db)
    wins = db.execute('SELECT window_start, up_token, outcome FROM windows ORDER BY window_start').fetchall()
    print('windows:', len(wins), '| up outcomes: %d' % sum(1 for w in wins if w[2] == 'UP'))

    all_rows, by_rem, windows_used = [], defaultdict(list), set()
    for ws, up_token, outcome in wins:
        series = up_price_series(db, ws, up_token)
        for rem in CHECKPOINTS:
            p_up = price_at(series, ws + WINDOW - rem)
            if p_up is None:
                continue
            windows_used.add(ws)
            up_won = 1 if outcome == 'UP' else 0
            # Both sides as a buyer: Up at p_up, Down at 1 - p_up.
            for side_price, won in ((p_up, up_won), (1.0 - p_up, 1 - up_won)):
                all_rows.append((side_price, won))
                by_rem[rem].append((side_price, won))
    print('windows with usable prices:', len(windows_used), '| rows:', len(all_rows) // 2, 'checkpoints x 2 sides')

    report('ALL checkpoints, buying either side at its last-trade price', all_rows)
    for rem in CHECKPOINTS:
        if by_rem[rem]:
            report('seconds remaining = %d' % rem, by_rem[rem])
    hi = [r for r in all_rows if r[0] >= 0.72]
    if hi:
        n = len(hi)
        wr = sum(w for _, w in hi) / n
        mp = sum(p for p, _ in hi) / n
        print('\nPrice >= 0.72 (the bot\'s hard cap): n=%d mean_price=%.3f win_rate=%.3f EV/share=%+.3f' % (n, mp, wr, wr - mp))


if __name__ == '__main__':
    main()
