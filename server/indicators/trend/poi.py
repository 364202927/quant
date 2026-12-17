from __future__ import annotations
from dataclasses import dataclass
from server.indicators.baseIndicators import *
from server.indicators.trend.supportResistance import kSwingBars

kWeights = {'1M': 5, '1W': 4, '1D': 3, '4h': 2, '1h': 1}
kTfBySeconds = ((27 * 86400, '1M'), (6 * 86400, '1W'), (20 * 3600, '1D'), (3 * 3600, '4h'), (1800, '1h'))


@dataclass(frozen=True)
class PoiZone:
    """一个水平位(平行高/低点聚类后的区间)

    side: S=支撑 / R=阻力; 本周期收盘价穿出区间后翻转(盘中不翻)
    state: fresh=收盘未穿出本位 / broken=收盘已穿到另一侧
    sources: 参与聚类的枢轴 (周期, H/L, 价格)
    """

    low: float
    high: float
    mid: float
    weight: float
    side: str
    kind: str
    tf: str
    state: str
    touches: int
    sources: tuple[tuple[str, str, float], ...]
    atr: float
    brokenAt: float = 0.0
    startAt: float = 0.0            # 区间起点: 聚类内最早枢轴K线的开始时间(epoch 秒), Fib 外推位为 0
    tier: str = 'PRIMARY'           # PRIMARY=1D 父级 / SECONDARY=父级内侧的次级带
    parentId: str = ''              # 次级所属的 1D 父级 key
    sourceAts: tuple[float, ...] = ()   # 参与聚类的枢轴时间, 用于判断同一条父腿
    lastAt: float = 0.0             # 聚类内最近一次枢轴时间, 父腿起点
    consumedAt: float = 0.0         # 次级被 1H 收盘穿越的时间
    roles: tuple[str, ...] = ()     # 次级的策略用途

    @property
    def width(self) -> float:
        return self.high - self.low

    @property
    def key(self) -> str:
        '稳定键: 角色+周期+中心价'
        return f'{self.side}:{self.tf}:{self.mid:.6g}'


class poi(baseIndicators):
    """POI: 平行高低点 -> 水平位

    规则(刻意保持少而硬):
    1. 只用摆动高/低点(swing_high/swing_low), 同价位附近的高点或低点合并为一个位(平行位);
    2. 角色由本周期收盘价决定: 收在位上=支撑, 收在位下=阻力; 只在新低/新高收盘确认后翻转;
    3. 价格创新高/新低时, 结构位之外用 fibExtensions 外推(由 poiSentinel 补齐);
    4. 全历史扫描, 新低/新高时自然"往前找", 不再按最近 N 根截断。
    """

    def init(self) -> None:
        self._tolAtr, self._spanAtr, self._halfAtr = 0.25, 0.80, 0.25

    def delimit(self, tolAtr: float = 0.25, spanAtr: float = 0.80, halfAtr: float = 0.25) -> None:
        'tolAtr: 平行位合并容差; spanAtr: 单个位最大跨度(ATR倍数); halfAtr: 单位最小半宽(ATR倍数)'
        if tolAtr <= 0 or spanAtr <= 0 or halfAtr <= 0:
            raise ValueError(f'tolAtr>0, spanAtr>0, halfAtr>0: {tolAtr}, {spanAtr}, {halfAtr}')
        self._tolAtr, self._spanAtr, self._halfAtr = tolAtr, spanAtr, halfAtr

    def calculate(self, data) -> pdData:
        '水平位由 levels() 显式取, 这里只保留列(供 getIndicators 链路兼容)'
        return self._wrap(self._frame(data))

    calculateTa = calculate

    def levels(self, data, tf: str = '', mode: str = 'body') -> list[PoiZone]:
        """把一帧 K线的摆动高低点聚成水平位, 返回按中心价升序

        mode=body: reaction 端, 枢轴K线用实体上沿/下沿, 不把影线极值算进 reaction;
        mode=wick: liquidity 端, 保留影线极值/前高前低。
        """
        frame = self._frame(data)
        self._require(frame, ('high', 'low', 'close', 'atr', 'swing_high', 'swing_low'))
        if mode not in ('body', 'wick'):
            raise ValueError(f'mode 只能是 body/wick: {mode}')
        tf = tf or self._inferTf(frame)
        if tf not in kWeights:
            raise ValueError(f'未配置周期: {tf}')
        atr = lastValue(frame, 'atr')
        if not np.isfinite(atr) or atr <= 0:
            raise ValueError(f'ATR 非法: {atr}')
        close = float(frame['close'].iloc[-1])
        pivots = self._pivots(frame, mode)
        out = []
        for kind in ('H', 'L'):
            for cluster in self._cluster([p for p in pivots if p[2] == kind], atr):
                out.append(self._zone(frame, cluster, kind, tf, atr, close))
        return sorted(out, key=lambda z: z.mid)

    @staticmethod
    def fibExtensions(swingLow: float, swingHigh: float) -> tuple[tuple[float, ...], tuple[float, ...]]:
        '新高向上 / 新低向下的 Fib 外推位'
        span = swingHigh - swingLow
        if span <= 0:
            return (), ()
        up = tuple(swingLow + span * ratio for ratio in (1.0, 1.272, 1.618, 2.0))
        down = tuple(swingHigh - span * ratio for ratio in (0.272, 0.618, 1.0))
        return up, down

    # ── 内部 ──
    @staticmethod
    def _pivots(frame: pd.DataFrame, mode: str = 'body') -> list[tuple[float, int, str]]:
        'swing 列落在确认根(枢轴后 kSwingBars), 价格与实际起点都回到枢轴根'
        pivots = []
        for kind, col in (('H', 'swing_high'), ('L', 'swing_low')):
            values = frame[col].to_numpy(float)
            for confirm in np.flatnonzero(~np.isnan(values)):
                pivot = int(confirm) - kSwingBars
                if pivot < 0:
                    continue
                wick = float(values[confirm])
                if mode == 'wick' or not {'open', 'close'}.issubset(frame.columns):
                    price = wick
                else:
                    row = frame.iloc[pivot]
                    price = max(float(row['open']), float(row['close'])) if kind == 'H' else min(float(row['open']), float(row['close']))
                pivots.append((price, pivot, kind))
        return pivots

    def _cluster(self, rows: list[tuple[float, int, str]], atr: float) -> list[list[tuple[float, int, str]]]:
        '同类型枢轴按价格贪心聚类: 与上一个的距离 <= tolAtr*ATR 且整组跨度 <= spanAtr*ATR'
        rows = sorted(rows, key=lambda p: p[0])
        if not rows:
            return []
        groups = [[rows[0]]]
        for row in rows[1:]:
            group = groups[-1]
            near = row[0] - group[-1][0] <= self._tolAtr * atr
            compact = row[0] - group[0][0] <= self._spanAtr * atr
            groups.append([row]) if not (near and compact) else group.append(row)
        return groups

    def _zone(self, frame: pd.DataFrame, cluster: list[tuple[float, int, str]],
              kind: str, tf: str, atr: float, close: float) -> PoiZone:
        prices = [p[0] for p in cluster]
        mid = (min(prices) + max(prices)) * 0.5
        last = max(p[1] for p in cluster)
        # 区间宽度锚定在枢轴当时的 ATR, 这样同一个位不会因为最新 ATR 变化而反复改价
        pivotAtr = float(frame['atr'].iloc[last])
        if not np.isfinite(pivotAtr) or pivotAtr <= 0:
            pivotAtr = atr
        half = max((max(prices) - min(prices)) * 0.5, self._halfAtr * pivotAtr)
        low, high = mid - half, mid + half
        # 角色只看本周期收盘价: 收在位上方=支撑, 收在下方=阻力, 位内按枢轴类型
        side = 'S' if close > high else ('R' if close < low else ('S' if kind == 'L' else 'R'))
        broken = (kind == 'L' and close < low) or (kind == 'H' and close > high)
        return PoiZone(low=low, high=high, mid=mid,
                       weight=kWeights[tf] + min(len(cluster) - 1, 2) * 0.5,
                       side=side, kind=kind, tf=tf, state='broken' if broken else 'fresh',
                       touches=len(cluster), sources=tuple((tf, kind, p[0]) for p in cluster), atr=atr,
                       brokenAt=self._brokenAt(frame, kind, low, high, last) if broken else 0.0,
                       startAt=self._barTime(frame, min(p[1] for p in cluster)),
                       sourceAts=tuple(self._barTime(frame, p[1]) for p in cluster),
                       lastAt=self._barTime(frame, last))

    @staticmethod
    def _barTime(frame: pd.DataFrame, index: int) -> float:
        if 'candle_begin_time' not in frame.columns:
            return 0.0
        return float(pd.Timestamp(frame['candle_begin_time'].iloc[index]).timestamp())

    @staticmethod
    def _brokenAt(frame: pd.DataFrame, kind: str, low: float, high: float, last: int) -> float:
        if 'candle_begin_time' not in frame.columns:
            return 0.0
        after = frame['close'].to_numpy(float)[last + 1:]
        hit = np.flatnonzero(after < low) if kind == 'L' else np.flatnonzero(after > high)
        if not len(hit):
            return 0.0
        ts = frame['candle_begin_time'].iloc[last + 1 + int(hit[0])]
        return float(pd.Timestamp(ts).timestamp())

    def _inferTf(self, frame: pd.DataFrame) -> str:
        seconds = self.barSeconds(frame)
        tf = next((name for floor, name in kTfBySeconds if seconds >= floor), '')
        if tf not in kWeights:
            raise ValueError(f'不支持的K线周期: {seconds:.0f}s')
        return tf
