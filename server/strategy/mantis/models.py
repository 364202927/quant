from __future__ import annotations
from dataclasses import dataclass
from typing import TYPE_CHECKING

from server.market import kLong, kShort

if TYPE_CHECKING:  # POI 数据结构由 trend.poi 指标定义, 这里只做类型标注
    from server.indicators.trend.poi import PoiZone

# (方向, 模式) => 剧本 ID
kPlanIds = {
    (kLong, 'REVERSAL'): 'LONG_AT_S1',
    (kShort, 'BREAK'): 'SHORT_BREAK_S1',
    (kShort, 'REVERSAL'): 'SHORT_AT_R1',
    (kLong, 'BREAK'): 'LONG_BREAK_R1',
}


@dataclass(frozen=True)
class TpTarget:
    '止盈目标: mid=来源 POI 中心价(0 表示 Fib/VP/ATR 外推), 持仓后按 mid 跟随 POI 刷新'
    price: float
    mid: float = 0.0
    source: str = 'POI'


@dataclass
class Playbook:
    '剧本: 到价后由 1m 价格行为扣扳机; macro=编译时的宏观态(打分用, 不再回读快照)'
    planId: str
    side: str       # LONG / SHORT
    mode: str       # REVERSAL(扫损/拒绝) / BREAK(突破回踩)
    poi: PoiZone
    tp1: TpTarget
    tp2: TpTarget
    riskMult: float
    macro: str


@dataclass(frozen=True)
class Trigger:
    '价格行为触发: 剧本 + 亚型(SWEEP/REJECT/BREAK) + 扫损极值(无则 0)'
    plan: Playbook
    subtype: str
    extreme: float = 0.0


@dataclass
class HoldingPos:
    plan: Playbook
    entryPrice: float
    stopPrice: float
    riskUnit: float
    openedAt: float
    tp1Px: float = 0.0
    tp2Px: float = 0.0
    movedBreakeven: bool = False    # 1.5R 保本只做一次
    cascadeCut: bool = False        # 反向级联应急减仓只做一次(与保本互不屏蔽)
    cascadeLocked: bool = False
    tp1Handled: bool = False
    tp1Peak: float = 0.0
    invalid1hCount: int = 0

    def rMult(self, price: float) -> float:
        '当前浮盈折算成 R 倍数(1R = 开仓时的止损距离)'
        diff = (price - self.entryPrice) if self.plan.side == kLong else (self.entryPrice - price)
        return diff / self.riskUnit if self.riskUnit > 0 else 0.0
