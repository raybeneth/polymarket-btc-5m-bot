"""Validated market settlement terms and a local arithmetic-diffusion TWAP model."""
import math
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class SettlementTerms:
    price_to_beat: float
    lookback_seconds: int


class MissingPriceToBeat(ValueError):
    pass


def parse_terms(market: dict, window_start: int) -> SettlementTerms:
    slug = f"btc-updown-5m-{window_start}"
    if market.get("slug") != slug:
        raise ValueError("市场 slug 与窗口不匹配")
    for field, expected in (("eventStartTime", window_start), ("endDate", window_start + 300)):
        try:
            actual = datetime.fromisoformat(market[field].replace("Z", "+00:00"))
            if actual.tzinfo is None or actual.timestamp() != expected:
                raise ValueError()
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ValueError("市场起止时间与窗口不匹配") from None
    config = market.get("cryptoMarketConfig") or {}
    if (not isinstance(config, dict)
            or config.get("id") != "btc-5m-twap-60" or config.get("asset") != "btc"
            or config.get("duration") != "5m" or config.get("twapEnabled") is not True
            or type(config.get("twapLookbackSeconds")) is not int
            or config["twapLookbackSeconds"] != 60
            or str(market.get("resolutionSource", "")).rstrip("/")
            != "https://data.chain.link/streams/btc-usd-twap-60s-streams"):
        raise ValueError("未支持或未确认的结算规则，仅支持 BTC 5m / Chainlink 60s TWAP")
    events = [event for event in (market.get("events") or [])
              if isinstance(event, dict) and event.get("slug") == slug]
    if len(events) != 1:
        raise MissingPriceToBeat("缺少唯一匹配的市场事件")
    metadata = events[0].get("eventMetadata")
    value = metadata.get("priceToBeat") if isinstance(metadata, dict) else None
    try:
        threshold = float(value)
    except (TypeError, ValueError):
        raise MissingPriceToBeat("接口尚未返回有效的官方 Price to Beat") from None
    if isinstance(value, bool) or not math.isfinite(threshold) or threshold <= 0:
        raise ValueError("官方 Price to Beat 无效")
    return SettlementTerms(threshold, 60)


def observed_integral(samples, start: float, end: float, max_gap: float = 5.0) -> float:
    """Integrate left-held observations, requiring coverage and bounded gaps."""
    if end <= start:
        return 0.0
    points = sorted({timestamp: price for timestamp, price in samples
                     if math.isfinite(timestamp) and math.isfinite(price)
                     and price > 0 and timestamp <= end}.items())
    previous = None
    area = 0.0
    for timestamp, price in points:
        if timestamp <= start:
            previous = (timestamp, price)
            continue
        if previous is None or timestamp - previous[0] > max_gap:
            raise ValueError("TWAP 已发生区间行情缺失或间隔超过5秒")
        area += previous[1] * (timestamp - max(start, previous[0]))
        previous = (timestamp, price)
    if previous is None or end - previous[0] > max_gap:
        raise ValueError("TWAP 已发生区间行情覆盖不足")
    area += previous[1] * (end - max(start, previous[0]))
    return area


def twap_probability(samples, observed_at: float, price: float, end: float,
                     sigma: float, terms: SettlementTerms) -> dict:
    """Conditional average under dS = (current price * sigma) dW, zero drift."""
    remaining = end - observed_at
    if remaining <= 0:
        raise ValueError("等待官方结算，不用本地 TWAP 推断结果")
    lookback = terms.lookback_seconds
    average_start = end - lookback
    known_area = observed_integral(samples, average_start, observed_at)
    future_span = min(remaining, lookback)
    expected = (known_area + price * future_span) / lookback
    variance_time = (remaining - 2 * lookback / 3 if remaining >= lookback
                     else remaining ** 3 / (3 * lookback ** 2))
    deviation = price * sigma * math.sqrt(variance_time)
    if not math.isfinite(deviation) or deviation <= 0:
        raise ValueError("TWAP 波动率无效")
    score = (expected - terms.price_to_beat) / deviation
    probability = 0.5 * (1 + math.erf(score / math.sqrt(2)))
    return {"p_up": probability, "z": score, "expected_twap": expected,
            "twap_stddev": deviation, "known_twap_seconds": max(0.0, lookback - remaining),
            "twap_lookback_seconds": lookback, "observed_at": observed_at}
