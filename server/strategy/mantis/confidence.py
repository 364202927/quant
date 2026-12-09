from __future__ import annotations
from dataclasses import dataclass
from typing import TYPE_CHECKING, Mapping

import pandas as pd
from server.indicators.baseIndicators import lastValue
from server.market import kLong, kShort
from server.strategy.mantis.signalScore import Factor, checkWeights, kNegInf, scoreSignal

if TYPE_CHECKING:
    from server.strategy.mantis.models import Trigger

# 触发总分门槛(-1~1 的加权和, 不是概率): >= 该值才下单, 低于则进入低分等待; 初值待回测校准
kMinScore = 0.70
# 亚型基分: 扫损翻转最可靠, 突破回踩次之, 未触即转最弱
kSubtypeBase = {'SWEEP': 1.0, 'BREAK': 0.88, 'REJECT': 0.72}
kBullish = ('BULLISH', 'PRICE_DISCOVERY')

# 因子表: 帧名 -> 数据来源: perp1m/spot1m=1m 帧末行, perp5m=5m 基准帧末行, ctx=触发上下文
# 阶梯下限含等号, 得分可负(反向扣分); 负分档与 OI 分模式为初值, 待回测校准
kFactors = (
    Factor('subtype', 'ctx', 'subtype', 0.25),
    Factor('rvol', 'perp1m', 'rvol_pct', 0.15, ((0.99, 1.0), (0.95, 0.80), (0.90, 0.55), (kNegInf, 0.0))),
    Factor('cvd', 'perp1m', 'delta_imb', 0.20,
           ((0.15, 1.0), (0.05, 0.60), (-0.05, 0.0), (-0.15, -0.50), (kNegInf, -1.0)), signed=True),
    Factor('spot', 'spot1m', 'delta_imb', 0.10, ((0.10, 1.0), (-0.10, 0.60), (kNegInf, -0.50)), signed=True),
    # 突破要增仓; 扫损/拒绝的逻辑是清洗, 持仓下降(平仓/爆仓)是正常, 逆势增仓才扣分
    Factor('oiBreak', 'perp5m', 'delta_oi_5m', 0.15, ((0.005, 1.0), (-0.005, 0.30), (kNegInf, -0.50)),
           modes=('BREAK',)),
    Factor('oiFlush', 'perp5m', 'delta_oi_5m', 0.15, ((0.005, -0.30), (-0.005, 0.60), (kNegInf, 1.0)),
           modes=('SWEEP', 'REJECT')),
    Factor('poi', 'ctx', 'poiWeight', 0.10, ((7, 1.0), (4, 0.70), (kNegInf, 0.40))),
    Factor('macro', 'ctx', 'macro', 0.05, ((1, 1.0), (0, 0.60), (kNegInf, -1.0))),
)
checkWeights(kFactors, tuple(kSubtypeBase))


@dataclass(frozen=True)
class Flow:
    '资金流快照: 永续主动失衡 / 现货失衡 / 持仓量变化(持仓变化本身不分方向)'
    pImb: float = 0.0
    sImb: float = 0.0
    dOi: float = 0.0

    def signed(self, side: str) -> Flow:
        '失衡度折算成"顺向为正"(持仓变化不分方向, 原样)'
        sign = 1.0 if side == kLong else -1.0
        return Flow(self.pImb * sign, self.sImb * sign, self.dOi)


def makeFlow(perpDf: pd.DataFrame, spotDf: pd.DataFrame, dOi: float) -> Flow:
    '由永续/现货带 delta_imb 列的帧取末行构造 Flow'
    return Flow(lastValue(perpDf, 'delta_imb'), lastValue(spotDf, 'delta_imb'), dOi)


def macroAlign(macro: str, side: str) -> int:
    '宏观一致度: 顺宏观 1 / 震荡 0 / 逆宏观 -1(闸门风险倍数与打分共用)'
    if (macro in kBullish and side == kLong) or (macro == 'BEARISH' and side == kShort):
        return 1
    return 0 if macro == 'RANGE' else -1


def flowOk(side: str, mode: str, flow: Flow, pMin: float = 0.10, needOi: bool = True) -> bool:
    """资金流闸门: 突破单需主动失衡顺势(>pMin)+现货不反向+(needOi 时)增仓; 反转单只排除对手方巨量增仓推进
    1h 编译剧本用默认值, 1m 突破触发用 pMin=0.15, needOi=False"""
    fs = flow.signed(side)
    if mode == 'BREAK':
        return fs.pImb > pMin and fs.sImb >= -0.10 and (flow.dOi >= 0 or not needOi)
    return not (fs.pImb < -0.35 and flow.dOi > 0.01)


def calcScore(trigger: Trigger, frames: Mapping[str, Mapping]) -> tuple[float, dict[str, float]]:
    """剧本触发总分与各因子贡献(供日志与调参); 只打分, 不做流程决策
    frames: {'perp1m': 行, 'spot1m': 行, 'perp5m': 行}"""
    plan = trigger.plan
    rows = {**frames, 'ctx': {'subtype': kSubtypeBase[trigger.subtype], 'poiWeight': plan.poi.weight,
                              'macro': macroAlign(plan.macro, plan.side)}}
    return scoreSignal(kFactors, rows, 1 if plan.side == kLong else -1, trigger.subtype)
