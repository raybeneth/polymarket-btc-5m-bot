import pytest

from config import Valuation
from execution import edge, sizing
from execution.confirmation import Confirmation
from execution.risk import OpenPosition, RiskState
from feeds.polymarket_clob import BookLevel, OrderBook
from scripts.entry_validation import diagnose
from storage import db


def test_confirmation_duplicates_gaps_and_time_reversal():
    tracker = Confirmation()
    assert not tracker.observe(100, 100)
    assert not tracker.observe(102, 100)
    assert not tracker.observe(102, 102)
    assert tracker.observe(104, 104)
    assert not tracker.observe(111, 111)
    assert not tracker.observe(110, 110)
    assert not tracker.observe(112, 112)
    assert tracker.observe(114, 114)


def test_exit_confirmation_resets_on_missing_signal_and_partial_fill(monkeypatch):
    monkeypatch.setattr(edge, '_exit_confirmations', {})
    monkeypatch.setattr(edge, 'EDGE_EXIT_CONFIRM_BOOKS', 3)
    monkeypatch.setattr(edge, 'EDGE_EXIT_CONFIRM_SECONDS', 4)
    monkeypatch.setattr(edge, 'FEE_PER_SHARE', 0)
    monkeypatch.setattr(edge, 'EDGE_EXIT_MARGIN', .02)
    monkeypatch.setattr(edge.fair_value, 'check', lambda *args, **kwargs: Valuation(True, '', {'fair': .5}))
    records = []
    monkeypatch.setattr(edge.audit, 'record', lambda *args, **kwargs: records.append(kwargs))
    position = OpenPosition('m', 't', 'YES', .6, 10, 90, 'order', 400, 6)

    def quote(now, bid=.7, risk=False):
        book = OrderBook('t', now, [BookLevel(bid, 5)], [BookLevel(.8, 10)], '.01', 1, False)
        return edge.exit_quote(position, book, now, risk_exit=risk)

    assert quote(100) is None
    assert quote(102) is None
    assert quote(104, .4) is None
    assert quote(106) is None
    assert quote(108) is None
    assert quote(110).shares == 5
    assert records[-1]['confirmation_passed'] is True
    position.shares = 5
    assert quote(112) is None
    assert quote(113, risk=True).shares == 5
    assert quote(114) is None


def test_validation_haircut_and_small_budget_preserve_daily_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(db, 'SQLITE_PATH', str(tmp_path/'sizing.db'))
    monkeypatch.setattr(db, '_conn', None)
    db.init_schema()
    monkeypatch.setattr(sizing, 'get_state', lambda: RiskState(balance=10000))
    for name, value in dict(PAPER_TRADING=True, EDGE_TRADE_BUDGET_USD=300,
                            PAPER_VALIDATION_BUDGET=5, PAPER_VALIDATION_SINGLE_CAP=5,
                            PAPER_VALIDATION_TOTAL_CAP=10, PAPER_VALIDATION_DAILY_CAP=1000,
                            MAX_DAILY_LOSS_USD=1000, RISK_DAILY_FRACTION=.1,
                            PAPER_VALIDATION_MARGIN=.02).items():
        monkeypatch.setattr(sizing, name, value)
    monkeypatch.setattr(sizing, 'probability', lambda *args: None)
    try:
        amount, fair, details = sizing.budget(.8, 'YES', 120, .7)
        assert amount == 5
        assert fair == pytest.approx(.78)
        assert details['daily_limit'] == 1000
        assert sizing.budget(.2, 'NO', 120, .7)[1] == pytest.approx(.78)
        monkeypatch.setattr(sizing, 'PAPER_VALIDATION_MARGIN', float('nan'))
        assert sizing.budget(.8, 'YES', 120, .7)[0] == 0
    finally:
        db._conn.close()


def test_entry_diagnostics_select_before_outcome_and_charge_fee():
    rows = [dict(window_start=0, p_up=.75, yes_bid=.69, yes_ask=.7,
                 no_bid=.29, no_ask=.3, y=0)]
    result = diagnose(rows, .01)
    assert result['policies']['raw']['summary']['n'] == 1
    assert result['policies']['raw']['summary']['mean_settlement_edge'] == pytest.approx(-.71)
    assert result['policies']['buffered']['summary']['n'] == 0
    rows[0]['y'] = 1
    result = diagnose(rows, .01)
    assert result['policies']['raw']['summary']['mean_settlement_edge'] == pytest.approx(.29)
    assert result['policies']['buffered']['summary']['n'] == 0
    assert diagnose(rows, .05)['policies']['raw']['summary']['n'] == 0
