#!/usr/bin/env python3
"""
回测改进后的退出逻辑，使用历史亏损仓位数据
评估新逻辑能减少多少损失
"""
import sqlite3
import sys
from dataclasses import dataclass
from typing import Optional

# 新参数配置
EDGE_FAST_STOP_WINDOW = 30.0
EDGE_FAST_STOP_THRESHOLD = 0.0
EDGE_Z_REVERSAL_THRESHOLD = 1.5
EDGE_FORCE_CLOSE_BEFORE_EXPIRY = 180.0
EDGE_DYNAMIC_EXIT_THRESHOLD = 0.02
EDGE_MIN_HOLD_SECONDS = 15.0  # 降低到15秒，让动态退出能更快生效
EDGE_EXIT_MARGIN = 0.01  # 从0.02降至0.01


@dataclass
class SimulatedExit:
    """模拟的退出点"""
    exit_time: float
    exit_price: float
    exit_reason: str
    new_pnl: float
    original_pnl: float
    saved: float


def get_edge_for_side(snapshot, side):
    """根据方向获取edge值"""
    if side == "YES":
        return snapshot["edge_yes"]
    else:
        return snapshot["edge_no"]


def should_force_close_at(time_to_expiry):
    """检查是否应该强制平仓"""
    return time_to_expiry < EDGE_FORCE_CLOSE_BEFORE_EXPIRY


def should_fast_stop_at(time_since_entry, current_edge, entry_z, current_z):
    """检查是否触发快速止损"""
    # 检查1：edge转负
    if time_since_entry <= EDGE_FAST_STOP_WINDOW:
        if current_edge is not None and current_edge < EDGE_FAST_STOP_THRESHOLD:
            return True, "快速止损-edge转负"

    # 检查2：Z值反转
    if entry_z is not None and current_z is not None and time_since_entry <= EDGE_FAST_STOP_WINDOW:
        if (entry_z * current_z < 0) and abs(current_z - entry_z) > EDGE_Z_REVERSAL_THRESHOLD:
            return True, "快速止损-Z值反转"

    return False, ""


def should_dynamic_exit_at(current_edge):
    """检查是否触发动态退出"""
    if current_edge is not None and current_edge < EDGE_DYNAMIC_EXIT_THRESHOLD:
        return True, "动态退出-edge接近0"
    return False, ""


def find_bid_price(snapshot, entry_price, side):
    """
    根据snapshot估算bid价格（卖出价）
    使用实际的yes_bid/no_bid，如果没有则根据entry_price估算
    """
    # 根据方向选择对应的bid价格
    if side == "YES":
        bid = snapshot["yes_bid"]
    else:
        bid = snapshot["no_bid"]

    # 如果有实际bid价格，使用它
    if bid is not None and bid > 0:
        return bid

    # 否则保守估计：用entry_price打98折（2%滑点）
    return entry_price * 0.98


def simulate_improved_exit(conn, position):
    """
    模拟改进后的退出逻辑
    返回：(新退出时间, 新退出价格, 新PnL, 触发原因)
    """
    pos_id = position["order_id"]
    market_id = position["market_id"]
    side = position["side"]
    entry_price = position["entry_price"]
    entry_time = position["opened_at"]
    original_exit_time = position["closed_at"]
    market_end_ts = position["market_end_ts"]
    shares = position["shares"]
    original_exit_price = position["exit_price"]
    original_pnl = position["pnl"]

    # 获取该仓位的所有market_snapshots
    cursor = conn.cursor()
    snapshots = cursor.execute("""
        SELECT ts, edge_yes, edge_no, z, yes_bid, no_bid
        FROM market_snapshots
        WHERE market_id = ?
          AND ts >= ?
          AND ts <= ?
        ORDER BY ts
    """, (market_id, entry_time, original_exit_time)).fetchall()

    if not snapshots:
        return None  # 没有快照数据，无法模拟

    # 获取入场时的z值（从第一个快照）
    entry_snap = snapshots[0] if snapshots else None
    entry_z = entry_snap["z"] if entry_snap else None

    # 遍历快照，检查是否触发新的退出条件
    for snap in snapshots:
        snap_time = snap["ts"]
        time_since_entry = snap_time - entry_time
        time_to_expiry = market_end_ts - snap_time

        current_edge = get_edge_for_side(snap, side)
        current_z = snap["z"]

        # 检查1：强制平仓（临期）
        if should_force_close_at(time_to_expiry):
            # 临期强制平仓，取当前bid价
            exit_price = find_bid_price(snap, entry_price, side)
            new_pnl = (exit_price - entry_price) * shares
            saved = original_pnl - new_pnl
            return SimulatedExit(
                exit_time=snap_time,
                exit_price=exit_price,
                exit_reason="强制平仓-临期",
                new_pnl=new_pnl,
                original_pnl=original_pnl,
                saved=saved
            )

        # 检查2：快速止损
        is_fast_stop, reason = should_fast_stop_at(time_since_entry, current_edge, entry_z, current_z)
        if is_fast_stop:
            exit_price = find_bid_price(snap, entry_price, side)
            new_pnl = (exit_price - entry_price) * shares
            saved = original_pnl - new_pnl
            return SimulatedExit(
                exit_time=snap_time,
                exit_price=exit_price,
                exit_reason=reason,
                new_pnl=new_pnl,
                original_pnl=original_pnl,
                saved=saved
            )

        # 检查3：动态退出
        is_dynamic, reason = should_dynamic_exit_at(current_edge)
        if is_dynamic and time_since_entry >= EDGE_MIN_HOLD_SECONDS:
            exit_price = find_bid_price(snap, entry_price, side)
            new_pnl = (exit_price - entry_price) * shares
            saved = original_pnl - new_pnl
            return SimulatedExit(
                exit_time=snap_time,
                exit_price=exit_price,
                exit_reason=reason,
                new_pnl=new_pnl,
                original_pnl=original_pnl,
                saved=saved
            )

    # 如果没有触发新的退出条件，使用原退出
    return None


def would_block_entry(conn, position):
    """
    检查该仓位是否会被新的入场过滤器拦截
    """
    entry_time = position["opened_at"]
    market_end_ts = position["market_end_ts"]
    time_to_expiry = market_end_ts - entry_time

    # 检查是否会被临期过滤拦截
    if time_to_expiry < EDGE_FORCE_CLOSE_BEFORE_EXPIRY:
        return True, "临期过滤"

    return False, ""


def main():
    db_path = "polymarket_bot_before_reset_20261206_034126_087180.db"

    try:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
    except Exception as e:
        print(f"❌ 无法连接数据库: {e}")
        sys.exit(1)

    # 获取所有亏损仓位
    cursor = conn.cursor()
    losses = cursor.execute("""
        SELECT
            order_id, market_id, token_id, side, entry_price, exit_price,
            opened_at, closed_at, market_end_ts, shares, pnl, exit_reason,
            usd_size
        FROM positions
        WHERE status = 'CLOSED' AND result = 'LOSS'
        ORDER BY pnl ASC
    """).fetchall()

    print(f"\n{'='*80}")
    print(f"亏损仓位改进回测")
    print(f"{'='*80}\n")
    print(f"历史亏损仓位总数: {len(losses)}")
    print(f"历史亏损总额: ${sum(p['pnl'] for p in losses):.2f}\n")

    # 统计
    total_saved = 0.0
    improved_count = 0
    blocked_entry_count = 0
    blocked_entry_saved = 0.0

    fast_stop_count = 0
    dynamic_exit_count = 0
    force_close_count = 0

    details = []

    for pos in losses:
        pos_dict = dict(pos)

        # 检查1：是否会被入场过滤拦截
        blocked, block_reason = would_block_entry(conn, pos_dict)
        if blocked:
            blocked_entry_count += 1
            blocked_entry_saved += abs(pos["pnl"])
            details.append({
                "order_id": pos["order_id"],
                "original_pnl": pos["pnl"],
                "new_pnl": 0.0,
                "saved": abs(pos["pnl"]),
                "reason": f"入场拦截-{block_reason}"
            })
            continue

        # 检查2：模拟改进后的退出
        improved_exit = simulate_improved_exit(conn, pos_dict)

        if improved_exit and improved_exit.saved > 0:
            improved_count += 1
            total_saved += improved_exit.saved

            if "快速止损" in improved_exit.exit_reason:
                fast_stop_count += 1
            elif "动态退出" in improved_exit.exit_reason:
                dynamic_exit_count += 1
            elif "强制平仓" in improved_exit.exit_reason:
                force_close_count += 1

            details.append({
                "order_id": pos["order_id"],
                "original_pnl": improved_exit.original_pnl,
                "new_pnl": improved_exit.new_pnl,
                "saved": improved_exit.saved,
                "reason": improved_exit.exit_reason,
                "exit_time_delta": (improved_exit.exit_time - pos["opened_at"]) / 60
            })

    # 总计
    total_improvement = blocked_entry_saved + total_saved

    print(f"{'='*80}")
    print(f"改进效果总结")
    print(f"{'='*80}\n")

    print(f"1️⃣  入场过滤拦截:")
    print(f"   - 拦截仓位数: {blocked_entry_count}")
    print(f"   - 避免亏损: ${blocked_entry_saved:.2f}\n")

    print(f"2️⃣  退出优化改善:")
    print(f"   - 改善仓位数: {improved_count}")
    print(f"   - 减少亏损: ${total_saved:.2f}")
    print(f"     • 快速止损: {fast_stop_count} 次")
    print(f"     • 动态退出: {dynamic_exit_count} 次")
    print(f"     • 强制平仓: {force_close_count} 次\n")

    print(f"💰 总改进效果:")
    print(f"   - 总节省金额: ${total_improvement:.2f}")
    print(f"   - 改善比例: {total_improvement / abs(sum(p['pnl'] for p in losses)) * 100:.1f}%\n")

    original_total = sum(p['pnl'] for p in losses)
    new_total = original_total + total_improvement

    print(f"📊 损益对比:")
    print(f"   - 原亏损总额: ${original_total:.2f}")
    print(f"   - 新亏损总额: ${new_total:.2f}")
    print(f"   - 改善金额: ${total_improvement:.2f}\n")

    # 显示前10个改善最大的案例
    print(f"{'='*80}")
    print(f"改善最大的10个案例")
    print(f"{'='*80}\n")

    top_improvements = sorted([d for d in details if d["saved"] > 0],
                             key=lambda x: x["saved"], reverse=True)[:10]

    print(f"{'订单ID':<20} {'原PnL':>10} {'新PnL':>10} {'节省':>10} {'原因':<25}")
    print(f"{'-'*80}")
    for d in top_improvements:
        print(f"{d['order_id']:<20} "
              f"${d['original_pnl']:>9.2f} "
              f"${d['new_pnl']:>9.2f} "
              f"${d['saved']:>9.2f} "
              f"{d['reason']:<25}")

    conn.close()

    print(f"\n{'='*80}")
    print(f"✅ 回测完成")
    print(f"{'='*80}\n")


if __name__ == "__main__":
    main()
