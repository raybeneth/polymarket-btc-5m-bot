"""
Read-only: test Data API v2 on real closed BTC 5m markets. GET only, stdlib only,
no credentials. Checks /v2/trades?condition= (rows per market, time span, fields,
pagination), /v2/prices-history granularity (bucket_seconds), /v2/resolutions,
/v2/status, and how far back trades go (~1h, 1d, 7d, 30d windows).

Usage:  python3 scripts/probe_data_v2_trades.py
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

GAMMA = 'https://gamma-api.polymarket.com'
DATA = 'https://data-api.polymarket.com'
H = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36', 'Accept': 'application/json', 'Referer': 'https://polymarket.com/', 'Origin': 'https://polymarket.com'}


def get(url, params=None):
    if params:
        url += '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=H)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')[:300]
    except Exception as e:
        return None, '%s: %s' % (type(e).__name__, e)


def rows_of(body):
    if isinstance(body, dict):
        d = body.get('data')
        return d if isinstance(d, list) else []
    return []


def probe(age_s):
    ws = (int(time.time() - age_s) // 300) * 300
    print('\n=== window %d (~%.1fh ago) ===' % (ws, age_s / 3600.0))
    st, g = get(GAMMA + '/markets', {'slug': 'btc-updown-5m-%d' % ws, 'closed': 'true'})
    if st != 200 or not isinstance(g, list) or not g:
        print('gamma failed', st, str(g)[:150])
        return
    m = g[0]
    cond = m.get('conditionId')
    toks = json.loads(m.get('clobTokenIds') or '[]')
    print('conditionId', cond, 'tokens', len(toks))

    total, tmin, tmax, first, cur, pages = 0, None, None, None, None, 0
    while pages < 10:
        params = {'condition': cond, 'limit': 500}
        if cur:
            params['cursor'] = cur
        st, b = get(DATA + '/v2/trades', params)
        if st != 200:
            print('trades status', st, str(b)[:300])
            break
        rs = rows_of(b)
        pages += 1
        total += len(rs)
        if rs and first is None:
            first = rs[0]
        for r in rs:
            t = r.get('timestamp') or r.get('block_timestamp')
            if isinstance(t, (int, float)):
                tmin = t if tmin is None else min(tmin, t)
                tmax = t if tmax is None else max(tmax, t)
        pg = b.get('pagination') or {}
        cur = pg.get('next_cursor')
        if not cur:
            break
    print('trades: pages=%d rows=%d ts_min=%s ts_max=%s window=[%d,%d]' % (pages, total, tmin, tmax, ws, ws + 300))
    if first:
        print('trade row keys:', sorted(first.keys()))
        print('trade row sample:', json.dumps(first)[:600])

    if toks:
        for bs in (1, 5):
            st, b = get(DATA + '/v2/prices-history', {'token_id': toks[0], 'start': ws - 30, 'end': ws + 330, 'bucket_seconds': bs})
            rs = rows_of(b) if isinstance(b, dict) else []
            print('prices-history bucket_seconds=%d: status=%s rows=%d sample=%s' % (bs, st, len(rs), json.dumps(rs[:2])[:300] if rs else str(b)[:200]))
    st, b = get(DATA + '/v2/resolutions', {'condition': cond})
    print('resolutions:', st, json.dumps(b)[:400])


def main():
    st, b = get(DATA + '/v2/status')
    print('status:', st, json.dumps(b)[:600])
    for age in (3600, 86400, 7 * 86400, 30 * 86400):
        probe(age)
        time.sleep(1.0)


if __name__ == '__main__':
    main()
