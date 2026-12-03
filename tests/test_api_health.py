import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from web import health


@pytest.mark.parametrize("elapsed,status,expected", [
    (0.2, 200, "ok"),
    (1.2, 200, "slow"),
    (1.0, 200, "slow"),
    (0.2, 503, "error"),
])
def test_probe_latency_and_http_failure(monkeypatch, elapsed, status, expected):
    ticks = iter([10, 10 + elapsed])
    monkeypatch.setattr(health.time, "perf_counter", lambda: next(ticks))
    response = MagicMock(status=status)
    response.read = AsyncMock(return_value=b"123")
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get.return_value = context
    result = asyncio.run(health.probe(session, ("test", "Test", "https://example.com")))
    assert result["status"] == expected
    assert result["latency_ms"] == round(elapsed * 1000)
    assert result["checked_at"] > 0
    assert session.get.call_args.kwargs["timeout"].total == 5


@pytest.mark.parametrize("error,detail", [
    (asyncio.TimeoutError(), "超时（5 秒）"),
    (OSError("unreachable"), "连接失败"),
])
def test_probe_network_failure(error, detail):
    session = MagicMock()
    session.get.side_effect = error
    result = asyncio.run(health.probe(session, ("test", "Test", "https://example.com")))
    assert result["status"] == "error"
    assert result["detail"] == detail
    assert result["latency_ms"] is None


def test_probe_preserves_cancellation():
    session = MagicMock()
    session.get.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(health.probe(session, ("test", "Test", "https://example.com")))
