from __future__ import annotations

from dataclasses import dataclass

from server.indicators.other.orderbookEvidence import DepthFeatures
from server.indicators.trend.liquidityPool import LiquidityPool
from server.indicators.trend.orderBlock import OrderBlock
from server.indicators.trend.poi import PoiZone


@dataclass(frozen=True)
class PoiPair:
    '当前 active 反应端(次级或1D) + 局部流动性端 + 对侧POI目标'

    id: str
    side: str
    reaction: PoiZone
    entryLiquidity: LiquidityPool
    targetPois: tuple[PoiZone, ...] = ()
    orderBlocks: tuple[OrderBlock, ...] = ()
    state: str = 'CANDIDATE'
    sessionId: str = ''
    createdAt: float = 0.0
    reason: str = ''
    parentReaction: PoiZone | None = None
    secondaryReaction: PoiZone | None = None
    tier: str = 'PRIMARY'

    @property
    def reclaimPrice(self) -> float:
        return self.reaction.mid

    @property
    def invalidatePrice(self) -> float:
        return self.reaction.low if self.side in ('LONG', 'S') else self.reaction.high


@dataclass(frozen=True)
class RiskContext:
    '共享风险快照: 只描述市场，不产生方向入场信号'

    trend1d: str = 'range'
    riskState: str = 'NORMAL'
    fundingPct: float = 0.5
    fundingAge: float = 0.0
    oiCascade: bool = False
    actualLiqLong: float = 0.0
    actualLiqShort: float = 0.0
    depth: DepthFeatures | None = None
    alerts: tuple[str, ...] = ()
    snapshotAt: float = 0.0
    dataOk: bool = True
