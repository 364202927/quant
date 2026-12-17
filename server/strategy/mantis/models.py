from __future__ import annotations
from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.market import kLong
from server.strategy.mantis.planState import PlanState

if TYPE_CHECKING:  # POI 数据结构由 trend.poi 指标定义, 这里只做类型标注
    from server.indicators.trend.poi import PoiZone


@dataclass(frozen=True)
class TpTarget:
    '止盈目标: mid=来源 POI 中心价(0 表示 Fib/VP/ATR 外推)'
    price: float
    mid: float = 0.0
    source: str = 'POI'


@dataclass
class Playbook:
    '交易计划: 方向 / 入场参考 / 结构止损 / 多阶段止盈阶梯'
    planId: str
    side: str           # LONG / SHORT
    mode: str           # REVERSAL(位内反转) / BREAK(穿越回踩)
    poi: PoiZone
    entry: float        # 参考入场价(实际按 1m 触发价成交)
    stopPrice: float    # 结构止损
    stages: tuple[TpTarget, ...]   # 止盈阶梯: 第一个=下个 POI, 之后=下个POI/VP/Fib
    riskMult: float
    macro: str

    @property
    def tp1(self) -> TpTarget:
        return self.stages[0]

    @property
    def risk(self) -> float:
        return abs(self.entry - self.stopPrice)

    @property
    def rr(self) -> float:
        '按参考入场价估算的盈亏比(以第一段为目标)'
        reward = (self.tp1.price - self.entry) if self.side == kLong else (self.entry - self.tp1.price)
        return reward / self.risk if self.risk > 0 else 0.0


@dataclass(frozen=True)
class Trigger:
    '价格行为触发: 剧本 + 亚型(SWEEP/REJECT/BREAK) + 扫损极值(无则 0)'
    plan: Playbook
    subtype: str
    extreme: float = 0.0


@dataclass
class HoldingPos:
    '新方案的持仓: plan 是 PlanState, stages 为目标价阶梯'

    plan: PlanState
    entryPrice: float
    stopPrice: float
    riskUnit: float
    openedAt: float
    stages: tuple[float, ...] = ()   # 止盈阶梯价格
    notional: float = 0.0
    realized: float = 0.0            # 已实现盈亏(含分批), 用于平仓后判胜负
    stage: int = 0                   # 下一段待触发的止盈下标
    entryMacro: str = ''             # 开仓时的宏观态, 只在"转向"时离场
    entryFunding: float = 0.5        # 开仓时的资金费率分位, 只在"转向极端"时离场
    entryPImb: float = 0.0           # 开仓时的1h顺向失衡, 只在"反向增仓"新出现时离场
    entryDOi: float = 0.0
    riskFactor: float = 1.0
    totalRisk: float = 0.0
    addCount: int = 0
    stressReduced: bool = False
    initialRisk: float = 0.0
    addSignalAt: float = 0.0
    lastAddAt: float = 0.0

    def rMult(self, price: float) -> float:
        '当前浮盈折算成 R 倍数(1R = 开仓时的止损距离)'
        diff = (price - self.entryPrice) if self.plan.side == kLong else (self.entryPrice - price)
        return diff / self.riskUnit if self.riskUnit > 0 else 0.0
