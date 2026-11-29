from server.indicators.baseIndicators import *

class cvd(baseIndicators):
    """累计成交量差 (CVD): 增量CVD、滚动CVD、斜率、失衡度、吸收信号及现货/永续同向判定"""

    def init(self) -> None:
        self._days = 90             # 斜率回看天数(>0自动按K线周期换算根数, 0则用slopeWindow)
        self._slopeWindow = 90
        self._rollWin = 20          # 滚动CVD与吸收均量周期
        self._absorbVolMult = 1.5
        self._absorbBodyRatio = 0.3

    def delimit(self, **kwargs) -> None:
        self._days = kwargs.get('days', self._days)
        self._slopeWindow = kwargs.get('slopeWindow', self._slopeWindow)
        self._rollWin = kwargs.get('rollWin', self._rollWin)
        self._absorbVolMult = kwargs.get('absorbVolMult', self._absorbVolMult)
        self._absorbBodyRatio = kwargs.get('absorbBodyRatio', self._absorbBodyRatio)

    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        raw = data.raw() if isinstance(data, pdData) else data
        pf = raw.copy()
        self.apply(pf, useTa=False)
        return pdData(data=pf, style='copy')

    def calculateTa(self, data: pdData | pd.DataFrame) -> pdData:
        raw = data.raw() if isinstance(data, pdData) else data
        pf = raw.copy()
        self.apply(pf, useTa=True)
        return pdData(data=pf, style='copy')

    def apply(self, df: pd.DataFrame, useTa: bool = True) -> None:
        """原地计算CVD系列列(供独立调用与orderFlow复用)"""
        if 'taker_buy_vol' not in df.columns or 'vol' not in df.columns:
            raise KeyError("计算CVD缺少必要列: taker_buy_vol / vol")

        vol = df['vol'].replace(0, np.nan)
        df['delta'] = 2.0 * df['taker_buy_vol'] - df['vol']
        if 'taker_buy_quote_vol' in df.columns and 'quote_vol' in df.columns:
            df['quote_delta'] = 2.0 * df['taker_buy_quote_vol'] - df['quote_vol']

        df['cvd'] = df['delta'].fillna(0.0).cumsum()
        df['cvd_roll'] = df['delta'].fillna(0.0).rolling(self._rollWin, min_periods=1).sum()
        missing = df['delta'].isna()
        if missing.any():
            df.loc[missing, ['cvd', 'cvd_roll']] = np.nan

        df['delta_imb'] = (df['delta'] / vol).clip(-1.0, 1.0).fillna(0.0)
        slopeBars = self._resolveSlopeBars(df)
        if useTa and len(df) >= slopeBars:
            df['cvd_slope'] = talib.LINEARREG_SLOPE(df['cvd'].ffill().values, timeperiod=slopeBars)
        else:
            df['cvd_slope'] = self._rollingSlope(df['cvd'].ffill().values, slopeBars)

        if {'open', 'high', 'low', 'close'}.issubset(df.columns):
            rng = (df['high'] - df['low']).replace(0, np.nan)
            bodyRatio = ((df['close'] - df['open']).abs() / rng).fillna(1.0)
            volMa = df['vol'].rolling(self._rollWin, min_periods=1).mean()
            highVolSmallBody = (df['vol'] > volMa * self._absorbVolMult) & (bodyRatio <= self._absorbBodyRatio)
            df['absorption'] = np.select(
                [highVolSmallBody & (df['delta_imb'] < -0.35), highVolSmallBody & (df['delta_imb'] > 0.35)],
                [1, -1], default=0
            )

    def _resolveSlopeBars(self, df: pd.DataFrame) -> int:
        if self._days <= 0 or 'candle_begin_time' not in df.columns or len(df) < 2:
            return self._slopeWindow
        diffs = pd.to_datetime(df['candle_begin_time']).diff().dt.total_seconds().dropna()
        barSec = max(int(diffs.median()) if len(diffs) else 86400, 1)
        return max(2, int(round(self._days * 86400 / barSec)))

    @staticmethod
    def _rollingSlope(values: np.ndarray, window: int) -> np.ndarray:
        n = len(values)
        out = np.full(n, np.nan)
        if n < window or window < 2:
            return out
        x = np.arange(window, dtype=float)
        xMean = x.mean()
        denom = np.sum((x - xMean) ** 2)
        for i in range(window - 1, n):
            y = values[i - window + 1:i + 1]
            out[i] = np.dot(x - xMean, y - y.mean()) / denom
        return out

    @staticmethod
    def isAligned(spotData: pdData | pd.DataFrame, perpData: pdData | pd.DataFrame,
                  window: int = 1) -> tuple[bool, int]:
        """校验现货与永续CVD在最近window根内是否同向; 返回(是否同向, 方向1/-1/0)"""
        sRaw = spotData.raw() if isinstance(spotData, pdData) else spotData
        pRaw = perpData.raw() if isinstance(perpData, pdData) else perpData
        if len(sRaw) < window or len(pRaw) < window:
            return False, 0
        sDelta = float((2.0 * sRaw['taker_buy_vol'].tail(window) - sRaw['vol'].tail(window)).sum())
        pDelta = float((2.0 * pRaw['taker_buy_vol'].tail(window) - pRaw['vol'].tail(window)).sum())
        if sDelta > 0 and pDelta > 0:
            return True, 1
        if sDelta < 0 and pDelta < 0:
            return True, -1
        return False, 0