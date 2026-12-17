from __future__ import annotations

from server.indicators.trend.liquidityPool import LiquidityPool
from server.market import kLong, kShort
from server.strategy.mantis.planState import BreakState, PlanState
from server.strategy.monitor.poiAssembler import nextTargets
from server.strategy.monitor.poiModels import PoiPair

kStopBufferAtr = 0.3


def buildPlan(pair: PoiPair, atr: float) -> tuple[PlanState | None, str]:
    '由 PoiPair 生成结构止损/对侧POI主目标; 无 4H OB、无目标则不可执行'
    if atr <= 0:
        return None, 'ATR非法'
    buffer = max(atr * kStopBufferAtr, pair.entryLiquidity.mid * 0.0005)
    stop = pair.entryLiquidity.low - buffer if pair.side == kLong else pair.entryLiquidity.high + buffer
    if (pair.side == kLong and not stop < pair.reclaimPrice) or (pair.side == kShort and not stop > pair.reclaimPrice):
        return None, '止损方向错误'
    if not pair.targetPois:
        return None, '无对侧POI目标'
    if not any(ob.state in ('fresh', 'mitigated') for ob in pair.orderBlocks):
        return None, '无有效4H OB'
    state = PlanState(pair, stop, pair.targetPois[0].low if pair.side == kLong else pair.targetPois[0].high)
    state.obValid = any(ob.state in ('fresh', 'mitigated') for ob in pair.orderBlocks)
    return state, ''


def buildBreak(plan: PlanState, pools: tuple[LiquidityPool, ...], atr: float) -> tuple[BreakState | None, str]:
    '反转失效后的相反方向剧本; 目标取反方向下一层结构池'
    if atr <= 0:
        return None, 'ATR非法'
    breakSide = kShort if plan.side == kLong else kLong
    buffer = max(atr * kStopBufferAtr, plan.invalidatePrice * 0.0005)
    stop = plan.invalidatePrice + buffer if breakSide == kShort else plan.invalidatePrice - buffer
    targets = nextTargets(pools, breakSide, plan.invalidatePrice)
    if not targets:
        return None, '无BREAK目标'
    target = targets[0].low if breakSide == kLong else targets[0].high
    return BreakState(plan.pair, stop, target), ''
