from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from server.indicators.baseIndicators import baseIndicators, pdData
from server.indicators.trend.marketStructure import StructureEvent


@dataclass(frozen=True)
class OrderBlock:
    'BOS 前最后一根反向K线; 入场允许 mitigated, 但必须未被收盘破坏'

    id: str
    side: int
    low: float
    high: float
    originAt: float
    createdAt: float
    tf: str
    state: str
    firstTouchedAt: float = 0.0
    brokenAt: float = 0.0


class orderBlock(baseIndicators):
    """order block: 起源K + 位移BOS + 后续触碰/破坏状态"""

    def __init__(self, lookback: int = 5, displacementAtr: float = 0.5):
        self._lookback = lookback
        self._displacementAtr = displacementAtr
        super().__init__()

    def init(self) -> None:
        pass

    def delimit(self, **kwargs) -> None:
        self._lookback = int(kwargs.get('lookback', self._lookback))
        self._displacementAtr = float(kwargs.get('displacementAtr', self._displacementAtr))

    def calculate(self, data) -> pdData:
        return self._wrap(self._frame(data))

    calculateTa = calculate

    def levels(self, data, events: tuple[StructureEvent, ...], tf: str = '') -> tuple[OrderBlock, ...]:
        frame = self._frame(data)
        self._require(frame, ('open', 'high', 'low', 'close'))
        if frame.empty:
            return ()
        atr = self._atr(frame)
        out = []
        for event in events:
            if event.side not in (1, -1) or event.index < 1:
                continue
            origin = self._origin(frame, event)
            if origin is None:
                continue
            originPos, row = origin
            displacement = abs(float(row['close']) - float(row['open']))
            if atr and displacement < self._displacementAtr * atr:
                continue
            low, high = float(row['low']), float(row['high'])
            state, touchedAt, brokenAt = self._state(frame, event.index, low, high, event.side)
            out.append(OrderBlock(
                id=f'{tf}:{event.side}:{self._barTime(frame, originPos):.0f}:{low:.6g}',
                side=event.side, low=low, high=high,
                originAt=self._barTime(frame, originPos),
                createdAt=event.at, tf=tf or event.tf, state=state,
                firstTouchedAt=touchedAt, brokenAt=brokenAt))
        return tuple(out)

    def _origin(self, frame: pd.DataFrame, event: StructureEvent):
        start = max(0, event.index - self._lookback)
        for pos in range(event.index - 1, start - 1, -1):
            row = frame.iloc[pos]
            if event.side > 0 and float(row['close']) < float(row['open']):
                return pos, row
            if event.side < 0 and float(row['close']) > float(row['open']):
                return pos, row
        return None

    @staticmethod
    def _state(frame: pd.DataFrame, eventIndex: int, low: float, high: float, side: int) -> tuple[str, float, float]:
        state, touched, broken = 'fresh', 0.0, 0.0
        for pos in range(eventIndex + 1, len(frame)):
            row = frame.iloc[pos]
            if side > 0:
                if float(row['close']) < low:
                    return 'broken', touched, orderBlock._barTime(frame, pos)
                if float(row['low']) <= high and not touched:
                    touched = orderBlock._barTime(frame, pos)
                    state = 'mitigated'
            else:
                if float(row['close']) > high:
                    return 'broken', touched, orderBlock._barTime(frame, pos)
                if float(row['high']) >= low and not touched:
                    touched = orderBlock._barTime(frame, pos)
                    state = 'mitigated'
        return state, touched, broken

    @staticmethod
    def _atr(frame: pd.DataFrame) -> float:
        if 'atr' in frame.columns:
            value = float(pd.to_numeric(frame['atr'], errors='coerce').iloc[-1])
            if value > 0:
                return value
        prev = frame['close'].shift()
        tr = pd.concat([(frame['high'] - frame['low']),
                        (frame['high'] - prev).abs(),
                        (frame['low'] - prev).abs()], axis=1).max(axis=1)
        return float(tr.ewm(alpha=1 / 14, adjust=False).mean().iloc[-1])

    @staticmethod
    def _barTime(frame: pd.DataFrame, pos: int) -> float:
        if 'candle_begin_time' in frame.columns:
            return float(pd.Timestamp(frame['candle_begin_time'].iloc[pos]).timestamp())
        return float(pos)
