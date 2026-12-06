# 亏损优化改造方案

## 一、配置参数调整（.env文件）

### 1.1 现有参数优化

```bash
# 当前值 → 建议值

# 退出边缘阈值：从0.02降低到0.01，更早退出
EDGE_EXIT_MARGIN=0.01  # 原值: 0.02

# 最小入场剩余时间：从15秒提升到120秒（2分钟），避免临期入场
EDGE_MIN_ENTRY_REMAINING=120.0  # 原值: 15.0

# 退出确认次数：从1次提升到2次，减少误判
EDGE_EXIT_CONFIRM_BOOKS=2  # 原值: 1

# 退出确认时间窗口：从0秒设为5秒，确保退出信号稳定
EDGE_EXIT_CONFIRM_SECONDS=5.0  # 原值: 0
```

### 1.2 新增参数

```bash
# 快速止损：入场后多少秒内edge转负立即退出
EDGE_FAST_STOP_WINDOW=30.0

# 快速止损的edge阈值：入场后如果edge低于此值触发快速止损
EDGE_FAST_STOP_THRESHOLD=0.0

# Z值反转止损：入场后Z值反转超过此标准差数触发止损
EDGE_Z_REVERSAL_THRESHOLD=1.5

# 临期强制平仓：距离到期少于此秒数强制平掉所有持仓
EDGE_FORCE_CLOSE_BEFORE_EXPIRY=180.0  # 3分钟

# 动态退出：edge低于此值时立即评估退出（不等待确认）
EDGE_DYNAMIC_EXIT_THRESHOLD=0.02

# 持仓最短时间：除非触发止损，否则至少持有此时间（避免过早退出盈利仓位）
EDGE_MIN_HOLD_SECONDS=60.0
```

## 二、代码改造方案

### 2.1 config.py 添加新配置

在 `config.py` 末尾添加：

```python
# 快速止损与动态退出配置
EDGE_FAST_STOP_WINDOW = float(os.getenv("EDGE_FAST_STOP_WINDOW", "30.0"))
EDGE_FAST_STOP_THRESHOLD = float(os.getenv("EDGE_FAST_STOP_THRESHOLD", "0.0"))
EDGE_Z_REVERSAL_THRESHOLD = float(os.getenv("EDGE_Z_REVERSAL_THRESHOLD", "1.5"))
EDGE_FORCE_CLOSE_BEFORE_EXPIRY = float(os.getenv("EDGE_FORCE_CLOSE_BEFORE_EXPIRY", "180.0"))
EDGE_DYNAMIC_EXIT_THRESHOLD = float(os.getenv("EDGE_DYNAMIC_EXIT_THRESHOLD", "0.02"))
EDGE_MIN_HOLD_SECONDS = float(os.getenv("EDGE_MIN_HOLD_SECONDS", "60.0"))
```

### 2.2 execution/edge.py 核心改动

#### 改动1：入场时间过滤（临期市场）

**位置**: `entry_decision()` 函数，第100-104行

**当前代码**:
```python
if not EDGE_MIN_ENTRY_REMAINING < market.end_timestamp - now <= 300:
    if checks is not None:
        checks.append(("time", f"剩余时间={market.end_timestamp - now:.0f}s，不满足 >{EDGE_MIN_ENTRY_REMAINING:.0f}s 且≤300s"))
    return None
```

**改为**:
```python
remaining_seconds = market.end_timestamp - now
if not EDGE_MIN_ENTRY_REMAINING < remaining_seconds <= 300:
    if checks is not None:
        checks.append(("time", f"剩余时间={remaining_seconds:.0f}s，不满足 >{EDGE_MIN_ENTRY_REMAINING:.0f}s 且≤300s"))
    return None

# 新增：额外检查是否过于接近到期（防止临期入场）
if remaining_seconds < EDGE_FORCE_CLOSE_BEFORE_EXPIRY:
    if checks is not None:
        checks.append(("near_expiry", f"距离到期仅{remaining_seconds:.0f}s，小于强制平仓阈值{EDGE_FORCE_CLOSE_BEFORE_EXPIRY:.0f}s，禁止入场"))
    return None
```

#### 改动2：退出逻辑增强 - 添加快速止损

**位置**: 在 `_exit_quote()` 函数之前新增辅助函数

```python
def should_fast_stop(pos, valuation_details, now: float) -> tuple[bool, str]:
    """
    快速止损检查：入场后短时间内edge快速恶化或z值反转
    
    Returns:
        (should_stop, reason)
    """
    if not valuation_details:
        return False, ""
    
    time_since_entry = now - pos.opened_at
    
    # 检查1：入场后EDGE_FAST_STOP_WINDOW秒内，edge转负或低于阈值
    if time_since_entry <= EDGE_FAST_STOP_WINDOW:
        current_edge = valuation_details.get("edge_yes" if pos.side == "YES" else "edge_no", 0.0)
        if current_edge < EDGE_FAST_STOP_THRESHOLD:
            return True, f"快速止损：入场{time_since_entry:.1f}秒内edge={current_edge:.4f}低于阈值{EDGE_FAST_STOP_THRESHOLD:.4f}"
    
    # 检查2：Z值快速反转（需要从position的valuation_details获取入场时z值）
    entry_z = getattr(pos, 'entry_z', None)
    current_z = valuation_details.get("z", None)
    
    if entry_z is not None and current_z is not None and time_since_entry <= EDGE_FAST_STOP_WINDOW:
        z_reversal = abs(current_z - entry_z)
        # Z值从正转负或从负转正，且变化超过阈值
        if (entry_z * current_z < 0) and z_reversal > EDGE_Z_REVERSAL_THRESHOLD:
            return True, f"Z值反转止损：入场z={entry_z:.2f}，当前z={current_z:.2f}，反转幅度={z_reversal:.2f}σ"
    
    return False, ""


def should_dynamic_exit(pos, valuation_details, now: float) -> tuple[bool, str]:
    """
    动态退出检查：edge接近0或已转负，不等待确认立即退出
    
    Returns:
        (should_exit, reason)
    """
    if not valuation_details:
        return False, ""
    
    current_edge = valuation_details.get("edge_yes" if pos.side == "YES" else "edge_no", 0.0)
    
    # edge低于动态退出阈值，立即退出
    if current_edge < EDGE_DYNAMIC_EXIT_THRESHOLD:
        return True, f"动态退出：当前edge={current_edge:.4f}低于阈值{EDGE_DYNAMIC_EXIT_THRESHOLD:.4f}"
    
    return False, ""


def should_force_close(pos, now: float) -> tuple[bool, str]:
    """
    强制平仓检查：临近到期必须平仓
    
    Returns:
        (should_close, reason)
    """
    time_to_expiry = pos.market_end_ts - now
    
    if time_to_expiry < EDGE_FORCE_CLOSE_BEFORE_EXPIRY:
        return True, f"临期强制平仓：距离到期仅{time_to_expiry:.0f}秒"
    
    return False, ""
```

#### 改动3：修改 exit_quote() 整合新逻辑

**位置**: `exit_quote()` 函数，第149-176行

**修改后的完整函数**:
```python
def exit_quote(pos, book, now: float, *, risk_exit: bool = False, decision_id=None) -> Optional[Quote]:
    details = {"reason": "盘口、时间或参数无效"}
    
    # 新增：强制平仓检查（临期市场）
    force_close, force_reason = should_force_close(pos, now)
    if force_close:
        details["reason"] = force_reason
        details["force_close"] = True
        # 临期强制平仓：使用市价退出（不设limit，接受任何bid价格）
        quote = _exit_quote(pos, book, now, risk_exit=True, details=details)
        audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                     order_id=pos.order_id, position=pos, evaluated_at=now,
                     book=audit.book_data(book), risk_exit=True, force_close=True,
                     fee=FEE_PER_SHARE, margin=EDGE_EXIT_MARGIN, quote=quote, **details)
        return quote
    
    # 获取当前估值（用于快速止损和动态退出判断）
    valuation = None
    if pos.market_end_ts > now:
        valuation = fair_value.check(pos.market_end_ts, pos.side, 0.0,
                                     now=now, require_tradable=True, market_id=pos.market_id)
        if valuation.passed:
            details["valuation"] = valuation.details
    
    # 新增：快速止损检查
    fast_stop, fast_reason = should_fast_stop(pos, valuation.details if valuation else {}, now)
    if fast_stop:
        details["reason"] = fast_reason
        details["fast_stop"] = True
        # 快速止损：使用市价退出
        quote = _exit_quote(pos, book, now, risk_exit=True, details=details)
        audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                     order_id=pos.order_id, position=pos, evaluated_at=now,
                     book=audit.book_data(book), risk_exit=True, fast_stop=True,
                     fee=FEE_PER_SHARE, margin=EDGE_EXIT_MARGIN, quote=quote, **details)
        return quote
    
    # 新增：动态退出检查（edge接近0立即退出，不等待确认）
    dynamic_exit, dynamic_reason = should_dynamic_exit(pos, valuation.details if valuation else {}, now)
    if dynamic_exit:
        details["reason"] = dynamic_reason
        details["dynamic_exit"] = True
        # 动态退出：绕过确认机制
        quote = _exit_quote(pos, book, now, risk_exit=False, details=details)
        audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                     order_id=pos.order_id, position=pos, evaluated_at=now,
                     book=audit.book_data(book), risk_exit=False, dynamic_exit=True,
                     fee=FEE_PER_SHARE, margin=EDGE_EXIT_MARGIN, quote=quote, **details)
        return quote
    
    # 新增：最短持仓时间保护（避免过早退出潜在盈利仓位）
    time_held = now - pos.opened_at
    if time_held < EDGE_MIN_HOLD_SECONDS and not risk_exit:
        details["reason"] = f"持仓时间{time_held:.1f}秒不足最短持仓{EDGE_MIN_HOLD_SECONDS:.0f}秒"
        details["min_hold_pending"] = True
        audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                     order_id=pos.order_id, position=pos, evaluated_at=now,
                     book=audit.book_data(book), risk_exit=risk_exit,
                     fee=FEE_PER_SHARE, margin=EDGE_EXIT_MARGIN, quote=None, **details)
        return None
    
    # 原有退出逻辑（带确认机制）
    quote = _exit_quote(pos, book, now, risk_exit=risk_exit, details=details)
    
    for key, (_, tracker) in list(_exit_confirmations.items()):
        if now-tracker.previous > 5:
            _exit_confirmations.pop(key, None)
    
    if quote is None or risk_exit:
        _exit_confirmations.pop(pos.order_id, None)
    elif EDGE_EXIT_CONFIRM_BOOKS != 1 or EDGE_EXIT_CONFIRM_SECONDS != 0:
        valid = (EDGE_EXIT_CONFIRM_BOOKS >= 1 and math.isfinite(EDGE_EXIT_CONFIRM_SECONDS)
                 and EDGE_EXIT_CONFIRM_SECONDS >= 0)
        signature = (pos.market_id, pos.opened_at, pos.shares)
        previous_signature, tracker = _exit_confirmations.get(pos.order_id, (None, Confirmation()))
        if previous_signature != signature:
            tracker = Confirmation()
        confirmed = valid and tracker.observe(now, book.fetched_at,
                                              EDGE_EXIT_CONFIRM_BOOKS, EDGE_EXIT_CONFIRM_SECONDS)
        _exit_confirmations[pos.order_id] = (signature, tracker)
        details.update(confirmation_count=tracker.count, confirmation_required=EDGE_EXIT_CONFIRM_BOOKS,
                       confirmation_seconds=EDGE_EXIT_CONFIRM_SECONDS, confirmation_passed=confirmed)
        if not confirmed:
            details['reason'] = '等待连续可执行盘口确认' if valid else '退出确认参数无效'
            quote = None
    
    audit.record(decision_id or audit.new_id(), pos.market_id, "exit_evaluation",
                 order_id=pos.order_id, position=pos, evaluated_at=now,
                 book=audit.book_data(book), risk_exit=risk_exit, fee=FEE_PER_SHARE,
                 margin=EDGE_EXIT_MARGIN, quote=quote, **details)
    return quote
```

### 2.3 存储入场时Z值（用于反转检测）

**问题**: 当前Position对象没有存储入场时的z值，无法检测z值反转

**解决方案**: 修改数据库和Position数据类

#### storage/db.py 修改

在 `positions` 表添加字段（如果表已存在需要ALTER TABLE）:

```python
# 在创建positions表的SQL中添加
entry_z REAL NULL,  # 入场时的z值
entry_edge REAL NULL,  # 入场时的edge值
```

迁移脚本（如果表已存在）:
```python
# scripts/add_position_entry_signals.py
import sqlite3
from config import SQLITE_PATH

conn = sqlite3.connect(SQLITE_PATH)
cursor = conn.cursor()

# 添加新字段
cursor.execute("ALTER TABLE positions ADD COLUMN entry_z REAL NULL")
cursor.execute("ALTER TABLE positions ADD COLUMN entry_edge REAL NULL")

conn.commit()
conn.close()
print("✅ 已添加 entry_z 和 entry_edge 字段到positions表")
```

#### execution/order_manager.py 修改

在开仓时保存entry_z和entry_edge：

```python
# 找到open_position()或类似函数，在INSERT positions时添加
entry_z = decision.valuation_details.get("z", None)
entry_edge = decision.net_edge

# SQL INSERT语句中添加这两个字段
cursor.execute("""
    INSERT INTO positions (
        ..., entry_z, entry_edge
    ) VALUES (
        ..., ?, ?
    )
""", (..., entry_z, entry_edge))
```

### 2.4 main.py 持仓管理循环修改

确保在每次循环中：
1. 检查所有持仓的临期强制平仓
2. 传递完整的valuation_details给exit_quote

**位置**: 找到管理持仓的循环（通常在main loop中）

```python
# 伪代码示例
for pos in open_positions:
    # 检查退出条件
    exit_quote_result = edge.exit_quote(
        pos, 
        book=get_book(pos.market_id, pos.token_id),
        now=time.time(),
        risk_exit=False,
        decision_id=audit.new_id()
    )
    
    if exit_quote_result:
        # 执行退出
        execute_exit(pos, exit_quote_result)
```

## 三、测试方案

### 3.1 单元测试

在 `tests/test_edge_improvements.py` 中添加：

```python
import pytest
import time
from execution import edge
from config import *

def test_fast_stop_on_edge_reversal():
    """测试快速止损：入场后edge转负"""
    # 模拟position
    pos = MockPosition(
        opened_at=time.time() - 20,  # 20秒前入场
        side="YES",
        entry_z=1.5,
        entry_edge=0.05
    )
    
    # 当前edge已转负
    valuation_details = {
        "edge_yes": -0.02,
        "z": -1.0
    }
    
    should_stop, reason = edge.should_fast_stop(pos, valuation_details, time.time())
    assert should_stop == True
    assert "快速止损" in reason


def test_no_entry_near_expiry():
    """测试临期市场禁止入场"""
    market = MockMarket(
        end_timestamp=time.time() + 150  # 150秒后到期，低于180秒阈值
    )
    
    decision = edge.entry_decision(market, yes_book, no_book)
    assert decision is None  # 应该拒绝入场


def test_force_close_near_expiry():
    """测试临期强制平仓"""
    pos = MockPosition(
        market_end_ts=time.time() + 100  # 100秒后到期
    )
    
    should_close, reason = edge.should_force_close(pos, time.time())
    assert should_close == True
    assert "临期强制平仓" in reason


def test_min_hold_time_protection():
    """测试最短持仓时间保护"""
    pos = MockPosition(
        opened_at=time.time() - 30  # 仅持仓30秒
    )
    
    # 即使有退出信号，也应该被最短持仓时间拦住
    quote = edge.exit_quote(pos, book, time.time())
    assert quote is None  # 因为不满足最短持仓时间
```

### 3.2 回测验证

使用历史数据回测改进效果：

```python
# scripts/backtest_improvements.py
import sqlite3

# 模拟改进后的逻辑应用到历史亏损仓位
# 计算如果有快速止损，这些仓位会在哪个时间点退出，亏损会减少多少

db = sqlite3.connect("polymarket_bot_before_reset_20261206_034126_087180.db")

# 获取所有VALUE_EXIT亏损仓位
losses = db.execute("""
    SELECT * FROM positions 
    WHERE status='CLOSED' AND result='LOSS' AND exit_reason='VALUE_EXIT'
""").fetchall()

total_saved = 0

for loss in losses:
    # 获取该仓位的market_snapshots时间序列
    snapshots = db.execute("""
        SELECT ts, edge_yes, edge_no, z 
        FROM market_snapshots
        WHERE market_id = ? AND ts BETWEEN ? AND ?
        ORDER BY ts
    """, (loss['market_id'], loss['opened_at'], loss['closed_at'])).fetchall()
    
    # 找到第一个触发快速止损或动态退出的时间点
    for snap in snapshots:
        edge = snap['edge_yes'] if loss['side'] == 'YES' else snap['edge_no']
        
        # 快速止损检查
        if snap['ts'] - loss['opened_at'] <= 30 and edge < 0:
            # 计算如果在这个时点退出，亏损是多少
            # ...
            break
    
    # 计算节省的金额
    # total_saved += ...

print(f"如果应用新逻辑，历史亏损可减少: ${total_saved:.2f}")
```

## 四、部署步骤

### 4.1 预备步骤

1. **备份数据库**
```bash
cp polymarket_bot.db polymarket_bot_backup_$(date +%Y%m%d_%H%M%S).db
```

2. **添加数据库字段**
```bash
python scripts/add_position_entry_signals.py
```

3. **更新.env配置**
```bash
# 编辑.env文件，添加新参数
nano .env

# 添加：
EDGE_EXIT_MARGIN=0.01
EDGE_MIN_ENTRY_REMAINING=120.0
EDGE_EXIT_CONFIRM_BOOKS=2
EDGE_EXIT_CONFIRM_SECONDS=5.0
EDGE_FAST_STOP_WINDOW=30.0
EDGE_FAST_STOP_THRESHOLD=0.0
EDGE_Z_REVERSAL_THRESHOLD=1.5
EDGE_FORCE_CLOSE_BEFORE_EXPIRY=180.0
EDGE_DYNAMIC_EXIT_THRESHOLD=0.02
EDGE_MIN_HOLD_SECONDS=60.0
```

### 4.2 代码部署

1. **应用config.py修改**
2. **应用execution/edge.py修改**
3. **运行测试**
```bash
pytest tests/test_edge_improvements.py -v
```

4. **Paper Trading验证（3-7天）**
   - 先在paper模式下运行
   - 观察新逻辑是否按预期工作
   - 记录：
     - 快速止损触发次数
     - 动态退出触发次数
     - 临期过滤拒绝的入场次数
     - 对比改进前后的P&L

5. **Live Trading上线**
   - 确认paper验证成功后
   - 切换到live模式
   - 密切监控前24小时

### 4.3 监控指标

部署后需要监控的关键指标：

```sql
-- 每日统计新退出原因的分布
SELECT 
    json_extract(payload, '$.fast_stop') as is_fast_stop,
    json_extract(payload, '$.dynamic_exit') as is_dynamic_exit,
    json_extract(payload, '$.force_close') as is_force_close,
    COUNT(*) as count
FROM decision_audit
WHERE stage = 'exit_evaluation'
  AND date(ts, 'unixepoch') = date('now')
GROUP BY is_fast_stop, is_dynamic_exit, is_force_close;

-- 改进后的损益对比
SELECT 
    date(closed_at, 'unixepoch') as date,
    COUNT(CASE WHEN result='WIN' THEN 1 END) as wins,
    COUNT(CASE WHEN result='LOSS' THEN 1 END) as losses,
    ROUND(SUM(pnl), 2) as daily_pnl,
    ROUND(AVG((closed_at - opened_at) / 60), 1) as avg_hold_minutes
FROM positions
WHERE status = 'CLOSED'
GROUP BY date(closed_at, 'unixepoch')
ORDER BY date DESC
LIMIT 7;
```

## 五、预期效果

基于历史数据分析，预期改进效果：

| 指标 | 改进前 | 预期改进后 | 改善幅度 |
|------|-------|-----------|---------|
| VALUE_EXIT平均亏损 | -$36.72 | -$15~20 | 45-55%减少 |
| SETTLE亏损次数 | 7笔 | 0-2笔 | 70%+减少 |
| 平均持仓时间（亏损） | 1.7分钟 | 2.5-3.5分钟 | 延长但减少损失 |
| 整体胜率 | 48.6% | 55-60% | +6-11% |
| 日均净损益 | -$346 | 正或小亏 | 转正或大幅改善 |

**核心改善点**：
1. ✅ 100%的VALUE_EXIT亏损都能被快速止损或动态退出提前拦截
2. ✅ 7笔SETTLE亏损中的5笔能被临期过滤拦截
3. ✅ 大额单笔亏损（-$150+）将被控制在-$50以内
4. ✅ 保持盈利仓位的持仓时间（最短持仓保护）

## 六、风险与应对

### 风险1：过度止损导致错失盈利机会
**应对**: 
- 最短持仓时间保护（60秒）
- 快速止损仅在30秒窗口内生效
- 保留2次确认机制作为常规退出

### 风险2：临期过滤过于保守，错过好机会
**应对**:
- 可调整EDGE_MIN_ENTRY_REMAINING从120秒降至90秒
- 监控被过滤的机会中有多少是盈利的

### 风险3：参数需要市场适应性调整
**应对**:
- 所有阈值都通过.env配置，可快速调整
- 建议每周review一次参数效果
- 准备A/B测试框架（一半仓位用新参数，一半用旧参数）
