from server.indicators.baseIndicators import *


class volAnomaly(baseIndicators):
    """量能异常: 巨量K线(Vol > 2.5*MA20) 与 相对成交量RVOL分位"""

    def init(self) -> None:
        self._maPeriod = 20
        self._hugeMult = 2.5
        self._rankWindow = 120    # RVOL 滚动分位回看窗口(1m下默认2小时)

    def delimit(self, **kwargs) -> None:
        self._maPeriod = kwargs.get('maPeriod', self._maPeriod)
        self._hugeMult = kwargs.get('hugeMult', self._hugeMult)
        self._rankWindow = kwargs.get('rankWindow', self._rankWindow)

    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        return pdData(data=self._compute(data, useTa=False), style='copy')

    def calculateTa(self, data: pdData | pd.DataFrame) -> pdData:
        return pdData(data=self._compute(data, useTa=True), style='copy')

    def _compute(self, data: pdData | pd.DataFrame, useTa: bool) -> pd.DataFrame:
        raw = data.raw() if isinstance(data, pdData) else data
        pf = raw.copy()
        vol = pf['vol']

        volMa = pd.Series(talib.SMA(vol.values, timeperiod=self._maPeriod), index=pf.index) \
            if useTa else vol.rolling(self._maPeriod, min_periods=self._maPeriod).mean()
        rvol = vol / volMa.replace(0, np.nan)
        isHuge = vol > (volMa * self._hugeMult)

        pf['vol_ma'] = volMa
        pf['rvol'] = rvol
        pf['rvol_pct'] = rvol.rolling(self._rankWindow, min_periods=self._maPeriod).rank(pct=True)
        pf['rvol_top5'] = pf['rvol_pct'] >= 0.95
        pf['rvol_top10'] = pf['rvol_pct'] >= 0.90

        pf['is_huge_vol'] = isHuge
        pf['huge_open'] = np.where(isHuge, pf['open'], np.nan)
        pf['huge_mid'] = np.where(isHuge, (pf['high'] + pf['low']) * 0.5, np.nan)
        pf['huge_high'] = np.where(isHuge, pf['high'], np.nan)
        pf['huge_low'] = np.where(isHuge, pf['low'], np.nan)
        return pf