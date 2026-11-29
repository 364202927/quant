from server.indicators.baseIndicators import *

class marketStructure(baseIndicators):
    """市场结构: 因果Swing高低点、EQH/EQL平行高低点、365日新高与Fib扩展"""

    def init(self) -> None:
        self._left = 3
        self._right = 3
        self._eqTolAtr = 0.15     # EQH/EQL 判定容差(ATR倍数)
        self._highWindow = 365    # 新高回看窗口(日线365根)

    def delimit(self, **kwargs) -> None:
        self._left = kwargs.get('left', self._left)
        self._right = kwargs.get('right', self._right)
        self._eqTolAtr = kwargs.get('eqTolAtr', self._eqTolAtr)
        self._highWindow = kwargs.get('highWindow', self._highWindow)

    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        return pdData(data=self._compute(data), style='copy')

    def calculateTa(self, data: pdData | pd.DataFrame) -> pdData:
        return self.calculate(data)

    def _compute(self, data: pdData | pd.DataFrame) -> pd.DataFrame:
        raw = data.raw() if isinstance(data, pdData) else data
        pf = raw.copy()
        n = len(pf)
        win = self._left + self._right + 1

        high = pf['high'].values
        low = pf['low'].values
        atrVals = pf['atr'].values if 'atr' in pf.columns else talib.ATR(high, low, pf['close'].values, timeperiod=14)

        # 因果确认: i - right 处极值在 i 根收盘时才确认, 避免未来函数
        rollMax = pf['high'].rolling(win, min_periods=win).max().values
        rollMin = pf['low'].rolling(win, min_periods=win).min().values

        swingHigh = np.full(n, np.nan)
        swingLow = np.full(n, np.nan)
        isEqh = np.zeros(n, dtype=bool)
        isEql = np.zeros(n, dtype=bool)
        lastSh, lastSl = np.nan, np.nan

        for i in range(win - 1, n):
            pivotIdx = i - self._right
            tol = atrVals[i] * self._eqTolAtr if not np.isnan(atrVals[i]) else 0.0

            if high[pivotIdx] == rollMax[i]:
                curH = high[pivotIdx]
                swingHigh[i] = curH
                if not np.isnan(lastSh) and abs(curH - lastSh) <= tol:
                    isEqh[i] = True
                lastSh = curH

            if low[pivotIdx] == rollMin[i]:
                curL = low[pivotIdx]
                swingLow[i] = curL
                if not np.isnan(lastSl) and abs(curL - lastSl) <= tol:
                    isEql[i] = True
                lastSl = curL

        pf['swing_high'] = swingHigh
        pf['swing_low'] = swingLow
        pf['is_eqh'] = isEqh
        pf['is_eql'] = isEql
        prevHigh = pf['high'].shift(1).rolling(self._highWindow, min_periods=1).max()
        pf['is_price_discovery'] = pf['high'] > prevHigh
        return pf

    @staticmethod
    def fibTargets(swingLow: float, swingHigh: float) -> dict[str, float]:
        """PRICE_DISCOVERY 阶段生成 Fib 1.272 / 1.618 / 2.0 虚拟止盈位"""
        span = swingHigh - swingLow
        return {
            'fib_1272': swingLow + span * 1.272,
            'fib_1618': swingLow + span * 1.618,
            'fib_2000': swingLow + span * 2.000,
        }