from __future__ import annotations

from dataclasses import dataclass

from server.strategy.base.riskPolicy import kDataBlind, kStress
from server.strategy.mantis.budgetSizer import stylePolicy
from server.strategy.mantis.models import HoldingPos, PositionAction, TrackedScript
from server.strategy.monitor.poiScript import reactionStop
from server.utils.science import kRoundTripRate

kMaxAdds = 2
kAddRiskMult = 0.5
kMaxTotalRiskMult = {'aggressive': 2.0, 'medium': 1.5, 'conservative': 1.0}


@dataclass(frozen=True)
class PositionContext:
    style: str
    price: float
    riskState: str = 'NORMAL'


def planActions(holding: HoldingPos, scripts: tuple[TrackedScript, ...],
                context: PositionContext) -> tuple[PositionAction, ...]:
    '纯动作决策; 发单、加减仓数量、风险结算由策略层执行'
    policy = stylePolicy(context.style)
    if policy is None:
        return ()
    actions = []
    for tracked in scripts:
        script = tracked.script
        if tracked.used or tracked.entered or script.id in holding.usedScripts:
            continue
        if script.side == holding.side:
            action = _sameSide(holding, tracked, context, policy)
        else:
            action = _opposite(holding, tracked, context, policy)
        if action is not None:
            actions.append(action)
    return tuple(actions)


def _sameSide(holding: HoldingPos, tracked: TrackedScript, context: PositionContext,
              policy) -> PositionAction | None:
    script = tracked.script
    if tracked.inside and tracked.quality is not None:
        if _canAdd(holding, tracked, context, policy):
            candidate = reactionStop(script)
            trail = candidate if _isProfitSide(holding, script) and _stopImproves(
                holding, candidate, context.price) else 0.0
            return PositionAction(kind='ADD', scriptId=script.id, stopPrice=trail,
                                  reason='同向高分加仓')
    candidate = reactionStop(script)
    if not _isProfitSide(holding, script):
        return None
    if not _stopImproves(holding, candidate, context.price):
        return None
    return PositionAction(kind='TRAIL_STOP', scriptId=script.id, stopPrice=candidate,
                          reason='盈利侧同向POI上移止损')


def _canAdd(holding: HoldingPos, tracked: TrackedScript, context: PositionContext,
            policy) -> bool:
    quality = tracked.quality
    if quality is None or not quality.evidenceOk or quality.quality < policy.highQuality:
        return False
    if quality.rr < policy.minRR:
        return False
    if context.riskState in (kStress, kDataBlind):
        return False
    if tracked.script.id in holding.usedScripts:
        return False
    if holding.addCount >= kMaxAdds:
        return False
    if holding.totalRisk >= holding.initialRisk * kMaxTotalRiskMult.get(context.style, 1.0):
        return False
    if holding.inProfit(context.price):
        return _stopAtBreakEven(holding)
    original = holding.script.pair.entryLiquidity
    return original.low <= context.price <= original.high


def _opposite(holding: HoldingPos, tracked: TrackedScript, context: PositionContext,
              policy) -> PositionAction | None:
    quality = tracked.quality
    script = tracked.script
    if not tracked.inside or quality is None or not quality.evidenceOk:
        return None
    if quality.quality < policy.minQuality:
        return None
    if quality.rr < policy.minRR:
        return None
    profitable = holding.inProfit(context.price) or holding.atTarget(context.price)
    canOpenReverse = context.riskState not in (kStress, kDataBlind)
    if quality.quality >= policy.highQuality and profitable and canOpenReverse:
        return PositionAction(kind='REVERSE', scriptId=script.id, fraction=1.0,
                              reason='反向高分且已盈利/到目标区')
    candidate = _breakEven(holding)
    canMove = _stopImproves(holding, candidate, context.price) and profitable
    return PositionAction(kind='REDUCE', scriptId=script.id, fraction=0.5,
                          stopPrice=candidate if canMove else 0.0,
                          reason='反向剧本减仓' if not canMove else '反向剧本减仓并上移止损')


def _isProfitSide(holding: HoldingPos, script) -> bool:
    reaction = script.pair.reaction
    if holding.isLong:
        return reaction.low > holding.entryPrice
    return reaction.high < holding.entryPrice


def _stopImproves(holding: HoldingPos, candidate: float, price: float) -> bool:
    if holding.isLong:
        return holding.stopPrice < candidate < price
    return price < candidate < holding.stopPrice


def _stopAtBreakEven(holding: HoldingPos) -> bool:
    candidate = _breakEven(holding)
    return holding.stopPrice >= candidate if holding.isLong else holding.stopPrice <= candidate


def _breakEven(holding: HoldingPos) -> float:
    rate = kRoundTripRate
    return holding.entryPrice * (1 + rate) if holding.isLong else holding.entryPrice * (1 - rate)
