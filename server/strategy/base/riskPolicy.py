from __future__ import annotations

from dataclasses import dataclass

from server.market import kLong, kShort

# 逆势/震荡风险系数: 保留基准风险的比例; STRESS 减仓为减少当前仓位的比例
kTrendFactor = {'aggressive': 2 / 3, 'medium': 1 / 2, 'conservative': 0.1}
kStressReduce = {'aggressive': 1 / 3, 'medium': 1 / 2, 'conservative': 0.9}
kMaxRiskMult = 1.0

kNormal, kFragile, kStress, kDataBlind = 'NORMAL', 'FRAGILE', 'STRESS', 'DATA_BLIND'


@dataclass(frozen=True)
class RiskSignals:
    '由共享 RiskContext 汇总的风险输入; 不直接代表交易方向'

    fundingPct: float = 0.5
    oiCascade: bool = False
    moveAtr: float = 0.0
    liqRatio: float = 0.0
    depthDrop: float = 0.0
    dataOk: bool = True


def trendFactor(style: str, trend1d: str, side: str) -> float:
    '1D 对齐=1; 逆势/震荡按风格降档; 未知趋势=0'
    if style not in kTrendFactor:
        raise ValueError(f'未知风险风格: {style}')
    if trend1d not in ('up', 'down', 'range'):
        return 0.0
    aligned = (trend1d == 'up' and side == kLong) or (trend1d == 'down' and side == kShort)
    return 1.0 if aligned else kTrendFactor[style]


def stressReduce(style: str) -> float:
    if style not in kStressReduce:
        raise ValueError(f'未知风险风格: {style}')
    return kStressReduce[style]


def classifyRisk(signals: RiskSignals) -> str:
    'STRESS 需要价格/OI/强平同时确认; FRAGILE 是尚未确认的拥挤'
    if not signals.dataOk:
        return kDataBlind
    movement = abs(signals.moveAtr)
    if signals.oiCascade and movement >= 2.0:
        return kStress
    if signals.liqRatio >= 3.0 and movement >= 1.0:
        return kStress
    if signals.depthDrop >= 0.6 and movement >= 1.0:
        return kStress
    if signals.fundingPct >= 0.95 or signals.fundingPct <= 0.05:
        return kFragile
    if signals.oiCascade or signals.depthDrop >= 0.35 or signals.liqRatio >= 2.0:
        return kFragile
    return kNormal
