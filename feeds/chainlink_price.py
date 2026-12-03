"""Chainlink BTC/USD reference prices from authenticated PolyBolt streams."""
import asyncio
import logging
import math
import re
import time
from collections import deque
from contextlib import suppress
from typing import Optional

from polymarket import AsyncSecureClient
from polymarket.streams import CryptoPriceSpec

from config import CHAINLINK_API_KEY, CHAINLINK_SYMBOL, PRIVATE_KEY
from utils.logger import log_entry_check

log = logging.getLogger(__name__)
_MAX_HISTORY_SECONDS = 900
_PRICE_TIMEOUT = 30.0
_price_history: deque[tuple[float, float]] = deque()
_latest_price: Optional[float] = None
_latest_ts = 0.0
_connected = False
_messages_received = 0
_prices_received = 0
_last_message_shape = "尚无消息"


def diagnostics() -> str:
    return (f"订阅={'已接受' if _connected else '未就绪'}，"
            f"本次订阅事件={_messages_received}，有效价格={_prices_received}，"
            f"最近状态={_last_message_shape}")


def _safe_error(exc: Exception) -> str:
    message = str(exc)
    for secret in (PRIVATE_KEY, CHAINLINK_API_KEY):
        if secret:
            message = message.replace(secret, "[已隐藏]")
    message = re.sub(r"0x[0-9a-fA-F]{64}\b", "[已隐藏]", message)
    message = re.sub(
        r'(?i)((?:bearer|accessToken|refreshToken|apiKey|api_key|secret|passphrase|authorization)[\s\"\x27:=]+)[^,}\s]+',
        r'\1[已隐藏]', message,
    )
    return f"{type(exc).__name__}: {' '.join(message.split())[:400]}"


def _parse(event) -> list[tuple[float, float]]:
    if getattr(event, "topic", None) != "prices.crypto":
        return []
    payload = event.payload
    if payload.symbol != CHAINLINK_SYMBOL:
        return []
    if getattr(payload, "source", None) != "chainlink":
        raise ValueError("PolyBolt 返回非 Chainlink 或未标明来源的价格，拒绝用于估值")
    if getattr(event, "dropped", 0):
        raise ValueError("PolyBolt 报告价格丢失，重新订阅恢复快照")
    if event.type == "subscribe":
        points = payload.data
    elif event.type == "update":
        if getattr(payload, "is_carried_forward", False):
            return []
        points = [payload]
    else:
        return []
    result = []
    for point in points:
        timestamp = point.timestamp.timestamp()
        price = float(point.value)
        if (math.isfinite(timestamp) and 0 < timestamp <= time.time()
                and math.isfinite(price) and price > 0):
            result.append((timestamp, price))
    return sorted(result)


def _ingest(points: list[tuple[float, float]]) -> None:
    global _latest_price, _latest_ts
    for timestamp, price in points:
        if _price_history and timestamp <= _price_history[-1][0]:
            continue
        _price_history.append((timestamp, price))
        if timestamp >= _latest_ts:
            _latest_ts, _latest_price = timestamp, price
    cutoff = time.time() - _MAX_HISTORY_SECONDS
    while _price_history and _price_history[0][0] < cutoff:
        _price_history.popleft()


def get_latest() -> Optional[float]:
    return _latest_price


def get_latest_age() -> float:
    return time.time() - _latest_ts if _latest_ts else float("inf")


def is_connected() -> bool:
    return _connected


def get_prices_since(since_timestamp: float) -> list[tuple[float, float]]:
    return [(timestamp, price) for timestamp, price in _price_history if timestamp >= since_timestamp]


def get_price_at(target_ts: float, tolerance: float = 5.0) -> Optional[float]:
    best = None
    for timestamp, price in _price_history:
        if timestamp > target_ts:
            break
        best = (timestamp, price)
    if best is None or target_ts - best[0] > tolerance:
        return None
    return best[1]


async def _create_client():
    from eth_account import Account

    return await AsyncSecureClient.create(
        private_key=PRIVATE_KEY,
        wallet=Account.from_key(PRIVATE_KEY).address,
        wallet_setup=False,
    )


async def _run_feed() -> None:
    global _connected, _messages_received, _prices_received, _last_message_shape
    backoff = 1.0
    while True:
        client = None
        try:
            if not CHAINLINK_API_KEY:
                raise ValueError("缺少 CHAINLINK_API_KEY；PolyBolt 的 Chainlink 订阅必须提供供应商密钥")
            if not re.fullmatch(r"(?:0x)?[0-9a-fA-F]{64}", PRIVATE_KEY):
                raise ValueError("PRIVATE_KEY 未配置或格式错误；模拟交易的 PolyBolt 行情也需要认证")
            _last_message_shape = "正在认证并订阅 Chainlink"
            client = await asyncio.wait_for(_create_client(), timeout=30)
            spec = CryptoPriceSpec(symbols=[CHAINLINK_SYMBOL], provider="chainlink",
                                   provider_api_key=CHAINLINK_API_KEY)
            stream = await asyncio.wait_for(client.subscribe(spec), timeout=35)
            async with stream:
                _connected = True
                _messages_received = _prices_received = 0
                _last_message_shape = "订阅已接受，等待有效价格"
                log_entry_check("Chainlink", "subscribed", _last_message_shape)
                iterator = stream.__aiter__()
                last_valid = time.monotonic()
                while True:
                    remaining = _PRICE_TIMEOUT - (time.monotonic() - last_valid)
                    if remaining <= 0:
                        raise TimeoutError("Chainlink 无新鲜有效报价")
                    try:
                        event = await asyncio.wait_for(anext(iterator), timeout=remaining)
                    except asyncio.TimeoutError:
                        raise TimeoutError("Chainlink 无新鲜有效报价") from None
                    _messages_received += 1
                    points = _parse(event)
                    _last_message_shape = f"{event.type}，Chainlink 有效样本={len(points)}"
                    previous_ts = _latest_ts
                    _ingest(points)
                    _prices_received += len(points)
                    if _latest_ts > previous_ts and 0 <= get_latest_age() <= 10:
                        last_valid = time.monotonic()
                        backoff = 1.0
                        log_entry_check("Chainlink", "price_ready",
                                        f"Chainlink 报价正常：${_latest_price:,.2f}，年龄={get_latest_age():.1f}s")
        except Exception as exc:
            _connected = False
            _last_message_shape = _safe_error(exc)
            log_entry_check("Chainlink", "feed_error", _last_message_shape)
            log.warning("Chainlink PolyBolt %s；%s", _last_message_shape, diagnostics())
        finally:
            _connected = False
            if client is not None:
                with suppress(Exception):
                    await client.close()
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, 30)


async def start_feed() -> None:
    asyncio.create_task(_run_feed(), name="chainlink_price_feed")
