import asyncio
import time
from types import SimpleNamespace

import pytest

from execution import edge, order_manager, sizing
from execution.risk import OpenPosition, RiskState
from feeds.polymarket_clob import BookLevel, OrderBook
from storage import db


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'SQLITE_PATH', str(tmp_path/'ledger.db'))
    monkeypatch.setattr(db, '_conn', None)
    monkeypatch.setattr(order_manager, '_pending_exits', {})
    db.init_schema()
    db.get_or_init_balance(100)
    position = OpenPosition('market','token','YES',.6,10,time.time()-10,'buy',time.time()+100,6)
    db.open_with_balance(position,'paper',6)
    state = RiskState(balance=94,open_positions=[position])
    monkeypatch.setattr(order_manager,'get_state',lambda: state)
    yield state,position
    db._conn.close()


def test_multiple_exits_restart_duplicate_and_settlement(ledger):
    state,position = ledger
    assert order_manager._commit_exit(state,position,'fill1',4,.8,.04,'VALUE_EXIT') == pytest.approx(.76)
    assert position.shares == 6 and position.usd_size == pytest.approx(3.6)
    assert state.balance == pytest.approx(97.16)
    assert state.wins_today == 0
    assert db.get_stats()['total_pnl'] == pytest.approx(.76)
    assert order_manager._commit_exit(state,position,'fill1',4,.8,.04,'VALUE_EXIT') is None
    db._conn.close()
    db._conn = None
    db.init_schema()
    restored = db.load_open_positions()[0]
    assert restored.shares == 6 and restored.realized_pnl == pytest.approx(.76)
    state.open_positions = [restored]
    order_manager._commit_exit(state,restored,'fill2',2,.3,.02,'VALUE_EXIT')
    order_manager._commit_exit(state,restored,'settle',4,1,0,'SETTLE')
    assert not state.open_positions
    assert state.balance == pytest.approx(101.74)
    assert db.get_or_init_balance(100) == pytest.approx(state.balance)
    assert state.daily_pnl == pytest.approx(1.74)
    assert state.daily_losses == pytest.approx(.62)
    assert state.wins_today == 1
    row = db._fetchone("SELECT * FROM positions WHERE order_id='buy'")
    assert row['shares'] == 10 and row['usd_size'] == 6
    assert row['remaining_shares'] == 0 and row['pnl'] == pytest.approx(1.74)
    assert row['exit_price'] == pytest.approx(.774)
    assert db.realized_curve()[-1]['v'] == pytest.approx(1.74)


def test_fill_rolls_back_cash_and_inventory_together(ledger):
    state,position = ledger
    db._execute("CREATE TRIGGER fail_cash BEFORE UPDATE ON account_state BEGIN SELECT RAISE(ABORT,'cash failure'); END")
    with pytest.raises(Exception,match='cash failure'):
        order_manager._commit_exit(state,position,'fill',4,.8,0,'VALUE_EXIT')
    assert position.shares == 10 and state.balance == 94
    assert db._fetchone('SELECT COUNT(*) FROM position_fills')[0] == 0
    assert db.load_open_positions()[0].shares == 10


def test_oversell_and_invalid_fill_do_not_mutate(ledger):
    _,position = ledger
    for shares,price,fee in ((11,.8,0),(1,float('nan'),0),(1,.8,-1)):
        with pytest.raises(ValueError):
            db.apply_exit_fill(position.order_id,'bad',shares,price,fee,'VALUE_EXIT')
    assert db.load_open_positions()[0].shares == 10


def test_daily_pnl_uses_fill_date_not_open_date(ledger):
    _,position = ledger
    db._execute('UPDATE positions SET opened_at=?',(time.time()-86400,))
    db.apply_exit_fill(position.order_id,'old',2,.3,0,'VALUE_EXIT',ts=time.time()-86400)
    db.apply_exit_fill(position.order_id,'new',2,.8,0,'VALUE_EXIT')
    stats = db.get_stats()
    assert stats['total_pnl'] == pytest.approx(-.2)
    assert stats['today_pnl'] == pytest.approx(.4)
    assert stats['today_trades'] == 0 and stats['today_gross_loss'] == 0


def test_migration_keeps_legacy_closed_pnl_and_open_cost(ledger):
    db._execute("INSERT INTO positions(order_id,market_id,token_id,side,mode,status,entry_price,shares,usd_size,opened_at,closed_at,exit_price) "
                "VALUES ('old','old','t','NO','paper','CLOSED',.2,20,4,1,2,1)")
    for column in ('remaining_shares','remaining_cost','realized_pnl'):
        db._execute(f'ALTER TABLE positions DROP COLUMN {column}')
    db.init_schema()
    db.init_schema()
    assert db.get_stats()['total_pnl'] == 16
    assert db.load_open_positions()[0].usd_size == 6


def test_minimum_and_quantity_precision(monkeypatch):
    now = time.time()
    position = OpenPosition('m','t','YES',.6,10,now,'o',now+100,6)
    book = OrderBook('t',now,[BookLevel(.8,4.999)],[BookLevel(.9,10)],'.01',5,False)
    assert edge._exit_quote(position,book,now,risk_exit=True,details={}) is None
    book.min_order_size = 1
    assert edge._exit_quote(position,book,now,risk_exit=True,details={}).shares == 4.99


def test_validation_budget_cannot_expand_with_old_200_setting(ledger,monkeypatch):
    state,_ = ledger
    state.open_positions = []
    state.balance = 10000
    monkeypatch.setattr(sizing,'get_state',lambda: state)
    monkeypatch.setattr(sizing,'PAPER_TRADING',True)
    monkeypatch.setattr(sizing,'PAPER_VALIDATION_BUDGET',200)
    monkeypatch.setattr(sizing,'PAPER_VALIDATION_DAILY_CAP',20)
    monkeypatch.setattr(sizing,'PAPER_VALIDATION_SINGLE_CAP',5)
    monkeypatch.setattr(sizing,'PAPER_VALIDATION_TOTAL_CAP',10)
    monkeypatch.setattr(sizing,'probability',lambda *args: None)
    assert sizing.budget(.8,'YES',120,.6)[0] == 5
    state.daily_pnl = 10
    state.daily_losses = 19
    assert sizing.budget(.8,'YES',120,.6)[0] == 1
    db.reserve_entry('pending',5,'market')
    assert sizing.budget(.8,'YES',120,.6)[0] == 0


def test_live_partial_fill_cancel_restart_and_duplicate(ledger,monkeypatch):
    state,position = ledger
    db._execute("UPDATE positions SET mode='live'")
    status = {'value':'live','matched':2}
    submitted = []
    class Client:
        async def place_market_order(self,**kwargs):
            submitted.append(kwargs)
            return SimpleNamespace(ok=True,order_id='sell')
        async def get_order(self,**kwargs):
            return SimpleNamespace(status=status['value'],size_matched=status['matched'],price=.65)
        async def list_account_trades(self,**kwargs):
            yield SimpleNamespace(id='trade1',taker_order_id='sell',status='CONFIRMED',size=2,price=.8)
        async def cancel_order(self,**kwargs):
            status['value'] = 'cancelled'
    async def client():
        return Client()
    monkeypatch.setattr(order_manager,'_get_clob_client',client)
    monkeypatch.setattr(order_manager,'FEE_PER_SHARE',.01)
    async def run():
        await order_manager._submit_exit(state,position,'VALUE_EXIT',.65,shares=4)
        await order_manager._submit_exit(state,position,'VALUE_EXIT',.65,shares=4)
        await order_manager._poll_pending_exits(state)
        assert position.shares == 8
        assert state.daily_pnl == pytest.approx(.38)
        order_manager.restore_pending_exits(state)
        await order_manager._poll_pending_exits(state)
        assert position.shares == 8
        status['value'] = 'cancelled'
        await order_manager._poll_pending_exits(state)
        assert not order_manager._pending_exits
    asyncio.run(run())
    assert len(submitted) == 1 and submitted[0]['shares'] == 4
    assert submitted[0]['order_type'] == 'FOK'
    assert db.load_pending_exits() == {}


def test_unknown_submission_survives_restart_and_blocks_settlement(ledger,monkeypatch):
    state,position = ledger
    class Client:
        async def place_market_order(self,**kwargs):
            raise TimeoutError('unknown')
    async def client():
        return Client()
    monkeypatch.setattr(order_manager,'_get_clob_client',client)
    async def run():
        await order_manager._submit_exit(state,position,'VALUE_EXIT',.7,shares=4)
        order_manager.restore_pending_exits(state)
        assert order_manager._pending_exits['buy']['sell_order_id'] is None
        position.market_end_ts = time.time()-100
        await order_manager.resolve_expired_positions(object())
        assert position.shares == 10
    asyncio.run(run())


def test_cancel_does_not_release_unconfirmed_matched_shares(ledger,monkeypatch):
    state,position = ledger
    confirmed = {'value':False}
    class Client:
        async def place_market_order(self,**kwargs):
            return SimpleNamespace(ok=True,order_id='sell')
        async def get_order(self,**kwargs):
            return SimpleNamespace(status='cancelled',size_matched=2)
        async def list_account_trades(self,**kwargs):
            yield SimpleNamespace(id='late',taker_order_id='sell',status='CONFIRMED' if confirmed['value'] else 'MATCHED',
                                  size=2,price=.7)
    async def client():
        return Client()
    monkeypatch.setattr(order_manager,'_get_clob_client',client)
    async def run():
        await order_manager._submit_exit(state,position,'VALUE_EXIT',.65,shares=4)
        await order_manager._poll_pending_exits(state)
        assert position.shares == 10 and 'buy' in order_manager._pending_exits
        confirmed['value'] = True
        await order_manager._poll_pending_exits(state)
        assert position.shares == 8 and not order_manager._pending_exits
    asyncio.run(run())
