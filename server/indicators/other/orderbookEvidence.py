from __future__ import annotations

import json
from dataclasses import dataclass

import pandas as pd

from server.indicators.baseIndicators import baseIndicators, pdData


@dataclass(frozen=True)
class Wall:
    price: float
    notional: float
    side: str


@dataclass(frozen=True)
class WallChange:
    '同一价格挂单相对上一快照的缩减; 只说明挂单消失, 不判断真实意图'

    price: float
    side: str
    previous: float
    current: float
    changePct: float


@dataclass(frozen=True)
class DepthFeatures:
    '1m 原始盘口特征; 只做风险/证据, 不直接决定方向'

    snapshotAt: float
    mid: float
    spreadBps: float
    bidDepth: float
    askDepth: float
    imbalance: float
    depthRatio: float
    walls: tuple[Wall, ...]
    wallPull: float
    depthDrop: float
    samples: int
    wallChanges: tuple[WallChange, ...] = ()

    @property
    def valid(self) -> bool:
        return self.snapshotAt > 0 and self.mid > 0 and self.bidDepth + self.askDepth > 0


class orderbookEvidence(baseIndicators):
    """1m 盘口快照: 同价格带深度、失衡、墙位、撤墙代理与深度变化"""

    def __init__(self, bandAtr: float = 0.5, bandPct: float = 0.005, history: int = 5):
        self._bandAtr = bandAtr
        self._bandPct = bandPct
        self._history = history
        super().__init__()

    def init(self) -> None:
        pass

    def delimit(self, **kwargs) -> None:
        self._bandAtr = float(kwargs.get('bandAtr', self._bandAtr))
        self._bandPct = float(kwargs.get('bandPct', self._bandPct))
        self._history = int(kwargs.get('history', self._history))

    def calculate(self, data) -> pdData:
        return self._wrap(self._frame(data))

    calculateTa = calculate

    def features(self, data, atr: float, snapshotAt: float = 0.0) -> DepthFeatures:
        frame = self._frame(data)
        if frame.empty or 'ob_bids' not in frame.columns or 'ob_asks' not in frame.columns:
            return self._empty()
        snaps = []
        for pos in range(len(frame) - 1, max(-1, len(frame) - self._history - 1), -1):
            bids = self._book(frame['ob_bids'].iloc[pos])
            asks = self._book(frame['ob_asks'].iloc[pos])
            if not bids or not asks:
                continue
            snaps.append((pos, bids, asks))
        if not snaps:
            return self._empty()
        pos, bids, asks = snaps[0]
        mid = (max(bids) + min(asks)) * 0.5
        if mid <= 0:
            return self._empty()
        band = max(mid * self._bandPct, max(atr, 0.0) * self._bandAtr)
        bidDepth, askDepth = self._depth(bids, mid - band, mid), self._depth(asks, mid, mid + band)
        walls = self._walls(bids, asks)
        prevBids, prevAsks = (snaps[1][1], snaps[1][2]) if len(snaps) > 1 else ({}, {})
        prevTotal = self._depth(prevBids, mid - band, mid) + self._depth(prevAsks, mid, mid + band) if prevBids or prevAsks else 0.0
        current = bidDepth + askDepth
        prior = prevTotal
        ratio = current / prior if prior > 0 else 0.0
        changes = self._wallChanges(prevBids, prevAsks, bids, asks, mid, band)
        pull = max((change.changePct for change in changes), default=0.0)
        stamp = snapshotAt or self._fallbackTime(frame, pos)
        spread = (min(asks) - max(bids)) / mid * 10000
        return DepthFeatures(
            snapshotAt=stamp, mid=mid, spreadBps=max(spread, 0.0),
            bidDepth=bidDepth, askDepth=askDepth,
            imbalance=(bidDepth - askDepth) / current if current > 0 else 0.0,
            depthRatio=ratio, walls=walls, wallPull=pull, wallChanges=changes,
            depthDrop=max(0.0, 1.0 - ratio) if ratio > 0 else 0.0,
            samples=len(snaps))

    @staticmethod
    def _empty() -> DepthFeatures:
        return DepthFeatures(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, (), 0.0, 0.0, 0)

    @staticmethod
    def _book(value) -> dict[float, float]:
        if not isinstance(value, str) or not value.startswith('{'):
            return {}
        try:
            raw = json.loads(value)
        except json.JSONDecodeError:
            return {}
        try:
            return {float(price): float(notional) for price, notional in raw.items() if float(notional) > 0}
        except (TypeError, ValueError):
            return {}

    @staticmethod
    def _depth(book: dict[float, float], low: float, high: float) -> float:
        return float(sum(value for price, value in book.items() if low <= price <= high))

    @staticmethod
    def _walls(bids: dict[float, float], asks: dict[float, float]) -> tuple[Wall, ...]:
        walls = [Wall(price, value, 'bid') for price, value in sorted(bids.items(), key=lambda item: item[1], reverse=True)[:2]]
        walls += [Wall(price, value, 'ask') for price, value in sorted(asks.items(), key=lambda item: item[1], reverse=True)[:2]]
        return tuple(walls)

    @staticmethod
    def _wallChanges(prevBids: dict[float, float], prevAsks: dict[float, float],
                     bids: dict[float, float], asks: dict[float, float],
                     mid: float, band: float) -> tuple[WallChange, ...]:
        changes = []
        for side, previous, current in (('bid', prevBids, bids), ('ask', prevAsks, asks)):
            for price, value in previous.items():
                if abs(price - mid) > band or value <= 0:
                    continue
                if side == 'bid' and mid <= price:
                    continue
                if side == 'ask' and mid >= price:
                    continue
                now = current.get(price, 0.0)
                if now >= value:
                    continue
                changes.append(WallChange(price=price, side=side, previous=value,
                                          current=now, changePct=1.0 - now / value))
        changes.sort(key=lambda item: item.changePct, reverse=True)
        return tuple(changes)

    @staticmethod
    def _fallbackTime(frame: pd.DataFrame, pos: int) -> float:
        if 'candle_begin_time' not in frame.columns:
            return float(pos)
        start = float(pd.Timestamp(frame['candle_begin_time'].iloc[pos]).timestamp())
        if pos + 1 < len(frame):
            return float(pd.Timestamp(frame['candle_begin_time'].iloc[pos + 1]).timestamp())
        diffs = pd.to_datetime(frame['candle_begin_time']).diff().dropna().dt.total_seconds()
        return start + (float(diffs.median()) if not diffs.empty else 60.0)
