"""
Read-only probe: Data API v1 is retired (HTTP 410, points to /v2/). Find out what
v2 offers for trades and positions. GET only, stdlib only, no credentials, no
wallet address. Paths below are UNVERIFIED guesses; the script only reports what
comes back.

Usage:  python3 scripts/probe_data_v2.py
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.5",
    "Referer": "https://polymarket.com/",
    "Origin": "https://polymarket.com",
}


def get(url, params=None, limit=1500):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")[:limit]
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:limit]
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def main():
    print("== 1. v1 retirement body (full) and the v2 root ==")
    st, body = get(f"{DATA}/trades", {"limit": 1}, limit=3000)
    print(f"v1 /trades: status={st}\n{body}\n")
    for path in ("/v2/", "/v2", "/v2/docs", "/v2/openapi.json", "/openapi.json", "/docs"):
        st, body = get(DATA + path, limit=1500)
        print(f"GET {path}: status={st}\n{body}\n")
        time.sleep(0.5)

    print("== 2. candidate v2 endpoints (a recent closed 5m market) ==")
    ws = (int(time.time() - 3600) // 300) * 300
    st, body = get(f"{GAMMA}/markets", {"slug": f"btc-updown-5m-{ws}", "closed": "true"})
    cond = None
    try:
        cond = json.loads(body)[0].get("conditionId")
    except Exception:
        pass
    print(f"window={ws} conditionId={cond}")
    if cond:
        for path, params in (
            ("/v2/trades", {"market": cond, "limit": 5}),
            ("/v2/trades", {"conditionId": cond, "limit": 5}),
            ("/v2/markets/" + cond + "/trades", {"limit": 5}),
        ):
            st, body = get(DATA + path, params, limit=600)
            print(f"GET {path} {params}: status={st}\n{body}\n")
            time.sleep(0.5)


if __name__ == "__main__":
    main()
