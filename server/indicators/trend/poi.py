from __future__ import annotations
from dataclasses import dataclass
from typing import Iterable

from server.indicators.baseIndicators import *

kWallKind, kMagnetKind = 'DEFENSE_WALL', 'LIQUIDITY_MAGNET'
# 权重=周期可信度(合并时按"不同周期"累加); POI 半宽=自身周期 ATR×系数; 回看根数=只取最近 N 根里的位
kWeights = {'1M': 5, '1W': 4, '1D': 3, '4h': 2, '1h': 1}
kHalfAtr = {'1M': 0.20, '1W': 0.25, '1D': 0.30, '4h': 0.20, '1h': 0.25}
kLookback = {'1M': 24, '1W': 60, '1D': 365, '4h': 50, '1h': 48}
# K线周期(秒)下限 -> 周期名, 自上而下取第一个满足的
kTfBySeconds = ((27 * 86400, '1M'), (6 * 86400, '1W'), (20 * 3600, '1D'), (3 * 3600, '4h'), (1800, '1h'))


@dataclass(frozen=True)
class PoiZone:
    """一个兴趣区间(下游策略共用的数据结构, 日志只是它的打印)

    side: S=支撑 / R=阻力 / SR=合并簇内同时含两种角色
    cycles: 参与合并的周期, 大→小, 如 ('1D', '4h')
    sources: ((周期, 来源类型 SH/SL/HV, 中心价), ...)
    atr: 簇内最细周期的 ATR, 合并容差基准
    """

    low: float
    high: float
    mid: float
    weight: int
    kind: str
    side: str
    cycles: tuple[str, ...]
    sources: tuple[tuple[str, str, float], ...]
    atr: float
    touches: int = 1

    @property
    def width(self) -> float:
        return self.high - self.low

    @property
    def key(self) -> str:
        '稳定键(中心价, 与币种量级无关)'
        return f'{self.mid:.6g}'


class poi(baseIndicators):
    """POI 指标: 结构位(摆动点/等高低/巨量K)转区间 + 邻近区间合并

    输入 K线需先带 atr 列、supportResistance.calculate 的结构列、applyVolAnomaly 的量能列。
    失效位: 枢轴形成后只要有一根收盘穿出区间远端边界即剔除(无状态, 重启不丢; 影线刺穿不算), 突破后不保留。
    """

    def init(self) -> None:
        self.delimit()

    def delimit(self, weights: dict | None = None, halfAtr: dict | None = None, lookback: dict | None = None,
                gapK: float = 0.10, spanK: float = 2.0, volume: bool = True, hvWidthMult: float = 1.0) -> None:
        """weights/halfAtr/lookback: 周期表(键必须一致); gapK: 合并间隙上限(ATR 倍数);
        spanK: 合并后宽度上限(最宽成员的倍数, 防链式膨胀); volume: 是否纳入巨量K(需量能列);
        hvWidthMult: 巨量K区间宽度上限 = 同周期枢轴位宽度 × 该倍数(整根K线区间可能是 ATR 的数倍, 不封顶会吞并邻居)"""
        self._weights, self._halfAtr, self._lookback = weights or kWeights, halfAtr or kHalfAtr, lookback or kLookback
        if not self._weights.keys() == self._halfAtr.keys() == self._lookback.keys():
            raise ValueError('weights/halfAtr/lookback 的周期键必须一致')
        if gapK < 0 or spanK < 1 or hvWidthMult <= 0:
            raise ValueError(f'gapK>=0, spanK>=1, hvWidthMult>0: {gapK}, {spanK}, {hvWidthMult}')
        self._gapK, self._spanK, self._volume, self._hvWidthMult = gapK, spanK, volume, hvWidthMult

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
        """tf 缺省按 K线间隔推断; 返回只含该周期的未合并区间, 按中心价升序"""
        frame = self._frame(data)
        tf = tf or self._inferTf(frame)
        flags, half, atr, hvEdge = self._alive(frame, tf)
        start = max(len(frame) - self._lookback[tf], 0)
        out: list[PoiZone] = []
        for src, mask in flags.items():
            hits = np.flatnonzero(mask)
            for i in hits[hits >= start]:
                row = frame.iloc[i]
                if src == 'SH':
                    mid = float(row['swing_high'])
                    low, high, side, magnet = mid - half, mid + half, 'R', bool(row['is_eqh'])
                elif src == 'SL':
                    mid = float(row['swing_low'])
                    low, high, side, magnet = mid - half, mid + half, 'S', bool(row['is_eql'])
                else:
                    low, high, mid = float(hvEdge[0][i]), float(hvEdge[1][i]), float(row['huge_mid'])
                    side, magnet = ('S' if row['close'] >= row['open'] else 'R'), False
                out.append(PoiZone(low, high, mid, self._weights[tf], kMagnetKind if magnet else kWallKind,
                                   side, (tf,), ((tf, src, mid),), atr))
        return sorted(out, key=lambda z: z.mid)

    # ── 核心函数 2: 邻近 POI 合并(ATR 归一化, 币种无关) ──
    def merge(self, zones: Iterable[PoiZone]) -> list[PoiZone]:
        """只合并同角色(S 与 S、R 与 R: 支撑和阻力合并会得到横跨现价的区间); 按 low 排序单次扫描,
        新区间只与"当前簇整体范围"比较:
        间隙 gap = max(新low - 簇high, 0) <= gapK × min(两者ATR)   (重叠 gap=0 必合并)
        且 (簇总宽 - gap) <= spanK × 最宽成员宽                   (防链式膨胀)
        合并后 weight = 簇内不同周期权重之和(同周期多个点不叠加), 只记 touches"""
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
            merged.append(PoiZone(
                lo, hi, (lo + hi) * 0.5, sum(self._weights[tf] for tf in cycles),
                kMagnetKind if any(z.kind == kMagnetKind for z in members) else kWallKind,
                ''.join(sorted({s for z in members for s in z.side}, reverse=True)),
                cycles, tuple(s for z in members for s in z.sources),
                min(z.atr for z in members), sum(z.touches for z in members)))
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

    def _alive(self, frame: pd.DataFrame, tf: str) -> tuple[dict[str, np.ndarray], float, float, tuple | None]:
        '各来源仍有效的枢轴位(布尔数组) + 半宽 + 本周期 ATR + 封顶后的巨量K边界(low, high 数组, 未启用为 None); 有效 = 枢轴之后没有收盘穿出发布区间的远端'
        if tf not in self._weights:
            raise ValueError(f'未配置周期: {tf}')
        self._require(frame, ('open', 'high', 'low', 'close', 'atr', 'swing_high', 'swing_low', 'is_eqh', 'is_eql'))
        atr = self.lastValue(frame, 'atr')
        half = atr * self._halfAtr[tf]
        close = frame['close'].to_numpy(float)
        # 之后所有收盘的最大/最小值(不含自身): 反向累计极值, 一次向量化
        fwdMax = np.append(np.maximum.accumulate(close[::-1])[::-1][1:], -np.inf)
        fwdMin = np.append(np.minimum.accumulate(close[::-1])[::-1][1:], np.inf)
        swingHigh, swingLow = frame['swing_high'].to_numpy(float), frame['swing_low'].to_numpy(float)
        flags = {'SH': ~np.isnan(swingHigh) & (fwdMax <= swingHigh + half),
                 'SL': ~np.isnan(swingLow) & (fwdMin >= swingLow - half)}
        hvEdge = None
        if self._volume:
            self._require(frame, ('is_huge_vol', 'huge_low', 'huge_high', 'huge_mid'))
            rawLow, rawHigh, hvMid = (frame[c].to_numpy(float) for c in ('huge_low', 'huge_high', 'huge_mid'))
            # 宽度封顶: 超过 cap 的以 huge_mid 为中心取 cap 宽并夹在原K线区间内; 失效判定用封顶后的边界(与发布一致)
            cap = 2.0 * half * self._hvWidthMult
            capLow = np.minimum(np.maximum(rawLow, hvMid - cap / 2), rawHigh - cap)
            wide = (rawHigh - rawLow) > cap
            hvEdge = (np.where(wide, capLow, rawLow), np.where(wide, capLow + cap, rawHigh))
            isHuge = frame['is_huge_vol'].fillna(False).astype(bool).to_numpy()
            bullish = (frame['close'] >= frame['open']).to_numpy()   # 阳线巨量=需求区(支撑), 阴线=供给区(阻力)
            flags['HV'] = isHuge & np.where(bullish, fwdMin >= hvEdge[0], fwdMax <= hvEdge[1])
        return flags, half, atr, hvEdge