import gzip
import hashlib
import json
import sqlite3
import time
from pathlib import Path

import pytest

from filters import calibration
from scripts.calibration_report import build
from scripts.compare_exits import replay, summarize
from scripts.compare_exits import build as compare
from scripts.export_reader import open_export, sha256


def test_export_reader_preserves_gzip_and_rejects_writes(tmp_path):
    path = tmp_path/'original.db'
    with sqlite3.connect(path) as connection:
        connection.execute('CREATE TABLE example(value INTEGER)')
        connection.execute('INSERT INTO example VALUES (1)')
    compressed = tmp_path/'original.db.gz'
    with gzip.open(compressed,'wb') as stream:
        stream.write(path.read_bytes())
    before = sha256(compressed)
    with open_export(compressed) as connection:
        assert connection.execute('SELECT value FROM example').fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            connection.execute('DELETE FROM example')
    assert sha256(compressed) == before


def test_sampling_is_asof_and_market_split_cannot_leak(tmp_path):
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript('''
      CREATE TABLE market_snapshots(window_start INTEGER,market_id TEXT,ts REAL,secs_to_expiry REAL,
       p_up REAL,price_to_beat REAL,cl_age REAL,price_source TEXT,settlement_model TEXT,yes_bid REAL,yes_ask REAL);
      CREATE TABLE market_outcomes(window_start INTEGER,market_id TEXT,outcome TEXT,source TEXT,resolved_at REAL);
      CREATE TABLE settlement_terms(market_id TEXT,conflict INTEGER);
    ''')
    for index in range(10):
        start = index*300
        connection.execute('INSERT INTO market_outcomes VALUES (?,?,?,?,?)',
                           (start,str(index),'UP' if index%2 else 'DOWN','polymarket',start+301))
        for remaining in (184,181,179,48,46,44,24,21,19):
            connection.execute('INSERT INTO market_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (start,str(index),start+300-remaining,remaining,.7,100,1,'chainlink',
                 'twap60_arithmetic_diffusion',.6,.8))
    # This outcome was unavailable when the validation period began.
    connection.execute('UPDATE market_outcomes SET resolved_at=99999 WHERE window_start=0')
    result = build(connection)
    assert result['market_counts'] == [6,2,2]
    assert result['groups']['early']['counts'] == [4,1,2]
    for horizon,remaining in (('early',181),('middle',46),('late',21)):
        group = result['groups'][horizon]
        assert all(row['remaining']==remaining for row in group['observations'])
        assert group['qualified'] is False and group['margin'] is None
        assert group['pooled_fit'] is False
    partitions = [set(part) for part in result['split_windows']]
    assert not partitions[0]&partitions[1] and not partitions[1]&partitions[2]


def payload(timestamp,quantity=6,fair_limit=.65):
    return dict(evaluated_at=timestamp,minimum_sell_price=fair_limit,fee=.01,
                book=dict(fetched_at=timestamp,min_order_size=1,bids=[dict(price=.7,size=quantity)]))


def test_replay_partial_liquidity_fee_and_residual_settlement():
    position = dict(shares=10,usd_size=6,opened_at=100,market_end_ts=400)
    records = [payload(102),payload(102)]
    partial = replay(position,records,0,'partial')
    assert partial['pnl'] == pytest.approx(6*.69-6)
    assert partial['residual_settled'] == 4
    assert partial['incomplete_exit_path'] is True
    full = replay(position,records,0,'full')
    assert full['pnl'] == -6
    assert summarize([partial])['liquidation_value_drawdown'] is None


def test_confirmation_needs_distinct_fresh_books_and_duration():
    position = dict(shares=10,usd_size=6,opened_at=100,market_end_ts=400)
    repeated = [payload(102,10)]*4
    assert replay(position,repeated,0,'confirmed')['pnl'] == -6
    distinct = [payload(timestamp,10) for timestamp in (102,104,106)]
    assert replay(position,distinct,0,'confirmed')['pnl'] == pytest.approx(.9)
    interrupted = [payload(timestamp,10) for timestamp in (102,104,120)]
    assert replay(position,interrupted,0,'confirmed')['pnl'] == -6


def test_review_binds_artifact_report_and_approved_time_range(tmp_path,monkeypatch):
    now = time.time()
    artifact = dict(version=2,model=calibration.MODEL,trained_at=now-100,test_end=now-50,expires_at=now+100,
                    groups={'early':dict(a=0,b=1,qualified=True,minimum_sample_gate=True)})
    artifact_path,report_path,review_path = (tmp_path/name for name in ('artifact.json','report.json','review.json'))
    artifact_path.write_text(json.dumps(artifact))
    report_path.write_text(json.dumps({'approved_for_trading':True}))
    review = dict(approved=True,reviewer='test reviewer',artifact_sha256=sha256(artifact_path),
                  execution_report='report.json',execution_report_sha256=sha256(report_path),
                  groups={'early':dict(remaining_range=[175,185],margin=.05,margin_evidence='independent validation')})
    review_path.write_text(json.dumps(review))
    monkeypatch.setattr(calibration,'CALIBRATION_PATH',str(artifact_path))
    monkeypatch.setattr(calibration,'CALIBRATION_REVIEW_PATH',str(review_path))
    assert calibration.probability(.8,180)['p_up'] == pytest.approx(.8)
    assert calibration.probability(.8,240) is None
    assert calibration.probability(float('nan'),180) is None
    report_path.write_text(json.dumps({'approved_for_trading':False}))
    assert calibration.probability(.8,180) is None
    report_path.write_text(json.dumps({'approved_for_trading':True}))
    artifact['groups']['early']['b'] = 2
    artifact_path.write_text(json.dumps(artifact))
    assert calibration.probability(.8,180) is None


def test_post_close_execution_snapshots_extend_replay_path():
    connection = sqlite3.connect(':memory:')
    connection.row_factory = sqlite3.Row
    connection.executescript((Path(__file__).parents[1]/'storage/schema.sql').read_text())
    connection.execute("INSERT INTO positions(order_id,market_id,token_id,side,mode,status,entry_price,shares,usd_size,opened_at,market_end_ts,exit_price,closed_at) "
                       "VALUES ('o','m','t','YES','paper','CLOSED',.6,10,6,100,400,.7,102)")
    connection.execute("INSERT INTO market_outcomes VALUES (100,'m','DOWN','polymarket',410)")
    for timestamp in (102,104,106):
        context = json.dumps(dict(version=1,valuation_passed=True,fee_per_share=.01,exit_margin=.02,
                                  yes=dict(fetched_at=timestamp,min_order_size=1)))
        connection.execute('INSERT INTO market_snapshots(ts,window_start,market_id,secs_to_expiry,p_up,tick_size,yes_bids,execution_context) '
                           'VALUES (?,?,?,?,?,?,?,?)',(timestamp,100,'m',400-timestamp,.6,'.01','[[0.7,10]]',context))
    report = compare(connection)
    assert report['summaries']['confirmed_delay0']['pnl'] == pytest.approx(.9)
    assert report['summaries']['confirmed_delay0']['incomplete_paths'] == 0
