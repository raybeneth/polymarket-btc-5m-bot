import asyncio
import json
import time
from types import SimpleNamespace
import pytest
from storage import db
from execution import sizing, audit, edge
from execution.risk import RiskState, OpenPosition
from feeds import polymarket_clob as pc
from filters.settlement import SettlementTerms, MissingPriceToBeat
from filters import calibration


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'SQLITE_PATH', str(tmp_path/'risk.db'))
    monkeypatch.setattr(db, '_conn', None)
    db.init_schema()
    monkeypatch.setattr(sizing, 'PAPER_TRADING', True)
    monkeypatch.setattr(sizing, 'EDGE_TRADE_BUDGET_USD', 300)
    monkeypatch.setattr(sizing, 'PAPER_VALIDATION_BUDGET', 5)
    monkeypatch.setattr(sizing, 'RISK_DAILY_FRACTION', .02)
    monkeypatch.setattr(sizing, 'RISK_SINGLE_FRACTION', .005)
    monkeypatch.setattr(sizing, 'RISK_TOTAL_FRACTION', .01)
    monkeypatch.setattr(sizing, 'probability', lambda *args: None)
    state = RiskState(balance=10000)
    monkeypatch.setattr(sizing, 'get_state', lambda: state)
    yield state
    db._conn.close()


def test_missing_terms_survive_restart_but_conflict_latches(monkeypatch):
    payload={'conditionId':'m','slug':'btc-updown-5m-300'}
    async def good(*args): return SettlementTerms(100,60)
    monkeypatch.setattr(pc,'_query_settlement_terms',good)
    assert asyncio.run(pc._fetch_settlement_terms(None,payload,300)).price_to_beat==100
    db._conn.close(); db._conn=None
    async def missing(*args): raise MissingPriceToBeat('missing')
    monkeypatch.setattr(pc,'_query_settlement_terms',missing)
    assert asyncio.run(pc._fetch_settlement_terms(None,payload,300)).price_to_beat==100
    async def changed(*args): return SettlementTerms(101,60)
    monkeypatch.setattr(pc,'_query_settlement_terms',changed)
    with pytest.raises(ValueError,match='冲突'):
        asyncio.run(pc._fetch_settlement_terms(None,payload,300))
    monkeypatch.setattr(pc,'_query_settlement_terms',good)
    with pytest.raises(ValueError,match='冲突'):
        asyncio.run(pc._fetch_settlement_terms(None,payload,300))
    monkeypatch.setattr(pc,'_query_settlement_terms',missing)
    with pytest.raises(ValueError):
        asyncio.run(pc._fetch_settlement_terms(None,payload,300))


def test_paper_limits_and_no_fabricated_cash(isolated):
    assert sizing.budget(.8,'YES',120,.7)[0]==5
    isolated.balance=0
    assert sizing.budget(.8,'YES',120,.7)[0]==0


def test_exposure_and_daily_cap(isolated,monkeypatch):
    monkeypatch.setattr(sizing,'probability',lambda *args: {'p_up':.9,'margin':.02,'version':1})
    amount,_,_=sizing.budget(.9,'YES',120,.7)
    assert amount==50
    isolated.open_positions=[OpenPosition('m','t','YES',.5,190,time.time(),'o',usd_size=95)]
    isolated.balance=9905
    assert sizing.budget(.9,'YES',120,.7)[0]==5
    isolated.daily_pnl=-200
    assert sizing.budget(.9,'YES',120,.7)[0]==0


def test_live_requires_validated_probability(isolated,monkeypatch):
    monkeypatch.setattr(sizing,'PAPER_TRADING',False)
    assert sizing.budget(.9,'YES',120,.7,cash=10000)[0]==0
    monkeypatch.setattr(sizing,'probability',lambda *args: {'p_up':.9,'margin':.02,'version':1})
    assert sizing.budget(.9,'YES',120,.7,cash=10000)[0]==50
    assert sizing.budget(.9,'NO',120,.7,cash=10000)[0]==0


def test_audit_reproduces_exit_threshold(monkeypatch):
    monkeypatch.setattr(edge, 'EDGE_EXIT_CONFIRM_BOOKS', 1)
    monkeypatch.setattr(edge, 'EDGE_EXIT_CONFIRM_SECONDS', 0)
    monkeypatch.setattr(edge, '_exit_confirmations', {})
    from feeds.polymarket_clob import OrderBook,BookLevel
    from config import Valuation
    now=time.time()
    pos=OpenPosition('m','t','YES',.7,10,now-10,'o',now+100,7)
    book=OrderBook('t',now,[BookLevel(.7,20)],[BookLevel(.71,20)],'0.01',1,False)
    calls=[]
    def value(*args,**kwargs):
        calls.append(1);return Valuation(True,'ok',{'fair':.6,'start':100,'p_up':.6})
    monkeypatch.setattr(edge.fair_value,'check',value)
    monkeypatch.setattr(edge,'FEE_PER_SHARE',.01)
    monkeypatch.setattr(edge,'EDGE_EXIT_MARGIN',.02)
    quote=edge.exit_quote(pos,book,now,decision_id='d')
    row=db._fetchone("SELECT payload FROM decision_audit WHERE decision_id='d'")
    payload=json.loads(row[0])
    assert len(calls)==1
    assert quote.limit==payload['minimum_sell_price']==.63
    assert payload['quote']['average']==.7
    assert payload['position']['order_id']=='o'


def test_calibration_missing_expired_or_unqualified_fails_closed(tmp_path,monkeypatch):
    path=tmp_path/'cal.json'
    monkeypatch.setattr(calibration,'CALIBRATION_PATH',str(path))
    assert calibration.probability(.8,120) is None
    now=time.time()
    artifact={'version':1,'model':calibration.MODEL,'trained_at':now-100,
              'test_end':now-50,'expires_at':now+50,
              'groups':{'early':{'a':0,'b':1,'margin':.05,'qualified':False}}}
    path.write_text(json.dumps(artifact));assert calibration.probability(.8,120) is None
    artifact['groups']['early']['qualified']=True
    path.write_text(json.dumps(artifact));assert calibration.probability(.8,120) is None
    assert calibration.probability(.8,120,now+100) is None
