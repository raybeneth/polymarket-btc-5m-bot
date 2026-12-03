import logging
import queue
import sys
from collections import deque

from utils import logger
from web import server


def record(message, event=None, level=logging.INFO):
    result = logging.LogRecord("test", level, "", 0, message, (), None)
    if event is not None:
        result.trading_event = event
    return result


def test_event_filter_hides_startup_and_untagged_errors():
    event_filter = logger.TradingEventFilter()
    assert not event_filter.filter(record("主循环已启动"))
    assert not event_filter.filter(record("Invalid private_key", level=logging.WARNING))
    assert not event_filter.filter(record("EDGE fake text without an event"))
    for event in logger.TRADING_EVENTS:
        assert event_filter.filter(record("trade", event))


def test_check_reports_are_throttled_and_repeat_as_heartbeat(monkeypatch, caplog):
    monkeypatch.setattr(logger, "_check_reports", {})
    clock = {"now": 0.0}
    monkeypatch.setattr(logger.time, "monotonic", lambda: clock["now"])
    with caplog.at_level(logging.INFO, logger="trading"):
        logger.log_entry_check("market", "waiting", "积累行情 1/30")
        clock["now"] = 2
        logger.log_entry_check("market", "waiting", "积累行情 3/30")
        clock["now"] = 30
        logger.log_entry_check("market", "waiting", "积累行情 20/30")
        clock["now"] = 36
        logger.log_entry_check("market", "passed", "检查通过")
    assert len(caplog.records) == 3
    assert all(entry.trading_event == "CHECK" for entry in caplog.records)


def test_check_events_reach_web_and_restored_history(monkeypatch):
    monkeypatch.setattr(server, "_log_buffer", deque(maxlen=300))
    monkeypatch.setattr(server, "_log_db_queue", queue.Queue())
    server.WebLogHandler().handle(record("波动率历史不足", "CHECK"))
    server.preload_logs(["21:08:47  [I] [CHECK] 暂无可评估市场"])
    assert len(server._log_buffer) == 2
    assert all("[CHECK]" in line for line in server._log_buffer)


def test_web_handler_and_history_only_include_trading_events(monkeypatch):
    monkeypatch.setattr(server, "_log_buffer", deque(maxlen=300))
    monkeypatch.setattr(server, "_log_db_queue", queue.Queue())
    handler = server.WebLogHandler()
    handler.handle(record("主循环已启动"))
    handler.handle(record("Invalid private_key", level=logging.WARNING))
    handler.handle(record("fair=0.65 edge=+0.09", "SIGNAL"))
    assert len(server._log_buffer) == 1
    assert "[SIGNAL]" in server._log_buffer[0]
    assert server._log_db_queue.qsize() == 1
    server.preload_logs([
        "21:08:45  [I] SQLite 表已就绪",
        "21:08:46  [W] Invalid private_key",
        "21:08:47  [I] [OPEN] YES 10 shares",
    ])
    assert len(server._log_buffer) == 2
    assert "[OPEN]" in server._log_buffer[0]


def test_noise_goes_only_to_error_file_and_trade_reaches_console(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(logger, "LOG_LEVEL", "INFO")
    monkeypatch.setattr(logger, "LOG_DEBUG_MODULES", [])
    root = logging.getLogger()
    prior_handlers, prior_level = root.handlers[:], root.level
    prior_hook = sys.excepthook
    noisy_levels = {name: logging.getLogger(name).level for name in logger._NOISY_LOGGERS}
    root.handlers = []
    try:
        logger.setup_logging()
        root.info("SQLite 表已就绪")
        root.warning("Invalid private_key")
        root.info("YES edge=+0.09", extra={"trading_event": "SIGNAL"})
        for handler in root.handlers:
            handler.flush()
        console = capsys.readouterr().err
        activity = (tmp_path / "bot.log").read_text()
        errors = (tmp_path / "errors.log").read_text()
        assert "[SIGNAL]" in console and "[SIGNAL]" in activity
        assert "SQLite" not in console + activity + errors
        assert "Invalid private_key" not in console + activity
        assert "Invalid private_key" in errors
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers = prior_handlers
        root.setLevel(prior_level)
        sys.excepthook = prior_hook
        for name, level in noisy_levels.items():
            logging.getLogger(name).setLevel(level)


def test_trade_backups_emit_open_close_and_settlement(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(logger, "POSITION_LOG_FILE", str(tmp_path / "positions.log"))
    with caplog.at_level(logging.INFO, logger="trading"):
        logger.log_position_open("order", "market", "YES", 0.5, 10, "模拟", 0.08)
        logger.log_position_close("order", "market", "YES", 0.5, 0.6, 10, 1, "VALUE_EXIT", "模拟")
        logger.log_position_close("order2", "market2", "NO", 0.5, 1, 10, 5, "DOWN(SETTLE)", "实盘")
    assert [entry.trading_event for entry in caplog.records] == ["OPEN", "CLOSE", "SETTLE"]
