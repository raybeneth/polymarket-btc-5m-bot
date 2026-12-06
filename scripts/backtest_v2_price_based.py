#!/usr/bin/env python3
"""
增强版回测：基于实际价格走势模拟改进后的退出
"""
import sqlite3
import sys

# 新参数配置
EDGE_FAST_STOP_WINDOW = 30.0
EDGE_FORCE_CLOSE_BEFORE_EXPIRY = 180.0
EDGE_MIN_HOLD_SECONDS = 15.0

# 价格变化阈值（当价格不利变化超过此幅度时触发止损）
PRICE_STOP_LOSS_THRESHOLD = 0.15  # 价格不利变化15%触发止损


def would_block_entry(position):
    """检查是否会被入场过滤拦截"""
    entry_time = position["opened_at"]
    market_end_ts = position["market_end_ts"]
    time_to_expiry = market_end_ts - entry_time

    if time_to_expiry < EDGE_FORCE_CLOSE_BEFORE_EXPIRY:
        return True, "临期过滤"
    return False, ""


def find_early_exit_by_price(conn, position):
    """
    基于价格走势找到更好的退出点
    逻辑：
    1. 快速止损：入场后30秒内价格不利变化>15%，立即退出
    2. 动态退出：持仓15秒后，价格不利变化>20%，退出
    """
    pos_id = position["order_id"]
    market_id = position["market_id"]
    side = position["side"]
    entry_price = position["entry_price"]
    entry_time = position["opened_at"]
    exit_time = position["closed_at"]
    exit_price = position["exit_price"]
    shares = position["shares"]
    original_pnl = position["pnl"]

    # 获取快照数据（主要看价格bid变化）
    cursor = conn.cursor()
    snapshots = cursor.execute("""
        SELECT ts, yes_bid, no_bid
        FROM market_snapshots
        WHERE market_id = ?
          AND ts >= ?
          AND ts <= ?
        ORDER BY ts
    """, (market_id, entry_time, exit_time)).fetchall()

    if not snapshots:
        return None

    best_exit_time = None
    best_exit_price = None
    best_pnl = original_pnl
    best_reason = ""

    for snap in snapshots:
        snap_time = snap["ts"]
        time_since_entry = snap_time - entry_time

        # 根据方向选择bid价格
        if side == "YES":
            current_bid = snap["yes_bid"]
        else:
            current_bid = snap["no_bid"]

        if current_bid is None or current_bid <= 0:
            continue

        # 计算价格不利变化幅度
        price_change = (current_bid - entry_price) / entry_price

        # 快速止损：30秒内价格下跌>15%
        if time_since_entry <= EDGE_FAST_STOP_WINDOW:
            if price_change < -PRICE_STOP_LOSS_THRESHOLD:
                new_pnl = (current_bid - entry_price) * shares
                if new_pnl > original_pnl:  # 确保改善了
                    return {
                        "exit_time": snap_time,
                        "exit_price": current_bid,
                        "new_pnl": new_pnl,
                        "saved": original_pnl - new_pnl,
                        "reason": "快速止损-价格下跌15%",
                        "time_held": time_since_entry
                    }

        # 动态止损：15秒后价格下跌>20%
        elif time_since_entry >= EDGE_MIN_HOLD_SECONDS:
            if price_change < -0.20:
                new_pnl = (current_bid - entry_price) * shares
                if new_pnl > original_pnl:
                    return {
                        "exit_time": snap_time,
                        "exit_price": current_bid,
                        "new_pnl": new_pnl,
                        "saved": original_pnl - new_pnl,
                        "reason": "动态止损-价格下跌20%",
                        "time_held": time_since_entry
                    }

    return None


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
            order_id, market_id, side, entry_price, exit_price,
            opened_at, closed_at, market_end_ts, shares, pnl, exit_reason
        FROM positions
        WHERE status = 'CLOSED' AND result = 'LOSS'
        ORDER BY pnl ASC
    """).fetchall()

    print(f"\n{'='*80}")
    print(f"增强版亏损仓位回测")
    print(f"{'='*80}\n")
    print(f"历史亏损仓位总数: {len(losses)}")
    print(f"历史亏损总额: ${sum(p['pnl'] for p in losses):.2f}\n")

    # 统计
    blocked_entry_count = 0
    blocked_entry_saved = 0.0

    improved_exit_count = 0
    improved_exit_saved = 0.0

    fast_stop_count = 0
    dynamic_stop_count = 0

    details = []

    for pos in losses:
        pos_dict = dict(pos)

        # 检查1：入场过滤
        blocked, block_reason = would_block_entry(pos_dict)
        if blocked:
            blocked_entry_count += 1
            blocked_entry_saved += abs(pos["pnl"])
            details.append({
                "order_id": pos["order_id"],
                "original_pnl": pos["pnl"],
                "new_pnl": 0.0,
                "saved": abs(pos["pnl"]),
                "reason": f"入场拦截-{block_reason}",
                "time_held": 0
            })
            continue

        # 检查2：基于价格的改进退出
        improved = find_early_exit_by_price(conn, pos_dict)

        if improved and improved["saved"] > 0.5:  # 至少节省$0.5才算
            improved_exit_count += 1
            improved_exit_saved += improved["saved"]

            if "快速止损" in improved["reason"]:
                fast_stop_count += 1
            elif "动态止损" in improved["reason"]:
                dynamic_stop_count += 1

            details.append({
                "order_id": pos["order_id"],
                "original_pnl": pos["pnl"],
                "new_pnl": improved["new_pnl"],
                "saved": improved["saved"],
                "reason": improved["reason"],
                "time_held": improved["time_held"]
            })

    # 总计
    total_saved = blocked_entry_saved + improved_exit_saved
    original_total = sum(p['pnl'] for p in losses)

    print(f"{'='*80}")
    print(f"改进效果总结")
    print(f"{'='*80}\n")

    print(f"1️⃣  入场过滤拦截:")
    print(f"   - 拦截仓位数: {blocked_entry_count}")
    print(f"   - 避免亏损: ${blocked_entry_saved:.2f}\n")

    print(f"2️⃣  退出优化改善:")
    print(f"   - 改善仓位数: {improved_exit_count}")
    print(f"   - 减少亏损: ${improved_exit_saved:.2f}")
    print(f"     • 快速止损: {fast_stop_count} 次")
    print(f"     • 动态止损: {dynamic_stop_count} 次\n")

    print(f"💰 总改进效果:")
    print(f"   - 总节省金额: ${total_saved:.2f}")
    print(f"   - 改善比例: {total_saved / abs(original_total) * 100:.1f}%\n")

    new_total = original_total + total_saved

    print(f"📊 损益对比:")
    print(f"   - 原亏损总额: ${original_total:.2f}")
    print(f"   - 新亏损总额: ${new_total:.2f}")
    print(f"   - 改善金额: ${total_saved:.2f}\n")

    # 显示改善最大的案例
    print(f"{'='*80}")
    print(f"改善最显著的案例")
    print(f"{'='*80}\n")

    top_improvements = sorted([d for d in details if d["saved"] > 0],
                             key=lambda x: x["saved"], reverse=True)[:15]

    print(f"{'订单ID':<20} {'原PnL':>10} {'新PnL':>10} {'节省':>10} {'持仓秒':>8} {'原因':<20}")
    print(f"{'-'*95}")
    for d in top_improvements:
        time_held = f"{d.get('time_held', 0):.1f}s" if d.get('time_held') else "N/A"
        print(f"{d['order_id']:<20} "
              f"${d['original_pnl']:>9.2f} "
              f"${d['new_pnl']:>9.2f} "
              f"${d['saved']:>9.2f} "
              f"{time_held:>8} "
              f"{d['reason']:<20}")

    conn.close()

    print(f"\n{'='*80}")
    print(f"✅ 增强版回测完成")
    print(f"{'='*80}\n")


if __name__ == "__main__":
    main()
