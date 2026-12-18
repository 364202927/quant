from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

from server.indicators.other.orderbookEvidence import DepthFeatures
from server.indicators.trend.orderBlock import OrderBlock
from server.market import kLong
from server.strategy.monitor.poiModels import PoolSweep, PoiScript, VpContext
from server.strategy.monitor.poiScript import rrAt
from server.strategy.monitor.vpContext import entryNearPoc

# 因子名 -> 最高分。POC 是惩罚项, 最高 0 分, 命中时扣 kPocPenalty; quality = raw / 正向因子总和。
kFactorMax = {
    'poiTier': 2.0,
    'trend4h': 1.0,
    'absorption': 1.0,
    'cvd': 1.0,
    'book': 1.0,
    'funding': 1.0,
    'ob': 1.0,
    'liquidity': 1.0,
    'oi': 1.0,
    'rr': 2.0,
    'poc': 0.0,
}
kPocPenalty = 2.0


@dataclass(frozen=True)
class QualityContext:
    frame1m: pd.DataFrame
    frame5m: pd.DataFrame
    depth: DepthFeatures | None
    sweeps: tuple[PoolSweep, ...]
    trend4h: int = 0
    fundingPct: float = 0.5
    price: float = 0.0
    now: float = 0.0
    blocks: tuple[OrderBlock, ...] = ()
    vp: VpContext | None = None
    atr4h: float = 0.0


@dataclass(frozen=True)
class QualityResult:
    quality: float
    raw: float
    total: float
    parts: dict[str, float]
    evidenceOk: bool
    rr: float
    reasons: tuple[str, ...] = ()


def scoreScript(script: PoiScript, context: QualityContext) -> QualityResult:
    '按已确认因子结构打分; 只计算评分, 是否开仓/多大仓位由调用方决定'
    parts = _emptyParts()
    reasons = []
    pair = script.pair
    long = script.side == kLong
    parts['poiTier'] = 2.0 if pair.tier == 'PRIMARY' else 1.0
    parts['trend4h'] = 1.0 if _trendAligned(context.trend4h, long) else 0.0
    parts['absorption'] = _absorption(script, context.frame1m, long, reasons)
    parts['cvd'] = _cvd(context.frame1m, long, reasons)
    parts['book'] = _book(context, long, reasons)
    parts['funding'] = _funding(context.fundingPct, long)
    parts['ob'] = _ob(script, context.blocks, long)
    parts['liquidity'] = _liquidity(script, context.sweeps)
    parts['oi'] = _oi(context.frame5m, long, reasons)
    rr = rrAt(script, context.price)
    parts['rr'] = 2.0 if rr >= 3 else (1.0 if rr >= 2 else 0.0)
    parts['poc'] = -kPocPenalty if entryNearPoc(script, context.vp, context.atr4h) else 0.0
    raw = sum(parts.values())
    total = sum(kFactorMax.values())
    evidenceOk = any(parts[name] > 0 for name in ('absorption', 'cvd', 'liquidity'))
    return QualityResult(quality=raw / total if total > 0 else 0.0, raw=raw,
                         total=total, parts=parts, evidenceOk=evidenceOk,
                         rr=rr, reasons=tuple(reasons))


def factorMaxText() -> str:
    return '/'.join(f'{name}={maxScore:g}' for name, maxScore in kFactorMax.items())


def _emptyParts() -> dict[str, float]:
    return {name: 0.0 for name in kFactorMax}


def _trendAligned(trend4h: int, long: bool) -> bool:
    return trend4h > 0 if long else trend4h < 0


def _last(frame: pd.DataFrame | None) -> pd.Series | None:
    if frame is None or frame.empty:
        return None
    return frame.iloc[-1]


def _absorption(script: PoiScript, frame1m: pd.DataFrame, long: bool,
                reasons: list[str]) -> float:
    row = _last(frame1m)
    if row is None or 'absorption' not in row:
        reasons.append('1m absorption缺失')
        return 0.0
    value = float(row.get('absorption', 0.0) or 0.0)
    return 1.0 if ((long and value > 0) or (not long and value < 0)) else 0.0


def _cvd(frame1m: pd.DataFrame, long: bool, reasons: list[str]) -> float:
    if frame1m is None or frame1m.empty or not {'delta', 'vol'}.issubset(frame1m.columns):
        reasons.append('1m CVD缺失')
        return 0.0
    tail = frame1m.tail(3)
    if len(tail) < 3:
        reasons.append('1m CVD不足3根')
        return 0.0
    volume = float(tail['vol'].fillna(0.0).sum())
    if volume <= 0:
        return 0.0
    imbalance = float(tail['delta'].fillna(0.0).sum()) / volume
    return 1.0 if imbalance * (1.0 if long else -1.0) >= 0.15 else 0.0


def _book(context: QualityContext, long: bool, reasons: list[str]) -> float:
    depth = context.depth
    if depth is None or not depth.valid:
        reasons.append('盘口缺失')
        return 0.0
    if context.now - depth.snapshotAt > 90.0:
        reasons.append('盘口快照过期')
        return 0.0
    if depth.wallPull >= 0.5:
        return 0.0
    imbalance = depth.imbalance
    return 1.0 if ((long and imbalance >= 0.15) or (not long and imbalance <= -0.15)) else 0.0


def _funding(fundingPct: float, long: bool) -> float:
    if not math.isfinite(fundingPct):
        return 0.0
    return 1.0 if ((long and fundingPct <= 0.05) or (not long and fundingPct >= 0.95)) else 0.0


def _ob(script: PoiScript, blocks: tuple[OrderBlock, ...], long: bool) -> float:
    sign = 1 if long else -1
    reaction = script.pair.reaction
    for block in blocks:
        if block.side != sign or block.state not in ('fresh', 'mitigated'):
            continue
        if min(block.high, reaction.high) > max(block.low, reaction.low):
            return 1.0
    return 0.0


def _liquidity(script: PoiScript, sweeps: tuple[PoolSweep, ...]) -> float:
    poolId = script.pair.entryLiquidity.id
    direction = 'S' if script.side == kLong else 'R'
    for sweep in sweeps:
        if sweep.poolId == poolId and sweep.side == direction and sweep.reclaimed:
            return 1.0
    return 0.0


def _oi(frame5m: pd.DataFrame, long: bool, reasons: list[str]) -> float:
    row = _last(frame5m)
    if row is None or 'oi_state' not in row:
        reasons.append('5m OI状态缺失')
        return 0.0
    value = int(float(row.get('oi_state', 0) or 0))
    return 1.0 if ((long and value == 1) or (not long and value == -1)) else 0.0
