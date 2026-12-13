"""mantis 日志格式化: 只拼字符串, 不做决策, 保证每行都能直接看出"位/计划/为什么" """

from server.market import kLong


def zoneText(zone) -> str:
    '位的一行描述; 低点翻成阻力/高点翻成支撑时标"翻"'
    flip = ' 翻' if zone.side != ('S' if zone.kind == 'L' else 'R') else ''
    return (f"{zone.side}[{zone.tf}] {zone.low:.1f}~{zone.high:.1f} "
            f"触{zone.touches} {'新' if zone.state == 'fresh' else '破'}{flip}")


def planText(plan, price: float) -> str:
    '一行剧本: 方向 / 入场参考 / 结构止损 / 多阶段止盈 / 依据哪个位'
    riskPct = abs(plan.stopPrice - plan.entry) / plan.entry if plan.entry else 0.0
    ladder = ' → '.join(f'{target.price:.1f}({target.source})' for target in plan.stages)
    return (f"{plan.planId:<13} {plan.side:<4} {plan.mode:<8} 入场≈{plan.entry:.1f} "
            f"止损{plan.stopPrice:.1f}({riskPct:.2%}) 目标 {ladder} "
            f"首段{plan.rr:.2f}R(参考) 现价{price:.1f} 距{(plan.poi.mid - price) / price:+.2%} "
            f"依据{zoneText(plan.poi)}")


def triggerText(plan, subtype: str, bar, prev, score: float, parts: dict) -> str:
    '1m 触发: 哪根 K 线、什么形态、各因子得分'
    detail = ' '.join(f'{name}={value:+.2f}' for name, value in parts.items())
    return (f"[触发] {plan.planId} {subtype} 1m H={bar['high']:.1f} L={bar['low']:.1f} "
            f"C={bar['close']:.1f}(收位{bar['close_pos']:.2f}) 前H={prev['high']:.1f} 前L={prev['low']:.1f} "
            f"RVOL={bar['rvol_pct']:.0%} 区间=[{plan.poi.low:.1f},{plan.poi.high:.1f}] 得分={score:.2f} {detail}")


def openText(plan, entry: float, stop: float, order: dict, score: float) -> str:
    '开仓: 实际成交价 / 止损 / 止盈阶梯 / RR / 仓位与风险'
    risk = abs(entry - stop)
    riskPct = risk / entry if entry else 0.0
    riskU = order['notional'] * riskPct
    ladder = ' → '.join(f'{target.price:.1f}' for target in plan.stages)
    return (f"[开仓] {plan.planId} {plan.side} {entry:.1f} 止损{stop:.1f}({riskPct:.2%}) "
            f"目标{ladder} RR={order['rr']:.2f} 名义{order['notional']:.0f} "
            f"风险{riskU:.1f}U 杠杆{order['lv']}x 得分{score:.2f} 依据={plan.mode}@{zoneText(plan.poi)}")


def closeText(reason: str, pos, price: float, r: float, pnl: float, heldSec: float, detail: str = '') -> str:
    '平仓: 原因 / 方向 / 开仓价 / 平仓价 / 价差 / R / 净额 / 持仓时长'
    held = f'{heldSec / 3600:.1f}h' if heldSec >= 3600 else f'{heldSec / 60:.0f}min'
    move = (price - pos.entryPrice) * (1 if pos.plan.side == kLong else -1)
    return (f"[平仓] {reason} {pos.plan.side} 开{pos.entryPrice:.1f}→平{price:.1f} "
            f"价差{move:+.1f} R={r:+.2f} 净={pnl:+.1f}U 持仓={held}"
            + (f" | {detail}" if detail else ''))
