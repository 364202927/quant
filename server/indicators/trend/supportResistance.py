from dataclasses import dataclass, replace

from server.indicators.baseIndicators import *
from server.utils import warn

kSwingBars = 3                      # swing 左右各 N 根确认
kEqTolAtr = 0.15                    # EQH/EQL 容差(ATR倍数)
kHighWindow = 365                   # 新高回看根数
kAtrPeriod = 14
kVolMaPeriod, kHugeVolMult, kRankWindow = 20, 2.5, 120
kMinBars = 100                      # K线根数下限
kMinTicks = 3                       # 区间最小宽度(报价单位倍数)
kMaxWidthPct = 10.0                 # 区间宽度占价格上限(%)
kSplitTol = 0.015                   # 拆股比例容差
# 拆股/反向拆股的可疑跳空比例
kSplitRatios = np.array([0.5, 1 / 3, 0.25, 0.2, 1 / 6, 1 / 8, 10, 8, 6, 5, 4, 3, 2])
kAnchors = ('center', 'wick', 'edge')


@dataclass(frozen=True)
class zoneRange:
    """一个支撑/阻力区间; sources 每项为触碰来源: H/L=结构高低点, V=巨量K高低点"""

    low: float
    high: float
    widthATR: float
    widthPct: float
    touches: int
    lastTouch: object
    state: str
    side: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class srResult:
    support: zoneRange | None
    resistance: zoneRange | None
    price: float
    atr: float
    bars: int
    reason: str
    warns: tuple[str, ...]


kReasonOk = 'ok'
kReasonBars = 'insufficient_bars'
kReasonBadData = 'abnormal_data'
kReasonNoSupport = 'no_support'
kReasonNoResistance = 'no_resistance'
kReasonNoZone = 'no_zone'
# (有支撑, 有阻力) -> reason
kReasons = {(True, True): kReasonOk, (False, True): kReasonNoSupport,
            (True, False): kReasonNoResistance, (False, False): kReasonNoZone}


class supportResistance(baseIndicators):
    """支撑阻力区间: 宽度按输入周期 ATR 标定, 跨品种复用"""

    MODES = {
        # 聚得更紧: 只保留密集触碰的核心带(适合挂单)
        'core': {'mergeGapAtr': 0.35, 'minWidthAtr': 0.40, 'maxWidthAtr': 0.50},
        # 默认: 允许把相邻低点并成一个基底(接近手画区间)
        'base': {'mergeGapAtr': 0.50, 'minWidthAtr': 0.40, 'maxWidthAtr': 0.70},
        # 更宽: 周线/月线等大级别
        'wide': {'mergeGapAtr': 0.80, 'minWidthAtr': 0.50, 'maxWidthAtr': 1.00},
    }

    def init(self) -> None:
        self.delimit()

    def delimit(self, mode: str = 'base', anchor: str = 'center', minTouches: int = 2,
                lookback: int = 0, volume: bool = False) -> None:
        """只保留改变行为的参数, 其余为模块常量
        mode: 区间密度/宽度, core 紧 / base 默认 / wide 宽
        anchor: 区间落点, center 居中 / wick 贴最外侧插针 / edge 贴最内侧触碰
        minTouches: 区间最少触碰次数
        lookback: 只用最近 N 根K线, 0=全部
        volume: True 时巨量K的高低点也计为触碰(需 open/high/low/vol 列; 启发式, 未经回测验证)
        """
        if mode not in self.MODES:
            raise ValueError(f'mode 只能是 {tuple(self.MODES)}: {mode}')
        if anchor not in kAnchors:
            raise ValueError(f'anchor 只能是 {kAnchors}: {anchor}')
        if minTouches < 1:
            raise ValueError(f'minTouches 必须 >= 1: {minTouches}')
        if lookback and lookback < kMinBars:
            raise ValueError(f'lookback 不能小于 {kMinBars}: {lookback}')
        self._preset = self.MODES[mode]
        self._anchor, self._minTouches, self._lookback, self._volume = anchor, minTouches, lookback, volume

    # ── 结构列 ──
    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        frame = self._frame(data)
        masks = self._pivotMasks(frame)
        tol = self._atrSeries(frame).shift(-kSwingBars) * kEqTolAtr     # 与枢轴确认根的 ATR 比较
        # 结构列落在确认那根(枢轴后第 kSwingBars 根), 不含未来信息
        for kind, price, swingCol, eqCol in (('H', frame['high'], 'swing_high', 'is_eqh'),
                                             ('L', frame['low'], 'swing_low', 'is_eql')):
            value = price.where(masks[kind])
            isEq = masks[kind] & ((value - value.ffill().shift(1)).abs() <= tol)
            frame[swingCol] = value.shift(kSwingBars)
            frame[eqCol] = isEq.shift(kSwingBars, fill_value=False)
        frame['is_price_discovery'] = frame['high'] > frame['high'].shift(1).rolling(kHighWindow, min_periods=1).max()
        return pdData(data=frame, style='copy')

    calculateTa = calculate

    # ── 量能异常列(按需) ──
    def applyVolAnomaly(self, df: pd.DataFrame) -> None:
        """原地补齐量能异常列, 供巨量K档位与 rvol 过滤使用"""
        missing = [col for col in ('open', 'high', 'low', 'vol') if col not in df.columns]
        if missing:
            warn(f'applyVolAnomaly 缺少必要列: {missing}')
            return
        open_, high, low, vol = (pd.to_numeric(df[col], errors='coerce')
                                 for col in ('open', 'high', 'low', 'vol'))
        volMa = vol.rolling(kVolMaPeriod, min_periods=kVolMaPeriod).mean()
        rvol = vol / volMa.replace(0, np.nan)
        rvolPct = rvol.rolling(kRankWindow, min_periods=kVolMaPeriod).rank(pct=True)
        isHuge = vol > volMa * kHugeVolMult
        df['vol_ma'], df['rvol'], df['rvol_pct'] = volMa, rvol, rvolPct
        df['rvol_top5'] = rvolPct >= 0.95
        df['rvol_top10'] = rvolPct >= 0.90
        df['is_huge_vol'] = isHuge
        for name, series in (('open', open_), ('high', high), ('low', low), ('mid', (high + low) * 0.5)):
            df[f'huge_{name}'] = series.where(isHuge)

    def volAnomalyTa(self, data: pdData | pd.DataFrame) -> pdData:
        frame = self._frame(data)
        self.applyVolAnomaly(frame)
        return pdData(data=frame, style='copy')

    # ── 核心: 最近支撑/阻力 ──
    def findZones(self, data: pdData | pd.DataFrame, price: float | None = None,
                  tick: float = 0.0) -> srResult:
        """price 缺省取末根收盘价(实盘末根未收盘时请显式传入), tick=0 时从收盘价推断
        数据不足/空值/疑似未复权等异常: warn 并返回空结果(reason 标明原因), 调用方按空结果处理
        """
        frame = self._frame(data)
        if 'candle_begin_time' in frame.columns:    # 无时间列则信任输入顺序
            frame['candle_begin_time'] = pd.to_datetime(frame['candle_begin_time'], errors='coerce')
            frame = (frame.dropna(subset=['candle_begin_time'])
                     .sort_values('candle_begin_time', kind='stable')
                     .drop_duplicates('candle_begin_time', keep='last'))
        frame = frame.tail(self._lookback or len(frame)).reset_index(drop=True)
        bars = len(frame)
        price = self._lastPrice(frame, price)

        missing = [col for col in ('high', 'low', 'close') if col not in frame.columns]
        if missing:
            return self._empty(kReasonBadData, f'K线缺少必要列: {missing}', price, bars)
        if bars < kMinBars:
            return self._empty(kReasonBars, f'K线不足({bars}根<{kMinBars}根), 请补充更长历史',
                               price, bars)

        ohlc = frame[['high', 'low', 'close']]
        if ohlc.isna().any().any():
            return self._empty(kReasonBadData, 'K线存在空值/非数值', price, bars)
        if (ohlc <= 0).any().any():
            return self._empty(kReasonBadData, 'K线存在非正价格', price, bars)
        if (frame['high'] < frame['low']).any():
            return self._empty(kReasonBadData, 'K线 high < low', price, bars)
        if not price > 0:
            return self._empty(kReasonBadData, f'price 非正/缺失: {price}', price, bars)

        # 拆股/未复权: 开盘价相对前收出现整数倍/整分数倍跳空
        splitRatio = self._splitRatio(frame)
        if splitRatio:
            return self._empty(kReasonBadData,
                               f'检测到{splitRatio:g}倍跳空, 疑似拆股/未复权数据, 请使用复权K线',
                               price, bars)

        atr = self._atrValue(frame)
        if not np.isfinite(atr) or atr <= 0:
            return self._empty(kReasonBadData, f'ATR 缺失或非正: {atr}', price, bars)
        if not np.isfinite(tick) or tick <= 0:
            diffs = np.diff(np.unique(frame['close'].round(10)))
            tick = float(diffs.min()) if len(diffs) else 0.0
        if self._volume:
            self.applyVolAnomaly(frame)

        zones = self._zones(frame, atr, price, tick)
        below = [z for z in zones if z.high <= price]
        above = [z for z in zones if z.low >= price]
        insideSupport = max((z for z in zones
                             if z.side == 'support' and z.low < price < z.high),
                            key=lambda z: z.high, default=None)
        insideResistance = min((z for z in zones
                                if z.side == 'resistance' and z.low < price < z.high),
                               key=lambda z: z.low, default=None)
        support = insideSupport or max(below, key=lambda z: z.high, default=None)
        resistance = insideResistance or min(above, key=lambda z: z.low, default=None)
        # 现价同时落在供需两个区间(两簇重叠)时, 触碰多的一侧保留, 另一侧改用严格在现价外的区间
        if insideSupport is not None and insideResistance is not None:
            if insideSupport.touches >= insideResistance.touches:
                resistance = min(above, key=lambda z: z.low, default=None)
            else:
                support = max(below, key=lambda z: z.high, default=None)
        support = self._clip(support, price, 'support', atr)
        resistance = self._clip(resistance, price, 'resistance', atr)
        warns = tuple(message for zone, message in (
            (support, '未找到有效支撑(数据范围内没有满足触碰次数的低点区间)'),
            (resistance, '未找到有效阻力(数据范围内没有满足触碰次数的高点区间)')) if zone is None)
        for message in warns:
            warn(message)
        return srResult(support, resistance, price, atr, bars,
                        kReasons[(support is not None, resistance is not None)], warns)

    @staticmethod
    def fibTargets(swingLow: float, swingHigh: float) -> dict[str, float]:
        """PRICE_DISCOVERY 阶段生成 Fib 1.272 / 1.618 / 2.0 扩展位"""
        ratios = {'fib_1272': 1.272, 'fib_1618': 1.618, 'fib_2000': 2.0}
        return {name: swingLow + (swingHigh - swingLow) * ratio for name, ratio in ratios.items()}

    # ── 内部实现 ──
    @staticmethod
    def _frame(data: pdData | pd.DataFrame) -> pd.DataFrame:
        raw = data.raw() if isinstance(data, pdData) else data
        frame = pd.DataFrame(raw).copy()
        for col in ('open', 'high', 'low', 'close', 'vol'):
            if col in frame.columns:
                frame[col] = pd.to_numeric(frame[col], errors='coerce')
        return frame

    @staticmethod
    def _lastPrice(frame: pd.DataFrame, price: float | None) -> float:
        if price is not None:
            return float(price)
        if frame.empty or 'close' not in frame.columns:
            return float('nan')
        return float(frame['close'].iloc[-1])

    def _atrValue(self, frame: pd.DataFrame) -> float:
        """优先用调用方链进来的 atr 列, 缺失/非法时现算"""
        if 'atr' in frame.columns:
            value = float(pd.to_numeric(frame['atr'], errors='coerce').iloc[-1])
            if np.isfinite(value) and value > 0:
                return value
        return float(self._atrSeries(frame).iloc[-1])

    @staticmethod
    def _splitRatio(frame: pd.DataFrame) -> float:
        reference = frame['open'] if 'open' in frame.columns else frame['close']
        ratio = (reference / frame['close'].shift(1)).to_numpy(dtype=float)
        ratio = ratio[np.isfinite(ratio)]
        if not len(ratio):
            return 0.0
        hit = np.abs(ratio[:, None] - kSplitRatios) <= kSplitTol * kSplitRatios
        if not hit.any():
            return 0.0
        return float(kSplitRatios[hit.any(axis=0)][0])

    @staticmethod
    def _empty(reason: str, message: str, price: float, bars: int,
               atr: float = np.nan) -> srResult:
        warn(message)
        return srResult(None, None, float(price), float(atr), bars, reason, (message,))

    @staticmethod
    def _clip(zone: zoneRange | None, price: float, side: str,
              atr: float) -> zoneRange | None:
        """输出区间只保留现价一侧: 支撑上沿/阻力下沿贴住现价"""
        if zone is None:
            return None
        if side == 'support' and zone.high > price:
            low, high = zone.low, price
        elif side == 'resistance' and zone.low < price:
            low, high = price, zone.high
        else:
            return zone
        if high <= low:
            return None
        mid = (low + high) * 0.5
        return replace(zone, low=low, high=high, widthATR=(high - low) / atr,
                       widthPct=(high - low) / mid * 100.0)

    @staticmethod
    def _atrSeries(frame: pd.DataFrame) -> pd.Series:
        prevClose = frame['close'].shift()
        trueRange = np.maximum(frame['high'] - frame['low'],
                               np.maximum((frame['high'] - prevClose).abs(),
                                          (frame['low'] - prevClose).abs()))
        return trueRange.ewm(alpha=1.0 / kAtrPeriod, adjust=False).mean()

    @staticmethod
    def _pivotMasks(frame: pd.DataFrame) -> dict[str, pd.Series]:
        """枢轴 = 左侧 N 根严格更极端、右侧 N 根不更差, 平顶/平底只记第一根; 枢轴位置即极值那根"""
        high, low, n = frame['high'], frame['low'], kSwingBars
        return {
            'H': (high > high.rolling(n).max().shift(1)) & (high >= high.rolling(n).max().shift(-n)),
            'L': (low < low.rolling(n).min().shift(1)) & (low <= low.rolling(n).min().shift(-n))}

    def _zones(self, frame: pd.DataFrame, atr: float, price: float, tick: float) -> list[zoneRange]:
        masks = self._pivotMasks(frame)
        times = frame.get('candle_begin_time')
        # 巨量K与同根结构枢轴重复时只记结构那次, 避免一根K计两次触碰
        huge = (frame['is_huge_vol'] if self._volume and 'is_huge_vol' in frame.columns
                else pd.Series(False, index=frame.index))
        parts = [pd.DataFrame({'time': times[mask] if times is not None else None,
                               'price': frame[col][mask], 'kind': kind, 'src': src})
                 for kind, col in (('H', 'high'), ('L', 'low'))
                 for mask, src in ((masks[kind], kind), (huge & ~masks[kind], 'V')) if mask.any()]
        if not parts:
            return []
        zones: list[zoneRange] = []
        maxGap, maxSpan = self._preset['mergeGapAtr'] * atr, self._preset['maxWidthAtr'] * atr
        # 高低点分开聚类: 避免把"2023 年的高点"和"2024 年的低点"按价位并到一起
        for kind, items in pd.concat(parts, ignore_index=True).groupby('kind'):
            items = items.sort_values('price')
            prices = items['price'].to_numpy(dtype=float)
            # 贪心聚类: 与前一点空隙超 maxGap 或整组跨度超 maxSpan 则另起一组, touches 才与区间宽度一致
            starts = [0]
            for i in range(1, len(prices)):
                if prices[i] - prices[i - 1] > maxGap or prices[i] - prices[starts[-1]] > maxSpan:
                    starts.append(i)
            kindSide = 'support' if kind == 'L' else 'resistance'
            for begin, end in zip(starts, starts[1:] + [len(prices)]):
                touches = end - begin
                if touches < self._minTouches:
                    continue
                minP, maxP = prices[begin], prices[end - 1]
                mid = (minP + maxP) * 0.5
                width = max(maxP - minP, self._preset['minWidthAtr'] * atr, kMinTicks * tick)
                width = min(width, kMaxWidthPct / 100.0 * mid)
                width = max(width, tick)        # 至少一个报价单位, 防止被上限压没
                if maxP < price:
                    side = 'support'
                elif minP > price:
                    side = 'resistance'
                else:
                    side = kindSide
                # edge: 支撑贴最高触碰/阻力贴最低触碰; wick: 支撑贴最低插针/阻力贴最高插针
                if self._anchor == 'center':
                    low = mid - width * 0.5
                elif (self._anchor == 'edge') == (side == 'support'):
                    low = maxP - width
                else:
                    low = minP
                high = low + width
                # 单侧触碰簇不扩展到现价另一侧; 跨现价的簇保持原样(现价就在区间内)
                if maxP < price:
                    high = min(high, price)
                elif minP > price:
                    low = max(low, price)
                # 分侧以最终边界为准, 避免"支撑出现在现价上方/阻力跑到现价下方"
                if high < price:
                    side = 'support'
                elif low > price:
                    side = 'resistance'
                else:
                    side = kindSide
                width = high - low
                if width <= tick:
                    continue
                lastTouch = items['time'].iloc[begin:end].max()
                zones.append(zoneRange(
                    low=low, high=high, widthATR=width / atr,
                    widthPct=width / ((low + high) * 0.5) * 100.0, touches=touches,
                    lastTouch=None if pd.isna(lastTouch) else lastTouch,
                    state='fresh' if side == kindSide else 'flip', side=side,
                    sources=tuple(items['src'].iloc[begin:end])))
        return zones