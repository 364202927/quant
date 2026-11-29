from server.indicators.baseIndicators import *
# 当价格下跌跌破关键价位后，ATR同时也正在增加这意味下跌波动越来越大，卖方的力量也逐渐增加所以大概率这一个跌破是确实的并有效

class atr(baseIndicators):
    """平均真实波动幅度 (Average True Range)"""

    def init(self) -> None:
        self._period = 14
        self._decimals: int | None = None

    def delimit(self, **kwargs) -> None:
        self._period = kwargs.get('period', self._period)
        self._decimals = kwargs.get('decimals', self._decimals)

    def calculate(self, pd: pdData) -> pdData:
        return pdData(data=self._atrTrack(pd), style='copy')

    def calculateTa(self, pd: pdData) -> pdData:
        return pdData(data=self._taAtr(pd), style='copy')

    def _atrTrack(self, sor_pd: pdData | pd.DataFrame) -> pd.DataFrame:
        raw = sor_pd.raw() if isinstance(sor_pd, pdData) else sor_pd
        pf = raw.copy()
        prev_close = raw['close'].shift()
        tr = np.maximum(
            raw['high'] - raw['low'],
            np.maximum(np.abs(raw['high'] - prev_close), np.abs(raw['low'] - prev_close))
        )
        pf['tr'] = tr
        atrSeries = tr.ewm(alpha=1.0 / self._period, adjust=False).mean()
        pf['atr'] = atrSeries.round(self._decimals) if self._decimals is not None else atrSeries
        return pf

    def _taAtr(self, sor_pd: pdData | pd.DataFrame) -> pd.DataFrame:
        raw = sor_pd.raw() if isinstance(sor_pd, pdData) else sor_pd
        pf = raw.copy()
        high, low, close = raw['high'].values, raw['low'].values, raw['close'].values
        pf['tr'] = talib.TRANGE(high, low, close)
        atrVals = talib.ATR(high, low, close, timeperiod=self._period)
        pf['atr'] = np.round(atrVals, self._decimals) if self._decimals is not None else atrVals
        return pf