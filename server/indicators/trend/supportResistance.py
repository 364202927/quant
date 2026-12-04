"""支撑/阻力区间指标: 市场结构(因果 swing/EQH/EQL/新高) + 量能异常 + 最近有效支撑阻力

用法:
    sr = supportResistance()
    sr.delimit(mode='base')                    # 区间模式: core / base / wide
    df = sr.calculateTa(candles).raw()         # 结构列(swing_high/low, is_eqh/eql, is_price_discovery)
    sr.applyVolAnomaly(df)                     # 需要巨量K档位/rvol时才调用
    result = sr.findZones(candles)             # 最近支撑/阻力; 数据不足或异常时 warn 并返回空
"""
from dataclasses import dataclass

from server.indicators.baseIndicators import *
from server.utils import warn


@dataclass(frozen=True)
class zoneRange:
    """一个支撑/阻力区间"""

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


class supportResistance(baseIndicators):
    """支撑阻力区间: 结构与量能异常合并, 宽度按输入周期 ATR 标定, 跨品种复用"""

    MODES = {
        # 聚得更紧: 只保留密集触碰的核心带(适合挂单)
        'core': {'gapAtr': 0.25, 'mergeGapAtr': 0.35, 'minWidthAtr': 0.40, 'maxWidthAtr': 0.50},
        # 默认: 允许把相邻低点并成一个基底(接近手画区间)
        'base': {'gapAtr': 0.25, 'mergeGapAtr': 0.50, 'minWidthAtr': 0.40, 'maxWidthAtr': 0.70},
        # 更宽: 周线/月线等大级别
        'wide': {'gapAtr': 0.30, 'mergeGapAtr': 0.80, 'minWidthAtr': 0.50, 'maxWidthAtr': 1.00},
    }
    # 拆股/反向拆股的可疑跳空比例(含容差判定)
    SPLIT_RATIOS = (0.5, 1 / 3, 0.25, 0.2, 1 / 6, 1 / 8, 10, 8, 6, 5, 4, 3, 2)

    def init(self) -> None:
        self._left, self._right = 3, 3          # swing 左右确认根数
        self._eqTolAtr = 0.15                   # EQH/EQL 容差(ATR倍数)
        self._highWindow = 365                  # 新高回看根数
        self._atrPeriod = 14
        self._maPeriod, self._hugeMult, self._rankWindow = 20, 2.5, 120
        self._mode = 'base'
        self._gapAtr = 0.25                     # 聚类空隙(ATR倍数)
        self._mergeGapAtr = 0.50                # 相邻区间合并的最大空隙
        self._minWidthAtr = 0.40                # 区间宽度下限
        self._maxWidthAtr = 0.70                # 区间宽度上限(超过则合并/裁剪)
        self._anchor = 'center'                 # center: 居中扩展; wick: 贴最外侧插针; edge: 贴最内侧触碰
        self._minTouches = 2                    # 有效触碰次数下限
        self._minBars = 100                     # K线根数下限
        self._minTicks = 3                      # 最小宽度(报价单位倍数)
        self._tickSize = 0.0                    # 0=从数据推断
        self._maxWidthPct = 10.0                # 宽度占价格上限(%)
        self._splitTol = 0.015                  # 拆股比例容差

    def delimit(self, mode: str = 'base', **kwargs) -> None:
        """mode 决定区间模式默认值, 其余参数可单独覆盖"""
        preset = self.MODES.get(mode, self.MODES['base'])
        self._mode = mode if mode in self.MODES else 'base'
        self._gapAtr = kwargs.get('gapAtr', preset['gapAtr'])
        self._mergeGapAtr = kwargs.get('mergeGapAtr', preset['mergeGapAtr'])
        self._minWidthAtr = kwargs.get('minWidthAtr', preset['minWidthAtr'])
        self._maxWidthAtr = kwargs.get('maxWidthAtr', preset['maxWidthAtr'])
        self._anchor = kwargs.get('anchor', self._anchor)
        self._left = kwargs.get('left', self._left)
        self._right = kwargs.get('right', self._right)
        self._eqTolAtr = kwargs.get('eqTolAtr', self._eqTolAtr)
        self._highWindow = kwargs.get('highWindow', self._highWindow)
        self._atrPeriod = kwargs.get('atrPeriod', self._atrPeriod)
        self._maPeriod = kwargs.get('maPeriod', self._maPeriod)
        self._hugeMult = kwargs.get('hugeMult', self._hugeMult)
        self._rankWindow = kwargs.get('rankWindow', self._rankWindow)
        self._minTouches = kwargs.get('minTouches', self._minTouches)
        self._minBars = kwargs.get('minBars', self._minBars)
        self._minTicks = kwargs.get('minTicks', self._minTicks)
        self._tickSize = kwargs.get('tickSize', self._tickSize)
        self._maxWidthPct = kwargs.get('maxWidthPct', self._maxWidthPct)
        self._splitTol = kwargs.get('splitTol', self._splitTol)

    # ── 结构列 ──
    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        # frame, _ = self._structure(data)
        frame, _ = self._findZones(data)
        return pdData(data=frame, style='copy')
    def calculateTa(self, data: pdData | pd.DataFrame) -> pdData:
        return self.calculate(data)

    # ── 量能异常列(按需) ──
    def applyVolAnomaly(self, df: pd.DataFrame) -> None:
        """原地补齐量能异常列, 供巨量K档位与 rvol 过滤使用"""
        if 'vol' not in df.columns:
            warn('applyVolAnomaly 缺少必要列: vol')
            return
        vol = pd.to_numeric(df['vol'], errors='coerce')
        volMa = vol.rolling(self._maPeriod, min_periods=self._maPeriod).mean()
        rvol = vol / volMa.replace(0, np.nan)
        isHuge = vol > volMa * self._hugeMult
        high = pd.to_numeric(df['high'], errors='coerce') if 'high' in df.columns else np.nan
        low = pd.to_numeric(df['low'], errors='coerce') if 'low' in df.columns else np.nan
        open_ = pd.to_numeric(df['open'], errors='coerce') if 'open' in df.columns else np.nan
        df['vol_ma'] = volMa
        df['rvol'] = rvol
        df['rvol_pct'] = rvol.rolling(self._rankWindow, min_periods=self._maPeriod).rank(pct=True)
        df['rvol_top5'] = df['rvol_pct'] >= 0.95
        df['rvol_top10'] = df['rvol_pct'] >= 0.90
        df['is_huge_vol'] = isHuge
        df['huge_open'] = np.where(isHuge, open_, np.nan)
        df['huge_high'] = np.where(isHuge, high, np.nan)
        df['huge_low'] = np.where(isHuge, low, np.nan)
        df['huge_mid'] = np.where(isHuge, (high + low) * 0.5, np.nan)

    def volAnomalyTa(self, data: pdData | pd.DataFrame) -> pdData:
        frame = self._frame(data)
        self.applyVolAnomaly(frame)
        return pdData(data=frame, style='copy')

    # ── 核心: 最近支撑/阻力 ──
    def _findZones(self, data: pdData | pd.DataFrame, price: float | None = None) -> srResult:
        def _close(frame: pd.DataFrame, price: float | None) -> float:
            if price is not None:
                return float(price)
            if frame.empty or 'close' not in frame.columns:
                return np.nan
            return float(frame['close'].iloc[-1])
        def _guard(self, frame: pd.DataFrame, bars: int) -> tuple[str, str] | None:
            if bars < self._minBars:
                return kReasonBars, f'K线不足({bars}根<{self._minBars}根), 请补充更长历史后重试'
            missing = [col for col in ('high', 'low', 'close') if col not in frame.columns]
            if missing:
                return kReasonBadData, f'K线缺少必要列: {missing}'
            if frame[['high', 'low', 'close']].isna().any().any():
                return kReasonBadData, 'K线存在空值/非数值, 数据异常'
            if (frame['close'] <= 0).any() or (frame['high'] <= 0).any() or (frame['low'] <= 0).any():
                return kReasonBadData, 'K线存在非正价格, 数据异常'
            if (frame['high'] < frame['low']).any():
                return kReasonBadData, 'K线 high < low, 数据异常'
            return None
        def _empty(self, reason: str, message: str | list[str], price: float, bars: int,atr: float = np.nan) -> srResult:
            messages = (message,) if isinstance(message, str) else tuple(message)
            for item in messages:
                warn(item)
            return srResult(None, None, price, atr, bars, reason, messages)
        def _clean(frame: pd.DataFrame) -> pd.DataFrame:
            if 'candle_begin_time' not in frame.columns:
                return frame.reset_index(drop=True)
            frame = frame.copy()
            frame['candle_begin_time'] = pd.to_datetime(frame['candle_begin_time'], errors='coerce')
            frame = frame.dropna(subset=['candle_begin_time'])
            frame = frame.sort_values('candle_begin_time')
            return frame.drop_duplicates(subset=['candle_begin_time'], keep='last').reset_index(drop=True)
        def _splitRatio(self, frame: pd.DataFrame) -> float:
            reference = frame['open'] if 'open' in frame.columns else frame['close']
            ratio = (reference / frame['close'].shift(1)).to_numpy(dtype=float)
            ratio = ratio[np.isfinite(ratio)]
            for target in self.SPLIT_RATIOS:
                if np.any(np.abs(ratio - target) <= self._splitTol * target):
                    return float(target)
            return 0.0
        def _atrSeries(self, frame: pd.DataFrame) -> pd.Series:
            prevClose = frame['close'].shift()
            trueRange = np.maximum(frame['high'] - frame['low'],
                                np.maximum((frame['high'] - prevClose).abs(),
                                            (frame['low'] - prevClose).abs()))
            return trueRange.ewm(alpha=1.0 / self._atrPeriod, adjust=False).mean()
        def _atrValue(self, frame: pd.DataFrame) -> float:
            if 'atr' in frame.columns:
                value = float(pd.to_numeric(frame['atr'], errors='coerce').iloc[-1])
                if np.isfinite(value) and value > 0:
                    return value
            return float(_atrSeries(frame).iloc[-1])
        def _tick(self, frame: pd.DataFrame) -> float:
            if self._tickSize > 0:
                return float(self._tickSize)
            values = np.unique(np.round(frame['close'].dropna().to_numpy(dtype=float), 10))
            if len(values) < 3:
                return 0.0
            diffs = np.diff(values)
            diffs = diffs[diffs > 0]
            return float(np.min(diffs)) if len(diffs) else 0.0
        #
        frame = self._frame(data)
        guard = _guard(frame, len(frame))
        if guard is not None:
            return _empty(guard[0], guard[1], _close(frame, price), len(frame))
        frame = _clean(frame)
        guard = _guard(frame, len(frame))
        if guard is not None:
            return _empty(guard[0], guard[1], _close(frame, price), len(frame))
        price = _close(frame, price)
        bars = len(frame)
        splitRatio = _splitRatio(frame)
        if splitRatio:
            return _empty(kReasonBadData,
                               f'检测到{splitRatio:g}倍跳空, 疑似拆股/未复权数据, 请使用复权K线',
                               price, bars)
        atr = _atrValue(frame)
        if not np.isfinite(atr) or atr <= 0:
            return _empty(kReasonBadData, 'ATR 缺失或非正, 数据异常', price, bars)

        _, pivots = self._structure(frame)
        warns: list[str] = []
        zones = self._zones(pivots, atr, price, _tick(frame))
        support = max((z for z in zones if z.side == 'support'), key=lambda z: z.high, default=None)
        resistance = min((z for z in zones if z.side == 'resistance'), key=lambda z: z.low,
                         default=None)
        if support is None:
            warns.append('未找到有效支撑(数据范围内没有满足触碰次数的低点区间)')
        if resistance is None:
            warns.append('未找到有效阻力(数据范围内没有满足触碰次数的高点区间)')
        if support is None and resistance is None:
            return _empty(kReasonNoZone, warns, price, bars, atr)
        reason = kReasonOk if support and resistance else (kReasonNoSupport if support is None
                                                           else kReasonNoResistance)
        for message in warns:
            warn(message)
        return srResult(support, resistance, price, atr, bars, reason, tuple(warns))

    @staticmethod
    def fibTargets(swingLow: float, swingHigh: float) -> dict[str, float]:
        """PRICE_DISCOVERY 阶段生成 Fib 1.272 / 1.618 / 2.0 扩展位"""
        span = swingHigh - swingLow
        return {
            'fib_1272': swingLow + span * 1.272,
            'fib_1618': swingLow + span * 1.618,
            'fib_2000': swingLow + span * 2.000}

    # ── 内部实现 ──
    @staticmethod
    def _frame(data: pdData | pd.DataFrame) -> pd.DataFrame:
        raw = data.raw() if isinstance(data, pdData) else data
        frame = raw.copy() if isinstance(raw, pd.DataFrame) else pd.DataFrame(raw)
        for col in ('open', 'high', 'low', 'close', 'vol'):
            if col in frame.columns:
                frame[col] = pd.to_numeric(frame[col], errors='coerce')
        return frame

    def _structure(self, data: pdData | pd.DataFrame) -> tuple[pd.DataFrame, list[tuple]]:
        frame = self._frame(data)
        missing = [col for col in ('high', 'low', 'close') if col not in frame.columns]
        if missing:
            raise KeyError(f"计算市场结构缺少必要列: {missing}")
        n = len(frame)
        win = self._left + self._right + 1
        high = frame['high'].to_numpy(dtype=float)
        low = frame['low'].to_numpy(dtype=float)
        atrVals = self._atrSeries(frame).to_numpy(dtype=float)
        times = (frame['candle_begin_time'].to_numpy()
                 if 'candle_begin_time' in frame.columns else np.full(n, None, dtype=object))

        rollMax = frame['high'].rolling(win, min_periods=win).max().to_numpy(dtype=float)
        rollMin = frame['low'].rolling(win, min_periods=win).min().to_numpy(dtype=float)
        swingHigh = np.full(n, np.nan)
        swingLow = np.full(n, np.nan)
        isEqh = np.zeros(n, dtype=bool)
        isEql = np.zeros(n, dtype=bool)
        pivots: list[tuple] = []
        lastSh, lastSl = np.nan, np.nan

        for i in range(win - 1, n):
            pivotIdx = i - self._right
            tol = atrVals[i] * self._eqTolAtr if np.isfinite(atrVals[i]) else 0.0
            if high[pivotIdx] == rollMax[i]:
                curH = high[pivotIdx]
                swingHigh[i] = curH
                if np.isfinite(lastSh) and abs(curH - lastSh) <= tol:
                    isEqh[i] = True
                lastSh = curH
                pivots.append((times[pivotIdx], float(curH), 'H'))
            if low[pivotIdx] == rollMin[i]:
                curL = low[pivotIdx]
                swingLow[i] = curL
                if np.isfinite(lastSl) and abs(curL - lastSl) <= tol:
                    isEql[i] = True
                lastSl = curL
                pivots.append((times[pivotIdx], float(curL), 'L'))

        frame['swing_high'] = swingHigh
        frame['swing_low'] = swingLow
        frame['is_eqh'] = isEqh
        frame['is_eql'] = isEql
        prevHigh = frame['high'].shift(1).rolling(self._highWindow, min_periods=1).max()
        frame['is_price_discovery'] = frame['high'] > prevHigh
        return frame, pivots

    def _zones(self, pivots: list[tuple], atr: float, price: float, tick: float) -> list[zoneRange]:
        def _groupItems(self, items: list[tuple], atr: float) -> list[list[tuple]]:
            groups: list[list[tuple]] = []
            for item in items:
                if groups and item[1] - groups[-1][-1][1] <= self._gapAtr * atr:
                    groups[-1].append(item)
                    continue
                groups.append([item])
            return groups
        
        def _mergeGroups(self, groups: list[list[tuple]], atr: float) -> list[list[tuple]]:
            merged: list[list[tuple]] = []
            for group in groups:
                if merged:
                    previous = merged[-1]
                    span = group[-1][1] - previous[0][1]
                    gap = group[0][1] - previous[-1][1]
                    if span <= self._maxWidthAtr * atr and gap <= self._mergeGapAtr * atr:
                        merged[-1] = previous + group
                        continue
                merged.append(group)
            return merged
        
        def _bounds(self, side: str, minP: float, maxP: float, width: float) -> tuple[float, float]:
            mid = (minP + maxP) * 0.5
            if self._anchor == 'center':
                return mid - width * 0.5, mid + width * 0.5
            if side == 'support':
                if self._anchor == 'edge':
                    return maxP - width, maxP
                return minP, minP + width
            if self._anchor == 'edge':
                return minP, minP + width
            return maxP - width, maxP
        
        def _state(kind: str, side: str) -> str:
            flipped = (kind == 'L' and side == 'resistance') or (kind == 'H' and side == 'support')
            return 'flip' if flipped else 'fresh'
        
        def _buildZone(self, group: list[tuple], kind: str, atr: float, price: float, tick: float) -> zoneRange | None:
            prices = [item[1] for item in group]
            minP, maxP = min(prices), max(prices)
            mid = (minP + maxP) * 0.5
            span = maxP - minP
            width = min(max(span, self._minWidthAtr * atr), self._maxWidthAtr * atr)
            width = max(width, self._minTicks * tick)
            cap = self._maxWidthPct / 100.0 * mid
            if cap > 0 and width > cap:
                width = cap
            if maxP < price:
                side = 'support'
            elif minP > price:
                side = 'resistance'
            else:
                side = 'support' if kind == 'L' else 'resistance'
            low, high = _bounds(side, minP, maxP, width)
            if low <= 0 or high <= low:
                return None
            return zoneRange(
                low=low, high=high, widthATR=(high - low) / atr,
                widthPct=(high - low) / ((low + high) * 0.5) * 100.0, touches=len(group),
                lastTouch=max((item[0] for item in group if item[0] is not None), default=None),
                state=self._state(kind, side), side=side,
                sources=tuple(item[2] for item in group))
        
        def _collapse(pivots: list[tuple], decimals: int) -> list[tuple]:
            unique = {}
            for item in pivots:
                unique.setdefault((item[2], round(item[1], decimals)), item)
            return sorted(unique.values(), key=lambda item: item[1])
        #
        if not pivots or price <= 0:
            return []
        decimals = max(0, int(round(-np.log10(tick)))) if tick > 0 else 8
        zones: list[zoneRange] = []
        # 高低点分开聚类: 避免把"2023 年的高点"和"2024 年的低点"按价位并到一起
        for kind in ('L', 'H'):
            items = _collapse([item for item in pivots if item[2] == kind], decimals)
            for group in _mergeGroups(_groupItems(items, atr), atr):
                if len(group) < self._minTouches:
                    continue
                zones.append(_buildZone(group, kind, atr, price, tick))
        return [zone for zone in zones if zone is not None]