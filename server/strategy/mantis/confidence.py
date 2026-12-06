from __future__ import annotations
from dataclasses import dataclass
from typing import TYPE_CHECKING
from server.market import kLong, kShort

if TYPE_CHECKING:
    from server.strategy.mantis.main import Playbook
    from server.strategy.monitor.poiSentinel import PoiZone

# 触发置信度门槛: >= 该值才下单, 低于则进入低置信等待
kMinConfidence = 0.70
# 六维权重, 合计 1.00
kWeights = {'subtype': 0.25, 'rvol': 0.15, 'cvd': 0.20, 'spot': 0.10, 'oi': 0.15, 'poi': 0.10, 'macro': 0.05}
# 亚型基分: 扫损翻转最可靠, 突破回踩次之, 未触即转最弱
kSubtypeBase = {'SWEEP': 1.0, 'BREAK': 0.88, 'REJECT': 0.72}


@dataclass(frozen=True)
class Flow:
    '资金流快照: 永续主动失衡 / 现货失衡 / 持仓量变化(持仓变化本身不分方向)'
    pImb: float = 0.0
    sImb: float = 0.0
    dOi: float = 0.0


@dataclass(frozen=True)
class Trigger:
    '价格行为触发: 剧本 + 亚型 + 扫损极值 + 触发K线 RVOL 分位'
    plan: 'Playbook'
    subtype: str
    extreme: float = 0.0
    rvolPct: float = 0.0


def _signed(value: float, side: str) -> float:
    '把失衡度折算到"顺向为正"'
    return value if side == kLong else -value


def _rvolScore(rvolPct: float) -> float:
    '量能分位: 越高越可信'
    if rvolPct >= 0.99:
        return 1.0
    if rvolPct >= 0.95:
        return 0.80
    if rvolPct >= 0.90:
        return 0.55
    return 0.0


def _cvdScore(pImb: float) -> float:
    '永续主动失衡: 必须同向, 越强越高'
    if pImb > 0.15:
        return 1.0
    if pImb > 0.05:
        return 0.60
    return 0.0


def _spotScore(sImb: float) -> float:
    '现货只要不反向即可, 明确同向再加分'
    if sImb >= 0.10:
        return 1.0
    if sImb >= -0.10:
        return 0.60
    return 0.0


def _oiScore(dOi: float) -> float:
    '持仓量: 顺势增仓优于减仓(减仓多为平仓驱动)'
    if dOi > 0.005:
        return 1.0
    if dOi > -0.005:
        return 0.55
    return 0.0


def _poiScore(weight: int) -> float:
    'POI 星级: 多周期共振位权重高'
    if weight >= 7:
        return 1.0
    if weight >= 4:
        return 0.70
    return 0.40


def _macroScore(macro: str, side: str) -> float:
    '宏观一致度: 顺宏观满分, 震荡次之, 逆宏观不给分'
    bullish = macro in ('BULLISH', 'PRICE_DISCOVERY')
    if (bullish and side == kLong) or (macro == 'BEARISH' and side == kShort):
        return 1.0
    return 0.60 if macro == 'RANGE' else 0.0


def calcConfidence(trigger: Trigger, flow: Flow, poi: PoiZone, macro: str) -> tuple[float, dict]:
    '剧本触发置信度(0~1)与各维度明细(供日志与调参); 只做打分, 不做任何流程决策'
    side = trigger.plan.side
    parts = {
        'subtype': kSubtypeBase.get(trigger.subtype, 0.60),
        'rvol': _rvolScore(trigger.rvolPct),
        'cvd': _cvdScore(_signed(flow.pImb, side)),
        'spot': _spotScore(_signed(flow.sImb, side)),
        'oi': _oiScore(flow.dOi),
        'poi': _poiScore(poi.weight),
        'macro': _macroScore(macro, side),
    }
    score = sum(kWeights[key] * value for key, value in parts.items())
    return round(score, 4), parts
