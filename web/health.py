import asyncio
import time
from contextlib import suppress

import aiohttp

from config import BTC_PRICE_SOURCE, GAMMA_HOST, POLYMARKET_HOST
from feeds.polymarket_clob import create_session

INTERVAL_SECONDS = 15
TIMEOUT_SECONDS = 5
SLOW_MS = 1000
ENDPOINTS = [
    ("clob", "CLOB", f"{POLYMARKET_HOST}/time"),
    ("gamma", "Gamma", f"{GAMMA_HOST}/markets?limit=1"),
    ("price", "OKX REST", "https://www.okx.com/api/v5/public/time")
    if BTC_PRICE_SOURCE == "okx" else
    ("price", "Binance REST", "https://api.binance.com/api/v3/time"),
]


async def probe(session, endpoint):
    key, name, url = endpoint
    started = time.perf_counter()
    result = {"id": key, "name": name, "status": "error", "latency_ms": None}
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)) as response:
            await response.read()
            elapsed = round((time.perf_counter() - started) * 1000)
            result["latency_ms"] = elapsed
            if 200 <= response.status < 300:
                result["status"] = "slow" if elapsed >= SLOW_MS else "ok"
                result["detail"] = "延迟较高" if elapsed >= SLOW_MS else "正常"
            else:
                result["detail"] = f"HTTP {response.status}"
    except asyncio.TimeoutError:
        result["detail"] = "超时（5 秒）"
    except Exception:
        result["detail"] = "连接失败"
    result["checked_at"] = time.time()
    return result


class HealthMonitor:
    def __init__(self):
        self.results = [
            {"id": key, "name": name, "status": "pending", "latency_ms": None,
             "detail": "检测中", "checked_at": None}
            for key, name, url in ENDPOINTS
        ]

    async def run(self):
        while True:
            started = time.monotonic()
            try:
                async with create_session() as session:
                    self.results = await asyncio.gather(
                        *(probe(session, endpoint) for endpoint in ENDPOINTS)
                    )
            except Exception:
                self.results = [
                    {"id": key, "name": name, "status": "error", "latency_ms": None,
                     "detail": "检测失败", "checked_at": time.time()}
                    for key, name, url in ENDPOINTS
                ]
            await asyncio.sleep(max(0, INTERVAL_SECONDS - (time.monotonic() - started)))

    async def lifecycle(self, app):
        task = asyncio.create_task(self.run())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
