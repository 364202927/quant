from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from server.indicators.baseIndicators import baseIndicators, pdData


@dataclass(frozen=True)
class Fvg:
    '三K缺口; side=1 看多缺口, -1 看空缺口'

    id: str
    side: int
    low: float
    high: float
    createdAt: float
    tf: str
    state: str
    filledAt: float = 0.0


class fvg(baseIndicators):
    """三 K 缺口: 只输出未完全回填的 FVG, 仅作为执行区/分批参考"""

    def init(self) -> None:
        pass

    def delimit(self, **kwargs) -> None:
        pass

    def calculate(self, data) -> pdData:
        return self._wrap(self._frame(data))

    calculateTa = calculate

    def levels(self, data, tf: str = '') -> tuple[Fvg, ...]:
        frame = self._frame(data)
        self._require(frame, ('high', 'low'))
        if len(frame) < 3:
            return ()
        out = []
        for pos in range(2, len(frame)):
            first, third = frame.iloc[pos - 2], frame.iloc[pos]
            if float(first['high']) < float(third['low']):
                low, high, side = float(first['high']), float(third['low']), 1
            elif float(first['low']) > float(third['high']):
                low, high, side = float(third['high']), float(first['low']), -1
            else:
                continue
            state, filled = self._state(frame, pos, low, high, side)
            out.append(Fvg(id=f'{tf}:{side}:{self._barTime(frame, pos):.0f}:{low:.6g}',
                           side=side, low=low, high=high,
                           createdAt=self._barTime(frame, pos), tf=tf,
                           state=state, filledAt=filled))
        return tuple(out)

    @staticmethod
    def _state(frame: pd.DataFrame, start: int, low: float, high: float, side: int) -> tuple[str, float]:
        state, filled = 'fresh', 0.0
        for pos in range(start + 1, len(frame)):
            row = frame.iloc[pos]
            if side > 0:
                if float(row['low']) <= low:
                    return 'filled', fvg._barTime(frame, pos)
                if float(row['low']) <= high:
                    state = 'mitigated'
            else:
                if float(row['high']) >= high:
                    return 'filled', fvg._barTime(frame, pos)
                if float(row['high']) >= low:
                    state = 'mitigated'
        return state, filled

    @staticmethod
    def _barTime(frame: pd.DataFrame, pos: int) -> float:
        if 'candle_begin_time' in frame.columns:
            return float(pd.Timestamp(frame['candle_begin_time'].iloc[pos]).timestamp())
        return float(pos)
