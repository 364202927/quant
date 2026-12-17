from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from server.indicators.baseIndicators import baseIndicators, pdData


@dataclass(frozen=True)
class StructureEvent:
    '已收盘 K 线上确认的结构事件; side=1 向上, -1 向下'

    kind: str
    side: int
    price: float
    level: float
    index: int
    at: float
    tf: str
    priorTrend: int
    barStart: float = 0.0


@dataclass(frozen=True)
class StructureScan:
    events: tuple[StructureEvent, ...]
    trend: int
    lastHigh: float
    lastLow: float


class marketStructure(baseIndicators):
    """BOS/CHoCH 与趋势方向: 只用已确认的 swing 高低点和收盘价, 不重绘历史事件"""

    def init(self) -> None:
        pass

    def delimit(self, **kwargs) -> None:
        pass

    def calculate(self, data) -> pdData:
        return self._wrap(self._frame(data))

    calculateTa = calculate

    def scan(self, data, tf: str = '') -> StructureScan:
        frame = self._frame(data)
        self._require(frame, ('close', 'swing_high', 'swing_low'))
        if frame.empty:
            return StructureScan((), 0, 0.0, 0.0)
        tf = tf or '1D'
        events: list[StructureEvent] = []
        trend = 0
        lastHigh = lastLow = 0.0
        for pos, (_, row) in enumerate(frame.iterrows()):
            close = float(row['close'])
            up = lastHigh > 0 and close > lastHigh
            down = lastLow > 0 and close < lastLow
            if up and down:
                up = close - lastHigh >= lastLow - close
                down = not up
            side = 1 if up else (-1 if down else 0)
            if side:
                kind = 'CHoCH' if trend and side != trend else 'BOS'
                level = lastHigh if side > 0 else lastLow
                events.append(StructureEvent(kind, side, close, level, pos,
                                             self._barClose(frame, pos), tf, trend,
                                             self._barStart(frame, pos)))
                trend = side
                if side > 0:
                    lastHigh = 0.0
                else:
                    lastLow = 0.0
            high = self._finite(row.get('swing_high'))
            low = self._finite(row.get('swing_low'))
            if high:
                lastHigh = high
            if low:
                lastLow = low
        return StructureScan(tuple(events), trend, lastHigh, lastLow)

    def trendName(self, data, tf: str = '') -> str:
        trend = self.scan(data, tf).trend
        return 'up' if trend > 0 else ('down' if trend < 0 else 'range')

    @staticmethod
    def _finite(value) -> float:
        if value is None or pd.isna(value):
            return 0.0
        value = float(value)
        return value if value > 0 else 0.0

    @staticmethod
    def _barStart(frame: pd.DataFrame, pos: int) -> float:
        if 'candle_begin_time' not in frame.columns:
            return float(pos)
        return float(pd.Timestamp(frame['candle_begin_time'].iloc[pos]).timestamp())

    @staticmethod
    def _barClose(frame: pd.DataFrame, pos: int) -> float:
        start = marketStructure._barStart(frame, pos)
        if 'candle_begin_time' not in frame.columns or len(frame) < 2:
            return start
        diffs = pd.to_datetime(frame['candle_begin_time']).diff().dropna().dt.total_seconds()
        interval = float(diffs.median()) if not diffs.empty else 0.0
        if pos + 1 < len(frame):
            return marketStructure._barStart(frame, pos + 1)
        return start + interval
