from server.indicators.baseIndicators import *


class vpvr(baseIndicators):
    """成交量分布 (Volume Profile / VPVR): 按[low, high]摊量, POC连续扩展输出 POC / VAH / VAL"""

    def init(self) -> None:
        self._days = 90             # 回看天数(>0按candle_begin_time自动切片, 0则改用window根数)
        self._window = 100          # days=0时生效的K线根数
        self._bins = 50             # 价格分档数
        self._valueAreaRatio = 0.70 # 价值区成交量占比
        self._rolling = False       # False仅算最新窗口填末行(实盘快), True逐根滚动(回测用)

    def delimit(self, **kwargs) -> None:
        self._days = kwargs.get('days', self._days)
        self._window = kwargs.get('window', self._window)
        self._bins = kwargs.get('bins', self._bins)
        self._valueAreaRatio = kwargs.get('valueAreaRatio', self._valueAreaRatio)
        self._rolling = kwargs.get('rolling', self._rolling)

    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        return pdData(data=self._compute(data), style='copy')

    def calculateTa(self, data: pdData | pd.DataFrame) -> pdData:
        return self.calculate(data)

    def _compute(self, data: pdData | pd.DataFrame) -> pd.DataFrame:
        raw = data.raw() if isinstance(data, pdData) else data
        pf = raw.copy()
        n = len(pf)
        pf['poc'], pf['vah'], pf['val'] = np.nan, np.nan, np.nan
        if n == 0:
            return pf

        highs = pf['high'].values.astype(float)
        lows = pf['low'].values.astype(float)
        vols = pf['vol'].values.astype(float)
        starts = self._windowStarts(pf)

        if not self._rolling:
            s = int(starts[-1])
            poc, vah, val = self.calcWindow(highs[s:], lows[s:], vols[s:])
            pf.iloc[-1, pf.columns.get_loc('poc')] = poc
            pf.iloc[-1, pf.columns.get_loc('vah')] = vah
            pf.iloc[-1, pf.columns.get_loc('val')] = val
            return pf

        pocArr, vahArr, valArr = np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan)
        for i in range(n):
            s = int(starts[i])
            pocArr[i], vahArr[i], valArr[i] = self.calcWindow(highs[s:i + 1], lows[s:i + 1], vols[s:i + 1])
        pf['poc'], pf['vah'], pf['val'] = pocArr, vahArr, valArr
        return pf

    def _windowStarts(self, pf: pd.DataFrame) -> np.ndarray:
        n = len(pf)
        if self._days > 0 and 'candle_begin_time' in pf.columns:
            times = pd.to_datetime(pf['candle_begin_time']).values
            cutoffs = times - np.timedelta64(self._days, 'D')
            return np.searchsorted(times, cutoffs, side='left')
        return np.maximum(0, np.arange(n) - self._window + 1)

    def calcWindow(self, highs: np.ndarray, lows: np.ndarray, vols: np.ndarray) -> tuple[float, float, float]:
        """单窗口分布: 将每根K线成交量均匀摊入[low, high]对应档位, 从POC向两侧连续扩展"""
        totalVol = float(np.nansum(vols))
        if totalVol <= 0 or len(highs) == 0:
            return np.nan, np.nan, np.nan

        pMin, pMax = float(np.nanmin(lows)), float(np.nanmax(highs))
        if pMax <= pMin:
            return pMin, pMin, pMin

        bins = self._bins
        binSize = (pMax - pMin) / bins
        loBins = np.clip(((lows - pMin) / binSize).astype(int), 0, bins - 1)
        hiBins = np.clip(((highs - pMin) / binSize).astype(int), 0, bins - 1)

        # 用差分数组 O(N) 完成每根K线区间均匀摊量
        diff = np.zeros(bins + 1, dtype=float)
        counts = hiBins - loBins + 1
        perBin = vols / counts
        np.add.at(diff, loBins, perBin)
        np.add.at(diff, hiBins + 1, -perBin)
        hist = np.cumsum(diff[:-1])

        pocIdx = int(np.argmax(hist))
        target = totalVol * self._valueAreaRatio
        acc = float(hist[pocIdx])
        lo, hi = pocIdx, pocIdx

        while acc < target and (lo > 0 or hi < bins - 1):
            leftVol = hist[lo - 1] if lo > 0 else -1.0
            rightVol = hist[hi + 1] if hi < bins - 1 else -1.0
            if rightVol >= leftVol:
                hi += 1
                acc += float(hist[hi])
            else:
                lo -= 1
                acc += float(hist[lo])

        return pMin + (pocIdx + 0.5) * binSize, pMin + (hi + 1.0) * binSize, pMin + lo * binSize