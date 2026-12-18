from __future__ import annotations

import time
from dataclasses import dataclass, replace

import pandas as pd

from server.indicators.other.orderbookEvidence import orderbookEvidence
from server.indicators.trend.liquidityPool import LiquidityPool
from server.strategy.base.riskPolicy import RiskSignals, classifyRisk
from server.strategy.monitor.poiModels import (LiquidityEvent, PoolSweep, RiskContext)

kWallPull = 0.5
kDepthDrop = 0.35
kImbalanceShift = 0.35
kLiqSpike = 2.0
kDepthMaxAge = 90.0


@dataclass(frozen=True)
class LiquidityInput:
    '已取好的数据; 不在这里访问账户或网络'

    frame5: pd.DataFrame
    heat: pd.DataFrame
    frame1m: pd.DataFrame
    pools: tuple[LiquidityPool, ...]
    price: float
    atr: float
    fundingPct: float = 0.5
    fundingAge: float = 0.0
    trend1d: str = 'range'
    now: float = 0.0


@dataclass(frozen=True)
class LiquidityScan:
    risk: RiskContext
    events: tuple[LiquidityEvent, ...]
    sweeps: tuple[PoolSweep, ...]
    dataOk: bool


class liquidityMonitor:
    '1m 盘口/强平/结构池监控; 维护池扫损状态, 输出风险上下文和可打印事件'

    def __init__(self):
        self._orderbook = orderbookEvidence()
        self._sweeps: dict[str, PoolSweep] = {}

    def scan(self, data: LiquidityInput) -> LiquidityScan:
        now = data.now or time.time()
        frame5 = data.frame5 if data.frame5 is not None else pd.DataFrame()
        frame1m = data.frame1m if data.frame1m is not None else pd.DataFrame()
        depth = self._orderbook.features(data.heat, data.atr)
        depthFresh = depth.valid and now - depth.snapshotAt <= kDepthMaxAge
        dataOk = bool(depthFresh and not frame5.empty and not frame1m.empty)
        liqLong, liqShort = self._liqVolumes(frame5)
        liqRatio = self._liqRatio(frame5, liqLong + liqShort)
        moveAtr = self._moveAtr(frame5)
        oiCascade = bool(frame5['oi_cascade'].iloc[-1]) if 'oi_cascade' in frame5 and not frame5.empty else False
        riskState = classifyRisk(RiskSignals(
            fundingPct=data.fundingPct, oiCascade=oiCascade, moveAtr=moveAtr,
            liqRatio=liqRatio, depthDrop=depth.depthDrop, dataOk=dataOk))
        events = list(self._depthEvents(depth, now, dataOk, frame5, frame1m))
        poolSweeps, sweepEvents = self._poolEvents(data, frame1m, now)
        events.extend(sweepEvents)
        risk = RiskContext(
            trend1d=data.trend1d, riskState=riskState, fundingPct=data.fundingPct,
            fundingAge=data.fundingAge, oiCascade=oiCascade,
            actualLiqLong=liqLong, actualLiqShort=liqShort, depth=depth,
            alerts=tuple(sorted({event.kind for event in events} | {
                name for name, hit in (
                    ('FUNDING_EXTREME', data.fundingPct >= 0.95 or data.fundingPct <= 0.05),
                    ('OI_CASCADE', oiCascade)) if hit})),
            snapshotAt=depth.snapshotAt if depth.valid else now, dataOk=dataOk)
        return LiquidityScan(risk=risk, events=tuple(events), sweeps=poolSweeps, dataOk=dataOk)

    def _depthEvents(self, depth, now: float, dataOk: bool, frame5: pd.DataFrame,
                     frame1m: pd.DataFrame):
        if not dataOk:
            reasons = []
            if not depth.valid or now - depth.snapshotAt > kDepthMaxAge:
                reasons.append('盘口缺失或过期')
            if frame5.empty:
                reasons.append('5m数据缺失')
            if frame1m.empty:
                reasons.append('1m K线缺失')
            yield LiquidityEvent(kind='DATA_BLIND', detail=' / '.join(reasons), at=now)
        if depth.valid and now - depth.snapshotAt <= kDepthMaxAge:
            for change in depth.wallChanges:
                if change.changePct >= kWallPull:
                    yield LiquidityEvent(
                        kind='WALL_PULL', side=change.side, price=change.price,
                        previous=change.previous, current=change.current,
                        changePct=change.changePct, at=now)
            if depth.depthDrop >= kDepthDrop:
                yield LiquidityEvent(
                    kind='DEPTH_DROP', previous=1.0, current=depth.depthRatio,
                    changePct=depth.depthDrop, at=now,
                    detail=f'spread={depth.spreadBps:.1f}bps samples={depth.samples}')
            if abs(depth.imbalance) >= kImbalanceShift:
                yield LiquidityEvent(
                    kind='IMBALANCE_SHIFT', current=depth.imbalance, at=now,
                    side='bid' if depth.imbalance > 0 else 'ask',
                    detail=f'bid={depth.bidDepth:.0f} ask={depth.askDepth:.0f}')
        of5 = self._liqSpike(frame5, now)
        if of5 is not None:
            yield of5

    def _liqSpike(self, frame5: pd.DataFrame, now: float) -> LiquidityEvent | None:
        liqLong, liqShort = self._liqVolumes(frame5)
        ratio = self._liqRatio(frame5, liqLong + liqShort)
        if ratio < kLiqSpike:
            return None
        return LiquidityEvent(
            kind='LIQ_SPIKE', previous=1.0, current=ratio,
            changePct=ratio - 1.0, at=now,
            detail=f'long={liqLong:.0f} short={liqShort:.0f} 粒度=5m')

    def _poolEvents(self, data: LiquidityInput, frame1m: pd.DataFrame, now: float):
        if frame1m.empty or data.pools is None:
            return tuple(self._sweeps.values()), ()
        bar = frame1m.iloc[-1]
        high, low, close = float(bar['high']), float(bar['low']), float(bar['close'])
        barAt = now
        if 'candle_begin_time' in frame1m.columns:
            try:
                barAt = float(pd.Timestamp(bar['candle_begin_time']).timestamp())
            except (TypeError, ValueError):
                barAt = now
        events = []
        for pool in data.pools:
            if pool.side not in ('S', 'R'):
                continue
            for direction in (pool.side,):
                key = f'{pool.id}:{direction}'
                previous = self._sweeps.get(key)
                hit = low <= pool.low if direction == 'S' else high >= pool.high
                extreme = low if direction == 'S' else high
                reclaim = close >= pool.high if direction == 'S' else close <= pool.low
                newState, event = self._nextSweep(
                    pool, previous, direction, hit, reclaim, extreme, now, barAt)
                if newState is not None:
                    self._sweeps[key] = newState
                if event is not None:
                    events.append(event)
        return tuple(self._sweeps.values()), tuple(events)

    @staticmethod
    def _nextSweep(pool: LiquidityPool, previous: PoolSweep | None, direction: str,
                   hit: bool, reclaim: bool, extreme: float,
                   now: float, barAt: float = 0.0) -> tuple[PoolSweep | None, LiquidityEvent | None]:
        '扫损状态: 新扫/首次收回各出一次日志; 最新1m是否收回持续更新'
        if previous is not None and barAt and previous.lastBarAt == barAt:
            return previous, None
        if hit:
            newHit = previous is None or previous.reclaimed
            if newHit:
                state = PoolSweep(poolId=pool.id, side=direction,
                                  low=pool.low, high=pool.high, sweptAt=now,
                                  extreme=extreme, reclaimed=reclaim,
                                  reclaimedAt=now if reclaim else 0.0, lastBarAt=barAt)
                event = LiquidityEvent(
                    kind='POOL_SWEPT', poolId=pool.id, side=direction,
                    price=pool.low if direction == 'S' else pool.high,
                    previous=pool.low if direction == 'S' else pool.high,
                    current=extreme, at=now, detail='扫损')
                return state, event
            state = replace(previous, extreme=min(previous.extreme, extreme)
                            if direction == 'S' else max(previous.extreme, extreme),
                            reclaimed=reclaim, reclaimedAt=now if reclaim else 0.0,
                            lastBarAt=barAt)
            event = None
            if reclaim and not previous.reclaimed:
                event = LiquidityEvent(kind='POOL_SWEPT', poolId=pool.id, side=direction,
                                       price=pool.low if direction == 'S' else pool.high,
                                       current=extreme, at=now, detail='收回')
            return state, event
        if previous is None:
            return None, None
        event = None
        if reclaim and not previous.reclaimed:
            event = LiquidityEvent(kind='POOL_SWEPT', poolId=pool.id, side=direction,
                                   price=pool.low if direction == 'S' else pool.high,
                                   current=extreme, at=now, detail='收回')
        return replace(previous, reclaimed=reclaim,
                       reclaimedAt=now if reclaim else 0.0, lastBarAt=barAt), event

    @staticmethod
    def _liqVolumes(frame: pd.DataFrame) -> tuple[float, float]:
        if frame.empty or 'liq_long_vol' not in frame or 'liq_short_vol' not in frame:
            return 0.0, 0.0
        return (float(frame['liq_long_vol'].fillna(0.0).iloc[-1]),
                float(frame['liq_short_vol'].fillna(0.0).iloc[-1]))

    @staticmethod
    def _liqRatio(frame: pd.DataFrame, current: float) -> float:
        if current <= 0 or frame.empty:
            return 0.0
        if 'liq_long_vol' not in frame or 'liq_short_vol' not in frame:
            return 0.0
        values = (frame['liq_long_vol'].fillna(0.0) + frame['liq_short_vol'].fillna(0.0)).astype(float)
        base = values.iloc[-21:-1].median() if len(values) > 1 else 0.0
        return current / base if base > 0 else 0.0

    @staticmethod
    def _moveAtr(frame: pd.DataFrame) -> float:
        if frame.empty or 'atr' not in frame or 'close' not in frame or len(frame) < 4:
            return 0.0
        atr = float(frame['atr'].iloc[-1])
        if atr <= 0:
            return 0.0
        close = float(frame['close'].iloc[-1]) - float(frame['close'].shift(3).iloc[-1])
        return abs(close) / atr
