"""Daily loss review worker, isolated from order execution."""
import asyncio
import hashlib
import json
import math
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp

import config
from storage import db

PROMPT = (Path(__file__).parent / 'loss_review_prompt.txt').read_text(encoding='utf-8')
_wake = asyncio.Event()
log = logging.getLogger(__name__)


def model_id():
    return config.AI_ANALYSIS_MODEL


def endpoint():
    base = config.AI_ANALYSIS_BASE_URL
    parsed = urlsplit(base)
    if parsed.scheme != 'https' or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('AI 地址必须是不含凭据和查询参数的 HTTPS 地址')
    return base if base.endswith('/v1') else base + '/v1'


def day_bounds(day):
    start = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()
    return start, start + 86400


def realized(connection, mode, start, end):
    return [dict(row) for row in connection.execute('''
      SELECT f.order_id,f.ts,f.shares,f.gross_price,f.fee,f.cost,f.pnl,f.reason
      FROM position_fills f JOIN positions p ON p.order_id=f.order_id
      WHERE p.mode=? AND f.ts>=? AND f.ts<?
      UNION ALL
      SELECT p.order_id,p.closed_at,p.shares,p.exit_price,0,p.usd_size,p.pnl,p.exit_reason
      FROM positions p WHERE p.mode=? AND p.status='CLOSED' AND p.closed_at>=? AND p.closed_at<?
      AND NOT EXISTS (SELECT 1 FROM position_fills f WHERE f.order_id=p.order_id)
      ORDER BY ts
    ''', (mode,start,end,mode,start,end))]


def safe_audit(payload):
    allowed = {'order_id','evaluated_at','risk_exit','fee','margin','minimum_sell_price',
               'side','budget','exit_price','shares','limit','accepted'}
    result = {key: payload[key] for key in allowed if key in payload}
    for name, keys in {
        'valuation': ('p_up','fair','start','now','remaining','settlement_model','expected_twap','twap_stddev','observed_at'),
        'risk': ('calibrated','equity','exposure','daily_limit','approved_budget','conservative_probability'),
        'quote': ('shares','average','limit'),
        'position': ('order_id','side','shares','entry_price','usd_size','market_end_ts'),
    }.items():
        if isinstance(payload.get(name),dict):
            result[name] = {key: payload[name][key] for key in keys if key in payload[name]}
    book = payload.get('book')
    if isinstance(book,dict):
        result['book'] = {key:book.get(key) for key in ('fetched_at','tick_size','min_order_size')}
        result['book']['bids'] = book.get('bids',[])[:10]
        result['book']['asks'] = book.get('asks',[])[:10]
    return result


def collect(day, mode):
    start,end = day_bounds(day)
    end = min(end,time.time())
    with db._lock:
        connection = db._get_conn()
        connection.execute('BEGIN')
        try:
            fills = realized(connection,mode,start,end)
            positions = [dict(row) for row in connection.execute('''
              SELECT order_id,market_id,side,status,entry_price,shares,usd_size,opened_at,
              market_end_ts,exit_price,closed_at,exit_reason,pnl,remaining_shares,remaining_cost,realized_pnl
              FROM positions WHERE mode=? AND (opened_at>=? AND opened_at<? OR order_id IN (
                SELECT order_id FROM position_fills WHERE ts>=? AND ts<?)
                OR closed_at>=? AND closed_at<? OR status='OPEN') ORDER BY opened_at
            ''',(mode,start,end,start,end,start,end))]
            selected = sorted(positions,key=lambda row: row['pnl'] if row['pnl'] is not None else 0)[:40]
            evidence = []
            for position in selected:
                rows = connection.execute('''SELECT id,ts,stage,payload FROM decision_audit
                  WHERE market_id=? AND ts>=? AND ts<=?
                  AND stage IN ('entry_fill','entry_refresh','exit_evaluation','paper_exit_fill','live_exit_fill')
                  ORDER BY ts,id''',(position['market_id'],position['opened_at']-15,
                                    min(end,position['closed_at'] or end))).fetchall()
                count = len(rows)
                indexes = sorted({round(index*(count-1)/23) for index in range(min(24,count))}) if count else []
                sampled = []
                for index in indexes:
                    row = rows[index]
                    sampled.append(dict(audit_id=row['id'],ts=row['ts'],stage=row['stage'],
                                        data=safe_audit(json.loads(row['payload']))))
                outcome = connection.execute('SELECT outcome,source,resolved_at FROM market_outcomes WHERE market_id=?',
                                             (position['market_id'],)).fetchone()
                evidence.append(dict(order_id=position['order_id'],audit_rows=count,sampled=sampled,
                                     outcome=dict(outcome) if outcome else None))
            summary = dict(net_realized_pnl=sum(row['pnl'] for row in fills),
                           gross_loss=sum(max(0,-row['pnl']) for row in fills),
                           gross_gain=sum(max(0,row['pnl']) for row in fills),fill_count=len(fills),
                           position_count=len(positions))
            result = dict(day_utc=day,display_timezone='Asia/Shanghai',day_boundary='北京时间08:00至次日08:00',
                          mode=mode,as_of=end,summary=summary,positions=selected,fills=fills[:500],evidence=evidence,
                          coverage=dict(positions_included=len(selected),positions_total=len(positions),
                                        fills_included=min(500,len(fills)),fills_total=len(fills)),
                          limitations=['仅使用触发时已采集的数据；不是全天结束后的最终报告',
                                       '审计按时间等距抽样，未提供逐笔完整路径；不允许声称已完成反事实回测',
                                       '旧版成交价格为净价格，费用不可拆分；新版费用为配置上界估计',
                                       '只发送结构化交易证据与白名单策略参数，不发送环境文件、密钥或原始日志'],
                          strategy=dict(settlement='Chainlink btc-5m-twap-60；非瞬时BTC涨跌',
                                        entry='结算概率减可执行成本和费用，需满足净edge与风险预算',
                                        exit='满足价值/风险最低卖价的可执行部分退出，余仓等待后续退出或官方结算',
                                        code_locations=['execution/edge.py','execution/sizing.py','execution/order_manager.py',
                                                        'filters/settlement.py','filters/fair_value.py','storage/db.py']),
                          parameters={name:getattr(config,name) for name in (
                              'MAX_DAILY_LOSS_USD','FAIR_VALUE_MIN_EDGE','EDGE_EXIT_MARGIN','FEE_PER_SHARE',
                              'PAPER_VALIDATION_BUDGET','PAPER_VALIDATION_SINGLE_CAP','PAPER_VALIDATION_TOTAL_CAP',
                              'PAPER_VALIDATION_DAILY_CAP','RISK_SINGLE_FRACTION','RISK_TOTAL_FRACTION','RISK_DAILY_FRACTION')})
            while len(json.dumps(result,ensure_ascii=False)) > 180000 and any(item['sampled'] for item in evidence):
                for item in evidence:
                    item['sampled'] = item['sampled'][::2] if len(item['sampled'])>1 else []
            result['coverage']['audit_rows_included'] = sum(len(item['sampled']) for item in evidence)
            connection.execute('COMMIT')
            return result
        except BaseException:
            connection.execute('ROLLBACK')
            raise




def claim(day,mode,evidence,force=False):
    now = time.time()
    threshold = config.AI_ANALYSIS_LOSS_THRESHOLD
    if not math.isfinite(threshold) or threshold <= 0:
        raise ValueError('分析触发额度必须为正数')
    if evidence['summary']['net_realized_pnl'] > -threshold:
        return False
    with db._lock:
        if force:
            db._execute("DELETE FROM ai_reports WHERE day=? AND mode=? AND status='failed'",(day,mode))
        cursor = db._execute('INSERT OR IGNORE INTO ai_reports(day,mode,status,created_at,updated_at,threshold,model,evidence) '
                             'VALUES (?,?,?,?,?,?,?,?)',
                             (day,mode,'queued',now,now,threshold,model_id(),json.dumps(evidence,ensure_ascii=False)))
        return cursor.rowcount == 1


async def generate(session,row):
    if not config.AI_ANALYSIS_API_KEY or not row['model']:
        raise ValueError('服务端尚未配置 AI 密钥或准确模型 ID；配置完成后后台自动处理')
    evidence = json.loads(row['evidence'])
    request = dict(model=row['model'],reasoning_effort='medium',stream=False,max_completion_tokens=12000,
                   messages=[{'role':'system','content':PROMPT},
                             {'role':'user','content':json.dumps(evidence,ensure_ascii=False)}])
    async with session.post(endpoint()+'/chat/completions',json=request,
                            headers={'Authorization':'Bearer '+config.AI_ANALYSIS_API_KEY},
                            timeout=aiohttp.ClientTimeout(total=240),allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError(f'分析请求失败，HTTP {response.status}；请检查模型权限及 Chat Completions/medium 支持情况')
        raw = bytearray()
        while True:
            chunk = await response.content.read(65536)
            if not chunk:
                break
            raw.extend(chunk)
            if len(raw)>2_000_000:
                raise ValueError('分析响应过大')
        body = json.loads(raw)
    choice = body['choices'][0]
    report = choice['message']['content']
    if not isinstance(report,str) or not report.strip():
        raise ValueError('模型未返回报告正文')
    if choice.get('finish_reason') != 'stop':
        raise ValueError('模型报告未完整结束；请调整输出预算或检查模型兼容性后重试')
    digest = hashlib.sha256(row['evidence'].encode()).hexdigest()
    return (f"# 每日亏损优化报告\n\n交易日（UTC）：{row['day']}；模式：{row['mode']}\n"
            f"模型：{row['model']}；推理强度：medium\n证据 SHA-256：{digest}\n"
            f"这是触发时快照分析，不是完整回测或自动执行指令。\n\n{report}")


async def worker():
    await asyncio.to_thread(db._execute,"UPDATE ai_reports SET status='failed',error='服务重启中断分析，请手动重试' WHERE status='running'")
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                if config.AI_ANALYSIS_ENABLED:
                    day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
                    mode = 'paper' if config.PAPER_TRADING else 'live'
                    if config.AI_ANALYSIS_API_KEY and model_id():
                        await asyncio.to_thread(db._execute,"""UPDATE ai_reports SET status='queued',model=?
                          WHERE day=? AND mode=? AND status='failed' AND updated_at<?
                          AND COALESCE((SELECT attempts FROM ai_attempts a
                            WHERE a.day=ai_reports.day AND a.mode=ai_reports.mode),0)<3""",
                          (model_id(),day,mode,time.time()-300))
                    exists = await asyncio.to_thread(db._fetchone,'SELECT 1 FROM ai_reports WHERE day=? AND mode=?',(day,mode))
                    if not exists:
                        start,end = day_bounds(day)
                        def loss():
                            with db._lock:
                                return sum(item['pnl'] for item in realized(db._get_conn(),mode,start,end))
                        if await asyncio.to_thread(loss) <= -config.AI_ANALYSIS_LOSS_THRESHOLD:
                            evidence = await asyncio.to_thread(collect,day,mode)
                            await asyncio.to_thread(claim,day,mode,evidence)
                    row = await asyncio.to_thread(db._fetchone,"SELECT * FROM ai_reports WHERE status='queued' ORDER BY created_at LIMIT 1")
                    if row and config.AI_ANALYSIS_API_KEY and model_id():
                        changed = await asyncio.to_thread(db._execute,"UPDATE ai_reports SET status='running',updated_at=? WHERE day=? AND mode=? AND status='queued'",(time.time(),row['day'],row['mode']))
                        if changed.rowcount:
                            await asyncio.to_thread(db._execute,'INSERT INTO ai_attempts VALUES (?,?,1) '
                                'ON CONFLICT(day,mode) DO UPDATE SET attempts=attempts+1',(row['day'],row['mode']))
                            try:
                                row = dict(row)
                                row['model'] = model_id()
                                report = await generate(session,row)
                                await asyncio.to_thread(db._execute,"UPDATE ai_reports SET status='completed',report=?,model=?,error='',updated_at=? WHERE day=? AND mode=?",(report,row['model'],time.time(),row['day'],row['mode']))
                            except Exception as exc:
                                error = str(exc) if isinstance(exc,ValueError) else '网络、响应解析或存储异常；后台间隔5分钟自动重试，当日最多3次请求'
                                await asyncio.to_thread(db._execute,"UPDATE ai_reports SET status='failed',error=?,updated_at=? WHERE day=? AND mode=?",(error,time.time(),row['day'],row['mode']))
            except Exception:
                log.warning('每日 AI 分析检查失败，交易循环继续；请检查分析配置和数据库状态')
            try:
                await asyncio.wait_for(_wake.wait(),timeout=30)
            except asyncio.TimeoutError:
                pass
            _wake.clear()


async def lifecycle(app):
    task = asyncio.create_task(worker(),name='daily_ai_analysis')
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
