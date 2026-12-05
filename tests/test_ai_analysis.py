import asyncio
import json
import time
from datetime import datetime, timezone

import pytest

import config
from execution.risk import OpenPosition
from storage import db
from web import ai_analysis, server


@pytest.fixture
def ledger(tmp_path,monkeypatch):
    monkeypatch.setattr(db,'SQLITE_PATH',str(tmp_path/'analysis.db'))
    monkeypatch.setattr(db,'_conn',None)
    monkeypatch.setattr(config,'AI_ANALYSIS_LOSS_THRESHOLD',200)
    monkeypatch.setattr(config,'AI_ANALYSIS_MODEL','provider-model')
    db.init_schema()
    yield datetime.now(timezone.utc).strftime('%Y-%m-%d')
    db._conn.close()


def position(order_id,mode='paper',cost=250):
    current = time.time()
    pos = OpenPosition(order_id,'private-token','NO',.5,cost*2,current-86400,order_id,current-10,cost)
    db.insert_open(pos,mode,cost)
    return pos


def test_day_uses_realized_fill_and_mode_not_open_time(ledger):
    pos = position('paper')
    db.apply_exit_fill(pos.order_id,'loss',400,0,0,'VALUE_EXIT')
    live = position('live','live')
    db.apply_exit_fill(live.order_id,'live-loss',500,0,0,'SETTLE')
    evidence = ai_analysis.collect(ledger,'paper')
    assert evidence['summary']['net_realized_pnl'] == -200
    assert len(evidence['positions']) == 1
    assert evidence['positions'][0]['remaining_cost'] == 50
    assert 'private-token' not in json.dumps(evidence)
    assert ai_analysis.claim(ledger,'paper',evidence)
    assert not ai_analysis.claim(ledger,'paper',evidence)
    assert not ai_analysis.claim(ledger,'paper',evidence,True)
    db._execute("UPDATE ai_reports SET status='failed'")
    assert ai_analysis.claim(ledger,'paper',evidence,True)


def test_net_loss_not_gross_loss_trigger(ledger):
    pos = position('loss')
    db.apply_exit_fill(pos.order_id,'loss',500,0,0,'SETTLE')
    win = position('win',cost=100)
    db.apply_exit_fill(win.order_id,'win',200,1,0,'SETTLE')
    evidence = ai_analysis.collect(ledger,'paper')
    assert evidence['summary']['gross_loss'] == 250
    assert evidence['summary']['net_realized_pnl'] == -150
    assert not ai_analysis.claim(ledger,'paper',evidence)


def test_audit_allowlist_excludes_credentials():
    result = ai_analysis.safe_audit(dict(api_key='secret',reason='Bearer secret',
        valuation=dict(p_up=.6,private_key='secret'),position=dict(token_id='secret',shares=10)))
    assert 'secret' not in json.dumps(result)
    assert result['valuation']['p_up'] == .6




def test_provider_request_and_complete_report(ledger,monkeypatch):
    monkeypatch.setattr(config,'AI_ANALYSIS_API_KEY','test-secret')
    monkeypatch.setattr(config,'AI_ANALYSIS_BASE_URL','https://cf.api.fan')
    pos = position('paper')
    db.apply_exit_fill(pos.order_id,'loss',500,0,0,'SETTLE')
    ai_analysis.claim(ledger,'paper',ai_analysis.collect(ledger,'paper'))
    row = db._fetchone('SELECT * FROM ai_reports')
    class Content:
        sent = False
        async def read(self,limit):
            if self.sent:
                return b''
            self.sent = True
            return json.dumps({'choices':[{'finish_reason':'stop','message':{'content':'证据不足，建议补采'}}]}).encode()
    class Response:
        status = 200
        content = Content()
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
    class Session:
        def post(self,url,**kwargs):
            assert url == 'https://cf.api.fan/v1/chat/completions'
            assert kwargs['json']['reasoning_effort'] == 'medium'
            assert kwargs['json']['model'] == 'provider-model'
            assert 'test-secret' not in json.dumps(kwargs['json'])
            return Response()
    report = asyncio.run(ai_analysis.generate(Session(),row))
    assert '证据不足' in report and 'SHA-256' in report
    assert 'test-secret' not in report
