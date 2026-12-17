from __future__ import annotations

from dataclasses import dataclass

from server.indicators.baseIndicators import baseIndicators, pdData
from server.indicators.trend.poi import poi as poiIndicator


@dataclass(frozen=True)
class LiquidityPool:
    '价格极值/结构流动性候选; estimated=False 的池才可作 entryLiquidity'

    id: str
    low: float
    high: float
    mid: float
    side: str
    tf: str
    source: str
    estimated: bool
    state: str
    createdAt: float
    sweptAt: float = 0.0
    sweepExtreme: float = 0.0
    sessionId: str = ''


class liquidityPool(baseIndicators):
    """从影线 swing 提取流动性池; liqGrid/清算热力只允许作为估算扩展, 不在本指标制造"""

    def init(self) -> None:
        self._poi = poiIndicator()

    def delimit(self, **kwargs) -> None:
        self._poi.delimit(**kwargs)

    def calculate(self, data) -> pdData:
        return self._wrap(self._frame(data))

    calculateTa = calculate

    def pools(self, data, tf: str, price: float) -> tuple[LiquidityPool, ...]:
        zones = self._poi.levels(data, tf, mode='wick')
        out = []
        for zone in zones:
            side = 'S' if zone.high <= price else ('R' if zone.low >= price else zone.side)
            source = 'wick_high' if zone.kind == 'H' else 'wick_low'
            state = 'consumed' if zone.state == 'broken' else 'fresh'
            out.append(LiquidityPool(
                id=f'{zone.kind}:{zone.tf}:{zone.mid:.6g}:{zone.startAt:.0f}',
                low=zone.low, high=zone.high, mid=zone.mid, side=side,
                tf=zone.tf, source=source, estimated=False, state=state,
                createdAt=zone.startAt, sessionId=''))
        return tuple(out)
