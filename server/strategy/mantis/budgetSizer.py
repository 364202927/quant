from __future__ import annotations

import math
from dataclasses import dataclass

from server.market import kMaxMarginUse
from server.strategy.base.riskPolicy import (kDataBlind, kFragile, kNormal,
                                             kStress, trendFactor)
from server.strategy.mantis.qualityScore import QualityResult
from server.strategy.monitor.poiModels import PoiScript
from server.strategy.monitor.poiScript import kMinRRFloor
from server.utils.science import kRoundTripRate

kBaseMarginPct = 0.05
kMarginRangePct = 0.10
kMaxMarginPct = 0.15
kMaxLossPct = 0.20


@dataclass(frozen=True)
class StylePolicy:
    minQuality: float
    highQuality: float
    lossPct: float
    minRR: float
    marginTilt: float


kStyles = {
    'aggressive': StylePolicy(0.40, 0.85, 0.20, kMinRRFloor, 0.02),
    'medium': StylePolicy(0.55, 0.85, 0.10, kMinRRFloor, 0.0),
    'conservative': StylePolicy(0.70, 0.85, 0.05, 2.0, -0.02),
}


@dataclass(frozen=True)
class SizingContext:
    equity: float
    price: float
    trend1d: str = 'range'
    riskState: str = kNormal
    halfRisk: bool = False
    leverageCap: int = 1


@dataclass(frozen=True)
class SizingResult:
    quality: float
    marginBudgetPct: float
    marginBudget: float
    lossCapPct: float
    riskBudget: float
    riskUnitPct: float
    notional: float
    leverage: int
    marginUsed: float
    maxLoss: float
    stopDistPct: float
    rr: float


def stylePolicy(style: str) -> StylePolicy | None:
    return kStyles.get(style)


def marginBudgetPct(quality: float, style: str) -> float:
    '质量映射本金预算: 5% + 10%×Q + 风格偏移, 夹在5%~15%'
    policy = stylePolicy(style)
    if policy is None:
        return 0.0
    value = kBaseMarginPct + kMarginRangePct * max(0.0, min(1.0, quality)) + policy.marginTilt
    return max(kBaseMarginPct, min(kMaxMarginPct, value))


def sizeByQuality(script: PoiScript, quality: QualityResult, style: str,
                  context: SizingContext) -> SizingResult | str:
    '止损优先: 先定被止损结构, 再由 Q 定本金预算/杠杆并压缩名义; 失败返回原因字符串'
    policy = stylePolicy(style)
    if policy is None:
        return f'未知风险风格: {style}'
    if not quality.evidenceOk:
        return '无真实成交流/流动性证据'
    if quality.quality < policy.minQuality:
        return f'Q={quality.quality:.1%}<{policy.minQuality:.1%}'
    if quality.rr < policy.minRR:
        return f'RR={quality.rr:.2f}<{policy.minRR:.2f}'
    if context.riskState in (kStress, kDataBlind):
        return f'风险状态 {context.riskState} 禁止新开'
    if context.equity <= 0 or context.price <= 0:
        return '账户权益或价格非法'
    stopDistPct = abs(context.price - script.stopPrice) / context.price
    if stopDistPct <= 0 or not math.isfinite(stopDistPct):
        return '止损距离非法'
    leverageCap = min(int(context.leverageCap), int(math.floor(kMaxMarginUse / stopDistPct)))
    if leverageCap < 1:
        return '杠杆安全下限不满足'
    trend = trendFactor(style, context.trend1d, script.side)
    if trend <= 0:
        return '1D趋势系数拦截'
    stateMult = 0.5 if context.riskState == kFragile else 1.0
    halfMult = 0.5 if context.halfRisk else 1.0
    budgetPct = marginBudgetPct(quality.quality, style)
    marginBudget = context.equity * budgetPct
    lossCapPct = min(kMaxLossPct, policy.lossPct)
    riskBudget = marginBudget * lossCapPct * trend * stateMult * halfMult
    # 20% 约束用净亏损口径: 止损价差之外把往返手续费/滑点也计入风险单位
    riskUnitPct = stopDistPct + kRoundTripRate
    notional = min(riskBudget / riskUnitPct, marginBudget * leverageCap)
    if not math.isfinite(notional) or notional <= 0:
        return '计算名义仓位非法'
    return SizingResult(
        quality=quality.quality, marginBudgetPct=budgetPct,
        marginBudget=marginBudget, lossCapPct=lossCapPct, riskBudget=riskBudget,
        riskUnitPct=riskUnitPct, notional=notional, leverage=leverageCap,
        marginUsed=notional / leverageCap, maxLoss=notional * riskUnitPct,
        stopDistPct=stopDistPct, rr=quality.rr)
