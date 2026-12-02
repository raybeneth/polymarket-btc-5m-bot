"""
Read-only probe: why does Gamma return [] for btc-updown-5m-{ts} slugs of
already-finished windows? GET only, stdlib only, no credentials.

Usage:  python3 scripts/probe_gamma.py

It compares (a) the CURRENT window, which must exist, against (b) finished
windows queried several ways, and (c) lists recent closed markets to reveal the
real slug format. Parameter names closed/order/ascending are unverified.
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

GAMMA = "https://gamma-api.polymarket.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json",
    "Referer": "https://polymarket.com/",
    "Origin": "https://polymarket.com",
}


def get(path, params=None):
    url = GAMMA + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:200]
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def show(label, st, data):
    if isinstance(data, list):
        line = f"{label}: status={st} n={len(data)}"
        if data:
            f = data[0]
            line += f" slug={f.get('slug')} closed={f.get('closed')} outcomePrices={f.get('outcomePrices')}"
        print(line)
    else:
        print(f"{label}: status={st} body={str(data)[:150]!r}")


def main():
    now = time.time()
    base = int(now // 300) * 300
    print(f"now={int(now)} current_window={base}")

    print("\n-- (a) current / next window (should exist) --")
    for off in (0, 1):
        slug = f"btc-updown-5m-{base + off * 300}"
        show(f"markets slug={slug}", *get("/markets", {"slug": slug}))

    print("\n-- (b) finished windows, several query forms --")
    for age in (900, 3600, 86400):
        ws = (int(now - age) // 300) * 300
        slug = f"btc-updown-5m-{ws}"
        print(f"window {ws} (~{age // 60} min ago)")
        show("  markets", *get("/markets", {"slug": slug}))
        show("  markets closed=true", *get("/markets", {"slug": slug, "closed": "true"}))
        show("  events", *get("/events", {"slug": slug}))
        time.sleep(0.5)

    print("\n-- (c) recent closed markets: real slug format --")
    st, data = get("/markets", {"closed": "true", "limit": 100, "order": "endDate", "ascending": "false"})
    if isinstance(data, list):
        hits = [m for m in data if "updown" in str(m.get("slug", "")) or "bitcoin" in str(m.get("slug", "")).lower()]
        print(f"status={st} returned={len(data)} btc/updown-like={len(hits)}")
        for m in hits[:8]:
            print(f"  {m.get('slug')} end={m.get('endDate')} closed={m.get('closed')}")
        if not hits and data:
            print("  sample slugs:", [m.get("slug") for m in data[:5]])
    else:
        print(f"status={st} body={str(data)[:150]!r}")


if __name__ == "__main__":
    main()
