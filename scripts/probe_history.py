"""
Read-only probe: which Polymarket history can we actually get for BTC 5m markets?
(docs/EDGE_IMPROVEMENT_TODO.md section 1.2). GET requests only, stdlib only,
no credentials, no wallet address. Honors HTTP(S)_PROXY from the environment
(urllib does not support socks proxies; use an http proxy or none).

Usage:  python3 scripts/probe_history.py [--ages 1h,6h,24h,3d,7d,14d,30d]

For each age it looks at the 5m window that started about that long ago and
reports: Gamma resolution, CLOB /prices-history (several fidelities), and
Data API /trades. Output is a plain summary; nothing is written to disk.
"""
import argparse
import json
import time
import urllib.error
import urllib.parse
import urllib.request

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Referer": "https://polymarket.com/",
    "Origin": "https://polymarket.com",
}


def get(url, params=None):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:200]
        return exc.code, body
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def parse_age(s):
    unit = {"m": 60, "h": 3600, "d": 86400}[s[-1]]
    return int(s[:-1]) * unit


def span(points, key):
    ts = [p[key] for p in points if isinstance(p, dict) and key in p]
    if not ts:
        return "n=0"
    return f"n={len(ts)} span={max(ts) - min(ts):.0f}s first={min(ts)} last={max(ts)}"


def probe_window(age_s):
    ws = (int(time.time() - age_s) // 300) * 300
    print(f"\n=== window_start={ws} (~{age_s / 3600:.1f}h ago) ===")
    # Gamma returns [] for finished markets unless closed=true (verified by probe_gamma.py).
    st, data = get(f"{GAMMA}/markets", {"slug": f"btc-updown-5m-{ws}", "closed": "true"})
    if st != 200 or not data:
        print(f"gamma: status={st} body={str(data)[:120]!r}")
        return
    m = data[0] if isinstance(data, list) else (data.get("markets") or [{}])[0]
    print(f"gamma: closed={m.get('closed')} outcomePrices={m.get('outcomePrices')} volume={m.get('volume')}")
    try:
        token_ids = json.loads(m.get("clobTokenIds") or "[]")
    except ValueError:
        token_ids = []
    cond = m.get("conditionId")
    if not token_ids:
        print("gamma: no clobTokenIds")
        return

    for fid in (1, 5):
        st, h = get(f"{CLOB}/prices-history", {
            "market": token_ids[0], "startTs": ws - 60, "endTs": ws + 360, "fidelity": fid,
        })
        pts = h.get("history") if isinstance(h, dict) else None
        print(f"prices-history fidelity={fid}: status={st} " + (span(pts, 't') if pts is not None else f"body={str(h)[:120]!r}"))
    st, h = get(f"{CLOB}/prices-history", {"market": token_ids[0], "interval": "max", "fidelity": 1})
    pts = h.get("history") if isinstance(h, dict) else None
    print(f"prices-history interval=max: status={st} " + (span(pts, 't') if pts is not None else f"body={str(h)[:120]!r}"))

    if cond:
        st, t = get(f"{DATA}/trades", {"market": cond, "limit": 500})
        if isinstance(t, list):
            print(f"data trades: status={st} {span(t, 'timestamp')}")
        else:
            print(f"data trades: status={st} body={str(t)[:120]!r}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ages", default="1h,6h,24h,3d,7d,14d,30d")
    args = ap.parse_args()
    for a in args.ages.split(","):
        probe_window(parse_age(a.strip()))
        time.sleep(1.0)   # stay well under any rate limit


if __name__ == "__main__":
    main()
