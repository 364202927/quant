from __future__ import annotations

import math

import pandas as pd

from server.strategy.monitor.poiModels import CandleTag


def detectClosedPatterns(frame: pd.DataFrame, tf: str, zones,
                         now: float = 0.0) -> tuple[CandleTag, ...]:
    '只观察最后一根已收盘K线; 形态不参与评分/硬门, 调用方负责传入已收盘帧'
    if frame.empty or tf not in ('1h', '4h'):
        return ()
    required = {'open', 'high', 'low', 'close'}
    if not required.issubset(frame.columns):
        return ()
    bar = frame.iloc[-1]
    name = _pattern(float(bar['open']), float(bar['high']),
                    float(bar['low']), float(bar['close']))
    if not name:
        return ()
    low, high = float(bar['low']), float(bar['high'])
    if not any(min(high, zone.high) > max(low, zone.low) for zone in zones):
        return ()
    at = now
    if 'candle_begin_time' in frame.columns:
        try:
            at = float(pd.Timestamp(bar['candle_begin_time']).timestamp())
        except (TypeError, ValueError):
            at = now
    return (CandleTag(tf=tf, name=name, at=at, low=low, high=high),)


def _pattern(openPrice: float, high: float, low: float, close: float) -> str:
    span = high - low
    if span <= 0 or not all(math.isfinite(v) for v in (openPrice, high, low, close)):
        return ''
    body = abs(close - openPrice)
    upper = high - max(openPrice, close)
    lower = min(openPrice, close) - low
    smallBody = body <= span * 0.12
    if smallBody and lower >= span * 0.5 and upper <= span * 0.15:
        return 'T'
    if smallBody and upper >= span * 0.5 and lower <= span * 0.15:
        return 'INVERTED_T'
    if lower >= max(body * 2.0, span * 0.45) and upper <= body:
        return 'HAMMER'
    if upper >= max(body * 2.0, span * 0.45) and lower <= body:
        return 'INVERTED_HAMMER'
    return ''
