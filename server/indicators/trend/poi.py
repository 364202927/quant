from __future__ import annotations
from dataclasses import dataclass
from typing import Iterable

from server.indicators.baseIndicators import *

kWallKind, kMagnetKind = 'DEFENSE_WALL', 'LIQUIDITY_MAGNET'
# 权重=周期可信度(合并时按"不同周期"累加); POI 半宽=自身周期 ATR×系数; 回看根数=只取最近 N 根里的位
kWeights = {'1M': 5, '1W': 4, '1D': 3, '4h': 2, '1h': 1}
kHalfAtr = {'1M': 0.20, '1W': 0.25, '1D': 0.30, '4h': 0.20, '1h': 0.25}
kLookback = {'1M': 24, '1W': 156, '1D': 1095, '4h': 50, '1h': 48}
# 半宽上限(占枢轴价比例): 1D/1W 的 0.3×ATR 在暴跌行情里会到 2~3k, 入场太宽
kMaxHalfPct = {'1M': 0.025, '1W': 0.015, '1D': 0.0075, '4h': 0.005, '1h': 0.0035}
# 突破后的翻转位保留天数; 超过才真正过期
kKeepBrokenDays = {'1M': 730, '1W': 730, '1D': 365, '4h': 180, '1h': 180}
# K线周期(秒)下限 -> 周期名, 自上而下取第一个满足的
kTfBySeconds = ((27 * 86400, '1M'), (6 * 86400, '1W'), (20 * 3600, '1D'), (3 * 3600, '4h'), (1800, '1h'))


@dataclass(frozen=True)
class PoiZone:
    """一个兴趣区间(下游策略共用的数据结构, 日志只是它的打印)

    side: 当前角色 S=支撑 / R=阻力 (broken 位按现价翻转)
    cycles: 参与合并的周期, 大→小; 未合并时只有自己
    tf: 未合并区间的周期; 合并簇为空
    coreLow/coreHigh: 多周期交集/最窄成员, 供 1m 触发与结构止损
    state: fresh=未破 / broken=已突破但仍在观察期(角色已翻转)
    brokenAt: 首次收盘穿出的 UTC 时间戳(秒), fresh 为 0
    """

    low: float
    high: float
    mid: float
    weight: float
    kind: str
    side: str
    cycles: tuple[str, ...]
    sources: tuple[tuple[str, str, float], ...]
    atr: float
    touches: int = 1
    tf: str = ''
    coreLow: float = 0.0
    coreHigh: float = 0.0
    state: str = 'fresh'
    brokenAt: float = 0.0

    @property
    def width(self) -> float:
        return self.high - self.low

    @property
    def coreWidth(self) -> float:
        return max(self.coreHigh - self.coreLow, 0.0)

    @property
    def key(self) -> str:
        '稳定键: 角色+周期+中心价, S/R 同价或多周期同价不会互相覆盖'
        tag = self.tf or ','.join(self.cycles)
        return f'{self.side}:{tag}:{self.mid:.6g}'


class poi(baseIndicators):
    """POI 指标: 结构位(摆动点/巨量K)转区间 + 邻近区间合并

    输入 K线需先带 atr 列、supportResistance.calculate 的结构列、applyVolAnomaly 的量能列。
    突破位不再直接删除: 标记 broken 保留一段时间, 角色按现价翻转, 供回踩观察; 超过 keepBrokenDays 才过期。
    """

    def init(self) -> None:
        self.delimit()

    def delimit(self, weights: dict | None = None, halfAtr: dict | None = None, lookback: dict | None = None,
                gapK: float = 0.10, spanK: float = 2.0, volume: bool = True, hvWidthMult: float = 1.0,
                maxHalfPct: dict | float | None = None, keepBrokenDays: dict | float | None = None) -> None:
        """weights/halfAtr/lookback: 周期表(键必须一致); gapK/spanK: 合并参数; volume: 是否纳入巨量K;
        maxHalfPct: 半宽上限(占枢轴价比例), 防 1D/1W 的 ATR 区间过宽; keepBrokenDays: 突破位保留天数"""
        self._weights, self._halfAtr, self._lookback = weights or kWeights, halfAtr or kHalfAtr, lookback or kLookback
        if not self._weights.keys() == self._halfAtr.keys() == self._lookback.keys():
            raise ValueError('weights/halfAtr/lookback 的周期键必须一致')
        if gapK < 0 or spanK < 1 or hvWidthMult <= 0:
            raise ValueError(f'gapK>=0, spanK>=1, hvWidthMult>0: {gapK}, {spanK}, {hvWidthMult}')
        self._gapK, self._spanK, self._volume, self._hvWidthMult = gapK, spanK, volume, hvWidthMult
        self._maxHalfPct = self._normTable(maxHalfPct, kMaxHalfPct)
        self._keepBrokenDays = self._normTable(keepBrokenDays, kKeepBrokenDays)

    @staticmethod
    def _normTable(value, default: dict) -> dict:
        table = {tf: float(v) for tf, v in default.items()}
        if value is None:
            return table
        if isinstance(value, (int, float)):
            return {tf: float(value) for tf in table}
        table.update({tf: float(v) for tf, v in value.items() if tf in table})
        return table

    # ── 计算: 在 K线上标出仍有效的枢轴位 ──
    def calculate(self, data: pdData | pd.DataFrame, tf: str = '') -> pdData:
        frame = self._frame(data)
        flags = self._alive(frame, tf or self._inferTf(frame))[0]
        for src, mask in flags.items():
            frame[f'poi_{src.lower()}'] = mask
        return self._wrap(frame)

    calculateTa = calculate

    # ── 核心函数 1: K线(任意周期) → POI ──
    def zones(self, data: pdData | pd.DataFrame, tf: str = '') -> list[PoiZone]:
        """tf 缺省按 K线间隔推断; 返回只含该周期的未合并区间(含观察期内的 broken 位), 按中心价升序"""
        frame = self._frame(data)
        tf = tf or self._inferTf(frame)
        flags, brokenIdx, atr, hvEdge = self._alive(frame, tf)
        start = max(len(frame) - self._lookback[tf], 0)
        lastClose = float(frame['close'].iloc[-1])
        out: list[PoiZone] = []
        for src, levelCol, magnetCol in (('SH', 'swing_high', 'is_eqh'), ('SL', 'swing_low', 'is_eql')):
            levels = frame[levelCol].to_numpy(float)
            for i in np.flatnonzero(~np.isnan(levels)):
                if i < start:
                    continue
                mid = float(levels[i])
                state, weight, brokenAt = self._zoneState(frame, tf, int(i), bool(flags[src][i]), int(brokenIdx[src][i]))
                if not state:
                    continue
                side = 'R' if src == 'SH' else 'S'
                if state == 'broken':
                    side = 'S' if mid <= lastClose else 'R'
                atr_i = float(frame['atr'].iloc[i])
                if not np.isfinite(atr_i) or atr_i <= 0:
                    continue
                half = min(atr_i * self._halfAtr[tf], mid * self._maxHalfPct.get(tf, 0.0))
                low, high = mid - half, mid + half
                out.append(PoiZone(
                    low=low, high=high, mid=mid, weight=weight,
                    kind=kMagnetKind if bool(frame[magnetCol].iloc[i]) else kWallKind,
                    side=side, cycles=(tf,), sources=((tf, src, mid),), atr=atr_i,
                    tf=tf, coreLow=low, coreHigh=high, state=state, brokenAt=brokenAt))
        if hvEdge is not None and 'HV' in flags:
            for i in np.flatnonzero(flags['HV']):
                if i < start:
                    continue
                row = frame.iloc[i]
                low, high, mid = float(hvEdge[0][i]), float(hvEdge[1][i]), float(row['huge_mid'])
                side = 'S' if row['close'] >= row['open'] else 'R'
                out.append(PoiZone(
                    low=low, high=high, mid=mid, weight=self._weights[tf],
                    kind=kWallKind, side=side, cycles=(tf,), sources=((tf, 'HV', mid),), atr=atr,
                    tf=tf, coreLow=low, coreHigh=high))
        return sorted(out, key=lambda z: z.mid)

    def _zoneState(self, frame: pd.DataFrame, tf: str, i: int, fresh: bool, brokenIdx: int) -> tuple[str, float, float]:
        'fresh / broken(观察期内) / 空(已过期)'
        if fresh:
            return 'fresh', self._weights[tf], 0.0
        if brokenIdx < 0:
            return '', 0.0, 0.0
        if 'candle_begin_time' not in frame.columns:
            return 'broken', self._weights[tf] * 0.5, 0.0
        lastTs = pd.Timestamp(frame['candle_begin_time'].iloc[-1])
        brokenTs = pd.Timestamp(frame['candle_begin_time'].iloc[brokenIdx])
        ageDays = (lastTs - brokenTs).total_seconds() / 86400.0
        if ageDays > self._keepBrokenDays.get(tf, 0.0):
            return '', 0.0, 0.0
        return 'broken', self._weights[tf] * 0.5, float(brokenTs.value / 1e9)

    # ── 核心函数 2: 邻近 POI 合并(ATR 归一化, 币种无关; 默认关闭, 保留功能) ──
    def merge(self, zones: Iterable[PoiZone]) -> list[PoiZone]:
        """只合并同角色(S 与 S、R 与 R); 合并簇同时保留并集 low/high 与交集 coreLow/coreHigh"""
        items = sorted(zones, key=lambda z: (z.side, z.low))
        if not items:
            return []
        clusters = [[items[0]]]
        side, low, high, atr, widest = items[0].side, items[0].low, items[0].high, items[0].atr, items[0].width
        for z in items[1:]:
            gap = max(z.low - high, 0.0)
            near = gap <= self._gapK * min(atr, z.atr)
            compact = (max(high, z.high) - low) - gap <= self._spanK * max(widest, z.width)
            if z.side == side and near and compact:
                clusters[-1].append(z)
                high, atr, widest = max(high, z.high), min(atr, z.atr), max(widest, z.width)
                continue
            clusters.append([z])
            side, low, high, atr, widest = z.side, z.low, z.high, z.atr, z.width
        merged: list[PoiZone] = []
        for members in clusters:
            cycles = tuple(sorted({tf for z in members for tf in z.cycles}, key=lambda tf: -self._weights[tf]))
            lo, hi = min(z.low for z in members), max(z.high for z in members)
            coreLow, coreHigh = max(z.coreLow for z in members), min(z.coreHigh for z in members)
            if coreLow >= coreHigh:
                narrow = min(members, key=lambda z: z.width)
                coreLow, coreHigh = narrow.coreLow, narrow.coreHigh
            states = {z.state for z in members}
            merged.append(PoiZone(
                low=lo, high=hi, mid=(lo + hi) * 0.5,
                weight=sum(z.weight for z in members),
                kind=kMagnetKind if any(z.kind == kMagnetKind for z in members) else kWallKind,
                side=''.join(sorted({s for z in members for s in z.side}, reverse=True)),
                cycles=cycles, sources=tuple(s for z in members for s in z.sources),
                atr=min(z.atr for z in members), touches=sum(z.touches for z in members),
                coreLow=coreLow, coreHigh=coreHigh,
                state='fresh' if states == {'fresh'} else 'broken',
                brokenAt=max(z.brokenAt for z in members)))
        return sorted(merged, key=lambda z: z.low)

    @staticmethod
    def beyond(zones: Iterable[PoiZone], isLong: bool, refLow: float, refHigh: float) -> list[tuple[float, float]]:
        '特征: 参考区间之外的前方位 (边界价, 中心价); 多头取上方区间下沿, 空头取下方区间上沿'
        if isLong:
            return [(z.low, z.mid) for z in zones if z.low > refHigh]
        return [(z.high, z.mid) for z in zones if z.high < refLow]

    # ── 内部 ──
    def _inferTf(self, frame: pd.DataFrame) -> str:
        seconds = self.barSeconds(frame)
        tf = next((name for floor, name in kTfBySeconds if seconds >= floor), '')
        if tf not in self._weights:
            raise ValueError(f'不支持的K线周期: {seconds:.0f}s')
        return tf

    def _alive(self, frame: pd.DataFrame, tf: str):
        '返回 (fresh flags, 首次突破下标, ATR, 巨量K边界); 半宽用枢轴当时的 ATR, 避免随最新 ATR 漂移'
        if tf not in self._weights:
            raise ValueError(f'未配置周期: {tf}')
        self._require(frame, ('open', 'high', 'low', 'close', 'atr', 'swing_high', 'swing_low', 'is_eqh', 'is_eql'))
        atrSeries = frame['atr'].to_numpy(float)
        close = frame['close'].to_numpy(float)
        fwdMax = np.append(np.maximum.accumulate(close[::-1])[::-1][1:], -np.inf)
        fwdMin = np.append(np.minimum.accumulate(close[::-1])[::-1][1:], np.inf)
        swingHigh, swingLow = frame['swing_high'].to_numpy(float), frame['swing_low'].to_numpy(float)
        halfHigh = np.minimum(atrSeries * self._halfAtr[tf], np.abs(swingHigh) * self._maxHalfPct[tf])
        halfLow = np.minimum(atrSeries * self._halfAtr[tf], np.abs(swingLow) * self._maxHalfPct[tf])
        flags = {'SH': ~np.isnan(swingHigh) & (fwdMax <= swingHigh + halfHigh),
                 'SL': ~np.isnan(swingLow) & (fwdMin >= swingLow - halfLow)}
        start = max(len(frame) - self._lookback[tf], 0)
        brokenIdx = {}
        for src, level, far, upper in (('SH', swingHigh, swingHigh + halfHigh, True),
                                       ('SL', swingLow, swingLow - halfLow, False)):
            arr = np.full(len(frame), -1, dtype=int)
            for i in np.flatnonzero(~np.isnan(level)):
                if i < start:
                    continue
                future = close[i + 1:]
                if not future.size:
                    continue
                hit = np.flatnonzero(future > far[i]) if upper else np.flatnonzero(future < far[i])
                if hit.size:
                    arr[i] = i + 1 + int(hit[0])
            brokenIdx[src] = arr
        hvEdge = None
        if self._volume:
            self._require(frame, ('is_huge_vol', 'huge_low', 'huge_high', 'huge_mid'))
            rawLow, rawHigh, hvMid = (frame[c].to_numpy(float) for c in ('huge_low', 'huge_high', 'huge_mid'))
            cap = 2.0 * self.lastValue(frame, 'atr') * self._halfAtr[tf] * self._hvWidthMult
            capLow = np.minimum(np.maximum(rawLow, hvMid - cap / 2), rawHigh - cap)
            wide = (rawHigh - rawLow) > cap
            hvEdge = (np.where(wide, capLow, rawLow), np.where(wide, capLow + cap, rawHigh))
            isHuge = frame['is_huge_vol'].fillna(False).astype(bool).to_numpy()
            bullish = (frame['close'] >= frame['open']).to_numpy()
            flags['HV'] = isHuge & np.where(bullish, fwdMin >= hvEdge[0], fwdMax <= hvEdge[1])
        return flags, brokenIdx, self.lastValue(frame, 'atr'), hvEdge
