from __future__ import annotations

import math

import numpy as np
import pandas as pd

from server.indicators.volume.vpvr import vpvr
from server.strategy.monitor.poiModels import PoiScript, VpContext
from server.strategy.monitor.poiScript import entryZones

kPocBandAtr = 0.25


def buildVpContext(frame4h: pd.DataFrame | None, price: float, atr4h: float,
                   now: float = 0.0) -> VpContext:
    '取最近确认的4H摆动高低形成的当前盘整区, 用区段K线计算POC/VAH/VAL; 无区间则不启用'
    if frame4h is None or frame4h.empty or price <= 0:
        return VpContext(atr4h=atr4h, updatedAt=now)
    required = {'high', 'low', 'vol', 'swing_high', 'swing_low'}
    if not required.issubset(frame4h.columns):
        return VpContext(atr4h=atr4h, updatedAt=now)
    highs = pd.to_numeric(frame4h['swing_high'], errors='coerce').to_numpy(dtype=float)
    lows = pd.to_numeric(frame4h['swing_low'], errors='coerce').to_numpy(dtype=float)
    highIdx = np.flatnonzero(np.isfinite(highs))
    lowIdx = np.flatnonzero(np.isfinite(lows))
    if highIdx.size == 0 or lowIdx.size == 0:
        return VpContext(atr4h=atr4h, updatedAt=now)
    highAt, lowAt = int(highIdx[-1]), int(lowIdx[-1])
    balanceHigh, balanceLow = float(highs[highAt]), float(lows[lowAt])
    if balanceHigh <= balanceLow or not (balanceLow <= price <= balanceHigh):
        return VpContext(atr4h=atr4h, updatedAt=now)
    start = min(highAt, lowAt)
    segment = frame4h.iloc[start:]
    vol = pd.to_numeric(segment['vol'], errors='coerce').to_numpy(dtype=float)
    high = pd.to_numeric(segment['high'], errors='coerce').to_numpy(dtype=float)
    low = pd.to_numeric(segment['low'], errors='coerce').to_numpy(dtype=float)
    poc, vah, val = vpvr().calcWindow(high, low, vol)
    if not all(math.isfinite(value) for value in (poc, vah, val)):
        return VpContext(atr4h=atr4h, updatedAt=now)
    return VpContext(active=True, poc=poc, vah=vah, val=val,
                     balanceLow=balanceLow, balanceHigh=balanceHigh,
                     atr4h=atr4h, updatedAt=now)


def zoneNearPoc(low: float, high: float, vp: VpContext | None,
                atr4h: float = 0.0) -> bool:
    if vp is None or not vp.active:
        return False
    tolerance = kPocBandAtr * (atr4h or vp.atr4h)
    return low <= vp.poc + tolerance and high >= vp.poc - tolerance


def entryNearPoc(script: PoiScript, vp: VpContext | None, atr4h: float = 0.0) -> bool:
    '任一有效入场区与 POC 邻域相交, 都视为 POC 附近开单'
    return any(zoneNearPoc(low, high, vp, atr4h)
               for low, high in entryZones(script.pair))
