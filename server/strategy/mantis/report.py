"""mantis 日志格式化: 只拼字符串, 不参与状态机决策"""

from server.market import kLong


def planText(plan, price: float) -> str:
    '一行反转计划: 状态 / 入场区 / 流动性 / 止损 / 对侧POI主目标'
    pair = plan.pair
    return (f"{pair.id[:24]} {plan.side:<4} {plan.state:<20} "
            f"回收{pair.reclaimPrice:.1f} 失效{plan.invalidatePrice:.1f} "
            f"止损{plan.stopPrice:.1f} 目标{plan.targetPrice:.1f} "
            f"流动[{pair.entryLiquidity.low:.1f},{pair.entryLiquidity.high:.1f}] 现价{price:.1f}")


def triggerText(plan, subtype: str, bar, price: float) -> str:
    return (f"[触发] {plan.pair.id[:24]} {subtype} 1m H={bar['high']:.1f} L={bar['low']:.1f} "
            f"C={bar['close']:.1f} R={plan.riskFactor:.2f} 现价{price:.1f}")


def openText(plan, entry: float, order: dict, factor: float) -> str:
    risk = abs(entry - plan.stopPrice)
    riskPct = risk / entry if entry else 0.0
    riskU = order['notional'] * riskPct
    return (f"[开仓] {plan.pair.id[:24]} {plan.side} {entry:.1f} 止损{plan.stopPrice:.1f} "
            f"({riskPct:.2%}) 目标{plan.targetPrice:.1f} RR={order['rr']:.2f} "
            f"名义{order['notional']:.0f} 风险{riskU:.1f}U 杠杆{order['lv']}x "
            f"风险系数{factor:.2f} state={plan.state}")


def closeText(reason: str, pos, price: float, r: float, pnl: float, heldSec: float, detail: str = '') -> str:
    held = f'{heldSec / 3600:.1f}h' if heldSec >= 3600 else f'{heldSec / 60:.0f}min'
    move = (price - pos.entryPrice) * (1 if pos.plan.side == kLong else -1)
    return (f"[平仓] {reason} {pos.plan.side} 开{pos.entryPrice:.1f}→平{price:.1f} "
            f"价差{move:+.1f} R={r:+.2f} 净={pnl:+.1f}U 持仓={held}"
            + (f" | {detail}" if detail else ''))
