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

    @property
    def mode(self) -> str:
        'LONG(支撑) / SHORT(阻力) 是区间反应; 反方向是突破/跌破'
        return 'RANGE' if (self.side == 'LONG') == (self.reaction.side == 'S') else 'BREAKOUT'


@dataclass(frozen=True)
class PoiScript:
    '1H 生成后冻结的剧本几何; 执行层不能再按资金/评分修改方向、止损或目标'

    pair: PoiPair
    stopPrice: float
    targetPrice: float
    targetPoi: PoiZone | None = None
    atr: float = 0.0
    createdAt: float = 0.0

    @property
    def id(self) -> str:
        # 几何变化视为新剧本; 同一几何跨1H重复生成时ID保持不变, 便于执行层只做一次
        pair = self.pair
        target = self.targetPoi.key if self.targetPoi is not None else ''
        return (f'{pair.id}:{pair.reaction.low:.6g}:{pair.reaction.high:.6g}:'
                f'{pair.entryLiquidity.low:.6g}:{pair.entryLiquidity.high:.6g}:'
                f'{self.stopPrice:.6g}:{self.targetPrice:.6g}:{target}')

    @property
    def side(self) -> str:
        return self.pair.side

    @property
    def tier(self) -> str:
        return self.pair.tier

    @property
    def reaction(self) -> PoiZone:
        return self.pair.reaction

    @property
    def entryLiquidity(self) -> LiquidityPool:
        return self.pair.entryLiquidity


@dataclass(frozen=True)
class LiquidityEvent:
    '1m 监控事件; 数值字段用于日志明细, 不是交易方向信号'

    kind: str
    label: str = ''
    side: str = ''
    price: float = 0.0
    previous: float = 0.0
    current: float = 0.0
    changePct: float = 0.0
    poolId: str = ''
    detail: str = ''
    at: float = 0.0


@dataclass(frozen=True)
class PoolSweep:
    '单池最近一次流动性扫描状态, 供流动性因子与监控日志复用'

    poolId: str
    side: str
    low: float
    high: float
    sweptAt: float = 0.0
    extreme: float = 0.0
    reclaimedAt: float = 0.0
    reclaimed: bool = False
    lastBarAt: float = 0.0


@dataclass(frozen=True)
class VpContext:
    '4H 盘整区成交量分布; active=False 时 POC 禁入不生效'

    active: bool = False
    poc: float = 0.0
    vah: float = 0.0
    val: float = 0.0
    balanceLow: float = 0.0
    balanceHigh: float = 0.0
    atr4h: float = 0.0
    updatedAt: float = 0.0


@dataclass(frozen=True)
class CandleTag:
    '已收盘 1H/4H 形态观察标签; 只记录, 不参与入场硬门'

    tf: str
    name: str
    at: float
    low: float
    high: float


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
