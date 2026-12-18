from __future__ import annotations

from dataclasses import dataclass

import pandas as pd
from server.indicators.trend.fvg import fvg
from server.indicators.trend.liquidityPool import LiquidityPool, liquidityPool
from server.indicators.trend.marketStructure import StructureEvent, marketStructure
from server.indicators.trend.orderBlock import OrderBlock, orderBlock
from server.indicators.trend.poi import PoiZone, poi
from server.strategy.monitor.poiAssembler import (buildReactionPairs, buildSecondary,
                                                    validateReactions)
from server.strategy.monitor.poiModels import PoiPair


@dataclass(frozen=True)
class StructureData:
    '1D反应 + 次级 + 全量流动性池 + 4H OB + 全量结构事件'

    reactions: tuple[PoiZone, ...]
    pools: tuple[LiquidityPool, ...]
    blocks: tuple[OrderBlock, ...]
    events: tuple[StructureEvent, ...]
    pairs: tuple[PoiPair, ...]
    trend1d: str
    atr1d: float
    activeReactions: tuple[PoiZone, ...] = ()
    warnings: tuple[str, ...] = ()
    atr4h: float = 0.0
    secondaries: tuple[PoiZone, ...] = ()


class structureBuilder:
    """纯结构装配; 不读网络、不写状态, 由 poiSentinel 调用"""

    def __init__(self):
        self._poi = poi()
        self._ms = marketStructure()
        self._ob = orderBlock()
        self._fvg = fvg()
        self._liquidity = liquidityPool()

    def build(self, frame1d, frame4h, frame1h, price: float, generate: bool = True,
              consumed: set[str] | None = None, reeval: bool = False) -> StructureData:
        atr1d = self._last(frame1d, 'atr')
        if frame1d.empty or atr1d <= 0:
            return StructureData((), (), (), (), (), 'range', 0.0,
                                 warnings=('NO_1D_DATA',))
        atr4h = self._last(frame4h, 'atr')
        scan1d = self._ms.scan(frame1d, '1D')
        scan4h = self._ms.scan(frame4h, '4h') if not frame4h.empty else None
        events = scan1d.events[-20:] + (scan4h.events[-60:] if scan4h else ())
        blocks = self._ob.levels(frame4h, scan4h.events, '4h') if scan4h else ()
        zones1d = tuple(self._poi.levels(frame1d, '1D', mode='body'))
        zones4h = tuple(self._poi.levels(frame4h, '4h', mode='body')) if not frame4h.empty else ()
        zones1h = tuple(self._poi.levels(frame1h, '1h', mode='body')) if not frame1h.empty else ()
        parents = validateReactions(zones1d, zones4h)
        pools1d = self._liquidity.pools(frame1d, '1D', price)
        pools4h = self._liquidity.pools(frame4h, '4h', price) if not frame4h.empty else ()
        pools1h = self._liquidity.pools(frame1h, '1h', price) if not frame1h.empty else ()
        lowerPools = pools4h + pools1h
        candidates = self._candidates(zones4h, zones1h, blocks, frame4h, atr4h or atr1d)
        secondaries = self._secondaries(parents, candidates, price, atr4h or atr1d, pools1d,
                                        self._last(frame1h, 'close'), self._last(frame4h, 'close'),
                                        consumed, reeval)
        reactions = parents + tuple(zone for zone in secondaries if zone.state == 'fresh')
        if not generate:
            return StructureData(reactions, pools1d + lowerPools, blocks, events, (), self._trend(scan1d), atr1d,
                                 atr4h=atr4h, secondaries=secondaries)
        pairs, active, warnings = buildReactionPairs(
            parents, secondaries, pools1d, lowerPools,
            blocks, price, atr1d, atr4h)
        return StructureData(reactions, pools1d + lowerPools, blocks, events, pairs,
                             self._trend(scan1d), atr1d, active, warnings, atr4h, secondaries)

    def _candidates(self, zones4h: tuple[PoiZone, ...], zones1h: tuple[PoiZone, ...],
                    blocks: tuple[OrderBlock, ...], frame4h, atr: float) -> tuple[PoiZone, ...]:
        '4H/1H实体位 + 4H OB + 4H FVG; 次级构造只使用这层非估算来源'
        out = list(zones4h) + list(zones1h)
        out.extend(self._obZones(blocks, atr))
        if not frame4h.empty:
            fvgs = self._fvg.levels(frame4h, '4h')
            out.extend(self._fvgZones(fvgs, atr))
        return tuple(out)

    @staticmethod
    def _obZones(blocks: tuple[OrderBlock, ...], atr: float) -> list[PoiZone]:
        return [PoiZone(low=ob.low, high=ob.high, mid=(ob.low + ob.high) * 0.5,
                        weight=1.0, side='S' if ob.side > 0 else 'R',
                        kind='L' if ob.side > 0 else 'H', tf='4h',
                        state='fresh' if ob.state in ('fresh', 'mitigated') else 'broken',
                        touches=1, sources=(('4h', 'OB', ob.originAt),), atr=atr,
                        startAt=ob.originAt, lastAt=ob.createdAt,
                        sourceAts=(ob.originAt,)) for ob in blocks]

    @staticmethod
    def _fvgZones(fvgs, atr: float) -> list[PoiZone]:
        return [PoiZone(low=item.low, high=item.high, mid=(item.low + item.high) * 0.5,
                        weight=1.0, side='S' if item.side > 0 else 'R',
                        kind='L' if item.side > 0 else 'H', tf='4h',
                        state='fresh' if item.state in ('fresh', 'mitigated') else 'broken',
                        touches=1, sources=(('4h', 'FVG', item.createdAt),), atr=atr,
                        startAt=item.createdAt, lastAt=item.createdAt,
                        sourceAts=(item.createdAt,)) for item in fvgs]

    @staticmethod
    def _secondaries(parents: tuple[PoiZone, ...], candidates: tuple[PoiZone, ...],
                     price: float, atr4h: float, pools: tuple[LiquidityPool, ...],
                     close1h: float, close4h: float,
                     consumed: set[str] | None, reeval: bool) -> tuple[PoiZone, ...]:
        out = {}
        for parent in sorted(parents, key=lambda item: abs(item.mid - price)):
            zone = buildSecondary(parent, candidates, price, atr4h, pools, close1h, close4h,
                                  consumed, reeval)
            if zone is None or zone.key in out:
                continue
            out[zone.key] = zone
        return tuple(out.values())

    @staticmethod
    def _trend(scan) -> str:
        return 'up' if scan.trend > 0 else ('down' if scan.trend < 0 else 'range')

    @staticmethod
    def _last(frame: pd.DataFrame, col: str) -> float:
        if frame.empty or col not in frame.columns:
            return 0.0
        value = float(pd.to_numeric(frame[col], errors='coerce').iloc[-1])
        return value if value > 0 else 0.0
