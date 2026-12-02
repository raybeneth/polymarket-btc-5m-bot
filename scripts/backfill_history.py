"""
Backfill historical BTC 5m windows into a SEPARATE sqlite file (never the bot's
DB): resolved outcome from Gamma (closed=true) + tick trades from Data API v2
/v2/trades?condition=, filtered to [window_start, window_start+300].
GET only, stdlib only, no credentials. Resumable: windows already stored are
skipped. This has NO order book / spread / Chainlink data, so it supports
price-path calibration only (docs/EDGE_IMPROVEMENT_TODO.md 1.2).

Usage:  python3 scripts/backfill_history.py --days 7 --db /tmp/history.db
        python3 scripts/backfill_history.py --days 1 --db /tmp/history.db --max-windows 5   # quick test
"""
import argparse
import json
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

GAMMA = 'https://gamma-api.polymarket.com'
DATA = 'https://data-api.polymarket.com'
H = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36',
     'Accept': 'application/json', 'Referer': 'https://polymarket.com/', 'Origin': 'https://polymarket.com'}
WINDOW = 300


def get(url, params=None, retries=4):
    if params:
        url += '?' + urllib.parse.urlencode(params)
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=25) as r:
                return json.loads(r.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < retries - 1:
                time.sleep(float(e.headers.get('Retry-After') or 2 * (attempt + 1)))
                continue
            return None
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return None


def init(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS windows (
        window_start INTEGER PRIMARY KEY, condition_id TEXT, up_token TEXT, down_token TEXT,
        outcome TEXT, n_trades INTEGER, fetched_at REAL);
    CREATE TABLE IF NOT EXISTS trades (
        window_start INTEGER NOT NULL, ts INTEGER NOT NULL, token_id TEXT, outcome_index INTEGER,
        side TEXT, price REAL, size REAL, tx_hash TEXT);
    CREATE INDEX IF NOT EXISTS idx_trades_w ON trades (window_start, ts);
    ''')


def fetch_window(ws):
    g = get(GAMMA + '/markets', {'slug': 'btc-updown-5m-%d' % ws, 'closed': 'true'})
    if not isinstance(g, list) or not g:
        return None
    m = g[0]
    try:
        toks = json.loads(m.get('clobTokenIds') or '[]')
        outs = json.loads(m.get('outcomes') or '[]')
        prices = [float(x) for x in json.loads(m.get('outcomePrices') or '[]')]
    except (TypeError, ValueError):
        return None
    if len(toks) != 2 or len(prices) != 2 or sorted(prices) != [0.0, 1.0]:
        return None   # not cleanly resolved
    win_label = str(outs[prices.index(1.0)]).strip().lower() if len(outs) == 2 else ('up' if prices[0] == 1.0 else 'down')
    outcome = 'UP' if win_label in ('up', 'yes') else 'DOWN'
    cond = m.get('conditionId')
    rows, cursor = [], None
    for _ in range(40):
        params = {'condition': cond, 'limit': 500}
        if cursor:
            params['cursor'] = cursor
        b = get(DATA + '/v2/trades', params)
        if not isinstance(b, dict):
            return None   # transient failure: skip, retried on next run
        data = b.get('data') or []
        rows.extend(data)
        cursor = (b.get('pagination') or {}).get('next_cursor')
        oldest = min((r.get('timestamp') or 0 for r in data), default=0)
        if not cursor or (data and oldest < ws):
            break   # feed is newest-first; nothing older than the window is needed
    rows = [r for r in rows if isinstance(r.get('timestamp'), int) and ws <= r['timestamp'] <= ws + WINDOW]
    return {'cond': cond, 'up': toks[0], 'down': toks[1], 'outcome': outcome, 'rows': rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=float, default=7)
    ap.add_argument('--db', default='/tmp/history.db')
    ap.add_argument('--sleep', type=float, default=0.4)
    ap.add_argument('--max-windows', type=int, default=0)
    a = ap.parse_args()
    db = sqlite3.connect(a.db)
    init(db)
    end = (int(time.time()) // WINDOW) * WINDOW - 2 * WINDOW   # leave time for resolution
    start = ((int(time.time() - a.days * 86400)) // WINDOW) * WINDOW
    done = {r[0] for r in db.execute('SELECT window_start FROM windows')}
    todo = [w for w in range(end, start - 1, -WINDOW) if w not in done]
    if a.max_windows:
        todo = todo[:a.max_windows]
    print('windows to fetch:', len(todo), '(already stored: %d)' % len(done))
    ok = fail = 0
    for i, ws in enumerate(todo, 1):
        res = fetch_window(ws)
        if res is None:
            fail += 1
        else:
            db.execute('DELETE FROM trades WHERE window_start=?', (ws,))
            db.executemany('INSERT INTO trades VALUES (?,?,?,?,?,?,?,?)',
                           [(ws, r['timestamp'], r.get('token_id'), r.get('outcome_index'), r.get('side'),
                             r.get('price'), r.get('size'), r.get('transaction_hash')) for r in res['rows']])
            db.execute('INSERT OR REPLACE INTO windows VALUES (?,?,?,?,?,?,?)',
                       (ws, res['cond'], res['up'], res['down'], res['outcome'], len(res['rows']), time.time()))
            db.commit()
            ok += 1
        if i % 20 == 0 or i == len(todo):
            print('progress %d/%d ok=%d fail=%d' % (i, len(todo), ok, fail))
        time.sleep(a.sleep)
    print('done ok=%d fail=%d db=%s' % (ok, fail, a.db))


if __name__ == '__main__':
    main()
