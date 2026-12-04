from server.indicators.baseIndicators import *
import talib

class rsi(baseIndicators):
    """RSI相对强度指数 (Relative Strength Index)

    策略说明:
    - RSI > 70: 超买区域，向下突破70时卖出
    - RSI < 30: 超卖区域，向上突破30时买入
    - 日K长线用RSI，短线用Stoch RSI
    """

    def init(self) -> None:
        self._period = 14

    def delimit(self, **kwargs) -> None:
        self._period = kwargs.get('period', self._period)

    def calculate(self, pd: pdData) -> pdData:
        return pdData(data=self._rsiTrack(pd), style='copy')

    def calculateTa(self, pd: pdData) -> pdData:
        return pdData(data=self._taRsi(pd), style='copy')

    def _rsiTrack(self, sor_pd: pdData) -> any:
        pf = sor_pd.copy()
        sor_pd = sor_pd.raw()
        delta = sor_pd['close'].diff()
        # 向量化计算收益和损失
        gain = delta.clip(lower=0)
        loss = (-delta).clip(lower=0)
        # Wilder's smoothing (alpha = 1/period)
        alpha = 1.0 / self._period
        avg_gain = gain.ewm(alpha=alpha, adjust=False).mean()
        avg_loss = loss.ewm(alpha=alpha, adjust=False).mean()
        # RSI = 100 - 100/(1 + RS), RS = avg_gain/avg_loss
        rs = avg_gain / avg_loss.replace(0, np.nan)
        pf['rsi'] = (100 - (100 / (1 + rs))).round(2)
        return pf

    def _taRsi(self, sor_pd: pdData) -> any:
        pf = sor_pd.copy()
        sor_pd = sor_pd.raw()
        pf['rsi'] = talib.RSI(sor_pd['close'].values, timeperiod=self._period).round(2)
        return pf
