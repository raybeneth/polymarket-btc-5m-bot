import asyncio
import time
from types import SimpleNamespace

import pytest

import main
from config import Valuation
from execution import edge, order_manager
from execution.risk import OpenPosition, RiskState
from feeds.polymarket_clob import BookLevel, OrderBook


@pytest.fixture
def setup(monkeypatch, tmp_path):
    now = time.time()
    from execution import sizing
    from storage import db
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "execution.db"))
    monkeypatch.setattr(db, "_conn", None)
    db.init_schema()
    monkeypatch.setattr(sizing, "get_state", lambda: RiskState(balance=10000))
    monkeypatch.setattr(sizing, "PAPER_TRADING", True)
    monkeypatch.setattr(sizing, "EDGE_TRADE_BUDGET_USD", 5.0)
    monkeypatch.setattr(sizing, "PAPER_VALIDATION_BUDGET", 5.0)
    monkeypatch.setattr(sizing, "probability", lambda *args: None)
    monkeypatch.setattr(edge, "EDGE_TRADE_BUDGET_USD", 5.0)
    monkeypatch.setattr(order_manager, "EDGE_TRADE_BUDGET_USD", 5.0)
    monkeypatch.setattr(edge, "FEE_PER_SHARE", 0.01)
    monkeypatch.setattr(order_manager, "FEE_PER_SHARE", 0.01)
    monkeypatch.setattr(edge, "FAIR_VALUE_MIN_EDGE", 0.03)
    monkeypatch.setattr(order_manager, "FAIR_VALUE_MIN_EDGE", 0.03)
    monkeypatch.setattr(edge, "EDGE_EXIT_MARGIN", 0.02)
    monkeypatch.setattr(edge, "EDGE_EXIT_CONFIRM_BOOKS", 1)
    monkeypatch.setattr(edge, "EDGE_EXIT_CONFIRM_SECONDS", 0)
    monkeypatch.setattr(edge, "_exit_confirmations", {})
    monkeypatch.setattr(sizing, "PAPER_VALIDATION_MARGIN", 0.02)
    probability = {"up": 0.65, "valid": True}

    def valuation(end, side, ask, **kwargs):
        assert kwargs["market_id"] == "market"
        fair = probability["up"] if side == "YES" else 1 - probability["up"]
        return Valuation(probability["valid"], "test", {
            "p_up": probability["up"], "fair": fair, "source": "chainlink"})

    monkeypatch.setattr(edge.fair_value, "check", valuation)
    market = SimpleNamespace(market_id="market", end_timestamp=now + 180)
    return now, market, probability


def book(now, token="yes", asks=((0.50, 100),), bids=((0.49, 100),), tick="0.01"):
    return OrderBook(token, now, [BookLevel(*level) for level in bids],
                     [BookLevel(*level) for level in asks], tick, 1.0, False)


def position(now, shares=8):
    return OpenPosition("market", "yes", "YES", 0.51, shares, now - 10,
                        "order", now + 180, 0.51 * shares)


def test_vwap_consumes_multiple_levels_and_caps_all_in_budget(setup):
    now, _, _ = setup
    quote = edge.buy_quote(book(now, asks=((0.50, 2), (0.55, 20))), 0.65, 5, now)
    assert quote.limit == pytest.approx(0.61)
    assert quote.average == pytest.approx((2 * 0.50 + (quote.shares - 2) * 0.55) / quote.shares)
    assert quote.shares * (quote.limit + 0.01) <= 5
    assert quote.average > 0.50


def test_thin_cheap_level_cannot_hide_expensive_depth(setup):
    now, _, _ = setup
    assert edge.buy_quote(book(now, asks=((0.50, 1), (0.62, 100))), 0.65, 5, now) is None


@pytest.mark.parametrize("tick", ["0.01", "0.001", "0.0001"])
def test_buy_cap_always_rounds_down(setup, tick):
    now, _, _ = setup
    quote = edge.buy_quote(book(now, tick=tick), 0.6578, 5, now)
    assert quote.limit <= 0.6578 - 0.01 - 0.03 + 1e-12


@pytest.mark.parametrize("invalid", ["stale", "wide", "minimum", "no_bid", "no_tick", "neg_risk"])
def test_execution_constraints_fail_closed(setup, invalid):
    now, _, _ = setup
    current = book(now)
    if invalid == "stale":
        current.fetched_at -= 10
    elif invalid == "wide":
        current.bids = [BookLevel(0.1, 100)]
    elif invalid == "minimum":
        current.min_order_size = 100
    elif invalid == "no_bid":
        current.bids = []
    elif invalid == "no_tick":
        current.tick_size = None
    else:
        current.neg_risk = True
    assert edge.buy_quote(current, 0.65, 5, now) is None


def test_selects_no_from_settlement_probability(setup):
    now, market, probability = setup
    probability["up"] = 0.35
    decision = edge.entry_decision(market, book(now), book(now, "no"))
    assert decision.side == "NO"
    assert decision.trade_size_usd == 5
    assert decision.net_edge == pytest.approx(0.65 - 0.02 - 0.5 - 0.01)


def test_compares_both_sides_net_edge(setup):
    now, market, _ = setup
    decision = edge.entry_decision(
        market, book(now), book(now, "no", asks=((0.15, 100),), bids=((0.14, 100),)))
    assert decision.side == "NO"


def test_no_trade_without_valid_valuation_or_edge(setup):
    now, market, probability = setup
    probability["valid"] = False
    assert edge.entry_decision(market, book(now), book(now, "no")) is None
    probability.update(valid=True, up=0.5)
    assert edge.entry_decision(market, book(now), book(now, "no")) is None


def test_entry_checks_explain_both_sides_without_changing_decision(setup):
    now, market, _ = setup
    checks = []
    decision = edge.entry_decision(market, book(now), book(now, "no"), checks)
    assert decision.side == "YES"
    assert [code for code, _ in checks] == ["probability", "YES:passed", "NO:edge_depth"]
    assert "上涨(YES)=65.00%" in checks[0][1]
    assert "下跌(NO)=35.00%" in checks[0][1]
    assert "净edge=" in checks[1][1]
    assert "限价=" in checks[2][1]


def test_probabilities_reported_even_without_entry_edge(setup):
    now, market, probability = setup
    probability["up"] = 0.5
    checks = []
    assert edge.entry_decision(market, book(now), book(now, "no"), checks) is None
    assert checks[0] == ("probability", "模型结算概率：上涨(YES)=50.00%，下跌(NO)=50.00%")


def test_entry_checks_explain_missing_valuation(setup):
    now, market, probability = setup
    probability["valid"] = False
    checks = []
    assert edge.entry_decision(market, book(now), book(now, "no"), checks) is None
    assert checks == [("valuation", "test")]


def test_main_executes_without_entry_timing_band_and_deduplicates(setup, monkeypatch):
    now, market, _ = setup
    market.end_timestamp = now + 240
    state = RiskState(balance=100)
    monkeypatch.setattr(main, "get_state", lambda: state)
    monkeypatch.setattr(main, "_traded_markets", set())
    monkeypatch.setattr(main.web_server, "is_trading_paused", lambda: False)
    monkeypatch.setattr(main.snapshot, "record", lambda *args: None)
    calls = []

    async def books(*args):
        return book(now), book(now, "no")

    async def execute(decision):
        calls.append(decision)
        return True

    monkeypatch.setattr(main, "fetch_both_books", books)
    monkeypatch.setattr(main.order_manager, "execute", execute)
    asyncio.run(main.evaluate_market(None, market))
    asyncio.run(main.evaluate_market(None, market))
    assert len(calls) == 1
    assert calls[0].trade_size_usd == 5


def test_exit_uses_full_position_depth_and_net_value(setup):
    now, _, _ = setup
    pos = position(now)
    current = book(now, bids=((0.70, 2), (0.69, 20)), asks=((0.71, 100),))
    quote = edge.exit_quote(pos, current, now)
    assert quote is not None
    assert quote.limit >= 0.65 + 0.01 + 0.02 - 1e-12
    assert quote.average == pytest.approx((2 * 0.70 + 6 * 0.69) / 8)
    current.bids = [BookLevel(0.70, 2), BookLevel(0.66, 100)]
    current.fetched_at = now + 1
    assert edge.exit_quote(pos, current, now + 1).shares == 2


def test_last_thirty_seconds_does_not_force_sale(setup):
    now, _, _ = setup
    pos = position(now)
    pos.market_end_ts = now + 10
    assert edge.exit_quote(pos, book(now), now) is None


def test_account_risk_can_exit_without_model(setup):
    now, _, probability = setup
    probability["valid"] = False
    pos = position(now)
    assert edge.exit_quote(pos, book(now), now) is None
    assert edge.exit_quote(pos, book(now), now, risk_exit=True) is not None
    assert edge.exit_quote(pos, book(now, bids=()), now, risk_exit=True) is None


def test_execute_rejects_stale_or_over_budget_decisions(setup):
    now, market, _ = setup
    decision = edge.entry_decision(market, book(now), book(now, "no"))
    assert order_manager._entry_valid(decision)
    decision.evaluated_at -= 10
    assert not order_manager._entry_valid(decision)
    decision.evaluated_at = now
    decision.shares = 100
    assert not order_manager._entry_valid(decision)


def test_account_constraints_remain_active(monkeypatch):
    from execution import risk
    state = RiskState(balance=4)
    assert not state.can_trade(5)[0]
    state.balance = 100
    state.daily_pnl = -risk.MAX_DAILY_LOSS_USD
    assert not state.can_trade(5)[0]
    state.daily_pnl = 0
    state.open_positions = [position(time.time())] * risk.MAX_CONCURRENT_POSITIONS
    assert not state.can_trade(5)[0]


def test_refresh_rejects_price_move_that_consumes_edge(setup, monkeypatch):
    import feeds.polymarket_clob as clob
    now, market, _ = setup
    decision = edge.entry_decision(market, book(now), book(now, "no"))

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    async def fetch(*args):
        return book(now, asks=((0.63, 100),), bids=((0.62, 100),))

    monkeypatch.setattr(clob, "create_session", Session)
    monkeypatch.setattr(clob, "fetch_order_book", fetch)
    assert not asyncio.run(order_manager._refresh_entry(decision))


@pytest.fixture
def execution_env(setup, monkeypatch):
    now, market, probability = setup
    state = RiskState(balance=100)
    monkeypatch.setattr(order_manager, "get_state", lambda: state)
    monkeypatch.setattr(order_manager, "_pending_exits", {})
    order_manager.db.get_or_init_balance(100)
    for name in ("log_trade", "log_position_open", "log_position_close"):
        monkeypatch.setattr(order_manager, name, lambda *args, **kwargs: None)
    return now, market, probability, state


def test_paper_execution_accounts_for_vwap_and_fee(execution_env, monkeypatch):
    now, market, _, state = execution_env
    decision = edge.entry_decision(market, book(now, asks=((0.50, 2), (0.55, 20))), book(now, "no"))

    async def refresh(candidate, **kwargs):
        return True

    monkeypatch.setattr(order_manager, "_refresh_entry", refresh)
    monkeypatch.setattr(order_manager, "PAPER_TRADING", True)
    assert asyncio.run(order_manager.execute(decision))
    pos = state.open_positions[0]
    assert pos.entry_price == pytest.approx(decision.entry_price + 0.01)
    assert pos.shares == decision.shares
    assert pos.usd_size <= 5
    assert state.balance == pytest.approx(100 - pos.usd_size)


def test_live_entry_submits_edge_cap_without_fixed_slippage(execution_env, monkeypatch):
    now, market, _, state = execution_env
    decision = edge.entry_decision(market, book(now), book(now, "no"))
    submitted = []

    class Client:
        async def place_limit_order(self, **kwargs):
            submitted.append(kwargs)
            return SimpleNamespace(ok=True, order_id="live-order")

        async def get_order(self, **kwargs):
            return SimpleNamespace(status='matched', size_matched=decision.shares)

    async def balance():
        return 100

    async def client():
        return Client()

    async def refresh(candidate, **kwargs):
        return True

    async def fill(*args):
        return 0.55, decision.shares

    monkeypatch.setattr(order_manager, "PAPER_TRADING", False)
    monkeypatch.setattr(order_manager, "EDGE_FEES_CONFIGURED", True)
    monkeypatch.setattr(order_manager, "get_funder_onchain_balance_usdc", balance)
    monkeypatch.setattr(order_manager, "_get_clob_client", client)
    monkeypatch.setattr(order_manager, "_refresh_entry", refresh)
    monkeypatch.setattr(order_manager, "_wait_for_fill", fill)
    assert asyncio.run(order_manager.execute(decision))
    assert submitted[0]["price"] == decision.limit_price
    assert submitted[0]["size"] == decision.shares
    assert state.open_positions[0].entry_price == pytest.approx(0.56)
    assert state.open_positions[0].usd_size <= 5


def test_live_entry_requires_explicit_fee_configuration(execution_env, monkeypatch):
    now, market, _, state = execution_env
    decision = edge.entry_decision(market, book(now), book(now, "no"))
    monkeypatch.setattr(order_manager, "PAPER_TRADING", False)
    monkeypatch.setattr(order_manager, "EDGE_FEES_CONFIGURED", False)
    assert not asyncio.run(order_manager.execute(decision))
    assert not state.open_positions


def test_paper_value_exit_records_bid_vwap_minus_fee(execution_env, monkeypatch):
    import feeds.polymarket_clob as clob
    now, _, _, state = execution_env
    state.open_positions = [position(now)]
    state.balance = 100 - state.open_positions[0].usd_size
    order_manager.db.open_with_balance(state.open_positions[0], 'paper', state.open_positions[0].usd_size)

    async def fetch(*args):
        return book(now, bids=((0.70, 2), (0.69, 20)), asks=((0.71, 100),))

    monkeypatch.setattr(clob, "fetch_order_book", fetch)
    monkeypatch.setattr(order_manager, "PAPER_TRADING", True)
    asyncio.run(order_manager.check_early_exits(None))
    assert not state.open_positions
    assert state.daily_pnl == pytest.approx((2 * 0.70 + 6 * 0.69) - 8 * (0.01 + 0.51))
    assert state.balance == pytest.approx(100 + state.daily_pnl)


def test_live_exit_is_bounded_fok_and_only_closes_after_fill(execution_env, monkeypatch):
    now, _, _, state = execution_env
    pos = position(now)
    state.open_positions = [pos]
    order_manager.db.insert_open(pos, 'live', pos.usd_size)
    submitted = []
    status = {"value": "live"}

    class Client:
        async def place_market_order(self, **kwargs):
            submitted.append(kwargs)
            return SimpleNamespace(ok=True, order_id="sell-order")

        async def get_order(self, **kwargs):
            matched = status["value"] == "matched"
            return SimpleNamespace(status=status["value"], size_matched=8 if matched else 0, price=0.68)

        async def list_account_trades(self, **kwargs):
            if status['value'] == 'matched':
                yield SimpleNamespace(id='trade-1', taker_order_id='sell-order', status='CONFIRMED', size=8, price=.70)

    async def client():
        return Client()

    monkeypatch.setattr(order_manager, "_get_clob_client", client)

    async def run():
        await order_manager._submit_exit(state, pos, "VALUE_EXIT", 0.68)
        await order_manager._poll_pending_exits(state)
        assert state.open_positions == [pos]
        status["value"] = "matched"
        await order_manager._poll_pending_exits(state)

    asyncio.run(run())
    assert submitted == [{"token_id": "yes", "min_price": 0.68,
                          "shares": 8, "side": "SELL", "order_type": "FOK"}]
    assert not state.open_positions
    assert state.daily_pnl == pytest.approx((0.70 - 0.01 - 0.51) * 8)


def test_expired_position_with_pending_exit_cannot_double_settle(execution_env, monkeypatch):
    import feeds.polymarket_clob as clob
    now, _, _, state = execution_env
    pos = position(now)
    pos.market_end_ts = now - 100
    state.open_positions = [pos]
    order_manager._pending_exits[pos.order_id] = {}

    async def outcome(*args):
        raise AssertionError("Pending sell must be reconciled before settlement")

    monkeypatch.setattr(clob, "fetch_market_outcome", outcome)
    asyncio.run(order_manager.resolve_expired_positions(object()))
    assert state.open_positions == [pos]


def test_rejected_sell_keeps_position_and_allows_later_revaluation(execution_env, monkeypatch):
    now, _, _, state = execution_env
    pos = position(now)
    state.open_positions = [pos]

    class Client:
        async def place_market_order(self, **kwargs):
            return SimpleNamespace(ok=False, code="FOK", message="no liquidity")

    async def client():
        return Client()

    monkeypatch.setattr(order_manager, "_get_clob_client", client)
    asyncio.run(order_manager._submit_exit(state, pos, "VALUE_EXIT", 0.68))
    assert state.open_positions == [pos]
    assert not order_manager._pending_exits
