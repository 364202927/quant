from server.indicators.baseIndicators import *


class fundingBasis(baseIndicators):
    """拥挤度与基差: 资金费率滚动分位(days可配)、2H预测费率方向、交割-永续基差"""

    def init(self) -> None:
        self._days = 90             # 滚动分位回看天数
        self._settleHours = 8       # 资金费率结算间隔(小时)
        self._highPct = 0.95
        self._lowPct = 0.05

    def delimit(self, **kwargs) -> None:
        self._days = kwargs.get('days', self._days)
        self._settleHours = kwargs.get('settleHours', self._settleHours)
        self._highPct = kwargs.get('highPct', self._highPct)
        self._lowPct = kwargs.get('lowPct', self._lowPct)

    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        return pdData(data=self._compute(data), style='copy')

    def calculateTa(self, data: pdData | pd.DataFrame) -> pdData:
        return self.calculate(data)

    def _compute(self, data: pdData | pd.DataFrame) -> pd.DataFrame:
        raw = data.raw() if isinstance(data, pdData) else data
        pf = raw.copy()
        if 'funding_bps' not in pf.columns:
            raise KeyError("计算资金费率分位缺少必要列: funding_bps")

        window = max(1, int(round(self._days * 24 / self._settleHours)))
        settled = pf['funding_bps'].dropna()
        pct = settled.rolling(window, min_periods=min(30, window)).rank(pct=True)

        pf['funding_pct'] = pct.reindex(pf.index).ffill()
        pf['crowd_long'] = pf['funding_pct'] > self._highPct
        pf['crowd_short'] = pf['funding_pct'] < self._lowPct
        return pf

    @staticmethod
    def fundingDirection(rateHistory: list[float]) -> int:
        """2H预测资金费率变化方向: 返回 1(升温)/-1(降温)/0"""
        if len(rateHistory) < 2:
            return 0
        diff = rateHistory[-1] - rateHistory[0]
        return 1 if diff > 0 else (-1 if diff < 0 else 0)

    @staticmethod
    def calcBasis(deliveryPrice: float, perpPrice: float) -> dict[str, float]:
        """计算交割-永续绝对基差与溢价率"""
        basis = deliveryPrice - perpPrice
        return {'basis': basis, 'premium_pct': basis / perpPrice if perpPrice else 0.0}