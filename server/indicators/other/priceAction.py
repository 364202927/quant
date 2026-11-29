from server.indicators.baseIndicators import *


class priceAction(baseIndicators):
    """微观价格行为 (PA): 1m/5m 反转/突破原子信号、3m斜率与拒绝K线回撤位"""

    def init(self) -> None:
        self._slopeBars = 3       # 3m 价格涨跌幅窗口(基于1m K线)
        self._pierceMult = 0.3    # 扫损/突破外沿阈值(ATR_5m倍数)
        self._reverseRatio = 1 / 3

    def delimit(self, **kwargs) -> None:
        self._slopeBars = kwargs.get('slopeBars', self._slopeBars)
        self._pierceMult = kwargs.get('pierceMult', self._pierceMult)
        self._reverseRatio = kwargs.get('reverseRatio', self._reverseRatio)

    def calculate(self, data: pdData | pd.DataFrame) -> pdData:
        return pdData(data=self._compute(data), style='copy')

    def calculateTa(self, data: pdData | pd.DataFrame) -> pdData:
        return self.calculate(data)

    def _compute(self, data: pdData | pd.DataFrame) -> pd.DataFrame:
        raw = data.raw() if isinstance(data, pdData) else data
        pf = raw.copy()
        span = (pf['high'] - pf['low']).replace(0, np.nan)
        pf['close_pos'] = (pf['close'] - pf['low']) / span
        pf['close_top_third'] = pf['close_pos'] >= (1.0 - self._reverseRatio)
        pf['close_bot_third'] = pf['close_pos'] <= self._reverseRatio
        pf['move_3m'] = pf['close'] - pf['close'].shift(self._slopeBars)
        return pf

    def checkSweep(self, df1m: pd.DataFrame, poiRange: tuple[float, float],
                   atr5m: float, side: str) -> tuple[bool, float]:
        """亚型A 扫损翻转: 刺穿外沿>=0.3*ATR_5m + RVOL前5% + 1m收回POI内侧; 返回(触发, 刺穿极值)"""
        if df1m.empty or atr5m <= 0:
            return False, np.nan
        last = df1m.iloc[-1]
        poiLow, poiHigh = poiRange
        dist = self._pierceMult * atr5m

        if side == 'LONG':
            pierced = float(df1m['low'].tail(5).min()) <= (poiLow - dist)
            reclaimed = float(last['close']) >= poiLow
            return bool(pierced and reclaimed and last.get('rvol_top5', False)), float(df1m['low'].tail(5).min())

        pierced = float(df1m['high'].tail(5).max()) >= (poiHigh + dist)
        reclaimed = float(last['close']) <= poiHigh
        return bool(pierced and reclaimed and last.get('rvol_top5', False)), float(df1m['high'].tail(5).max())

    def checkReject(self, df1m: pd.DataFrame, poiRange: tuple[float, float], side: str) -> bool:
        """亚型B 未触即转: 进入POI未破外沿 + RVOL前10% + 收盘反向1/3 + 未创外侧新极值"""
        if len(df1m) < 2:
            return False
        prev, last = df1m.iloc[-2], df1m.iloc[-1]
        poiLow, poiHigh = poiRange
        if not last.get('rvol_top10', False):
            return False

        if side == 'LONG':
            inZone = poiLow <= float(last['low']) <= poiHigh
            noNewLow = float(last['low']) >= float(prev['low'])
            return bool(inZone and noNewLow and last.get('close_top_third', False))

        inZone = poiLow <= float(last['high']) <= poiHigh
        noNewHigh = float(last['high']) <= float(prev['high'])
        return bool(inZone and noNewHigh and last.get('close_bot_third', False))

    def checkBreakRetest(self, df1m: pd.DataFrame, df5m: pd.DataFrame,
                         poiRange: tuple[float, float], atr5m: float, side: str) -> bool:
        """亚型C 突破回踩: 5m实体突破外沿>=0.3*ATR_5m站稳 + 1m回踩不破且放量启动"""
        if df1m.empty or df5m.empty or atr5m <= 0:
            return False
        bar5m, bar1m = df5m.iloc[-1], df1m.iloc[-1]
        poiLow, poiHigh = poiRange
        dist = self._pierceMult * atr5m

        if side == 'LONG':
            broke5m = float(bar5m['close']) >= (poiHigh + dist)
            heldRetest = float(bar1m['low']) >= poiHigh and float(bar1m['close']) > float(bar1m['open'])
            return bool(broke5m and heldRetest and bar1m.get('rvol_top10', False))

        broke5m = float(bar5m['close']) <= (poiLow - dist)
        heldRetest = float(bar1m['high']) <= poiLow and float(bar1m['close']) < float(bar1m['open'])
        return bool(broke5m and heldRetest and bar1m.get('rvol_top10', False))

    @staticmethod
    def retraceZone(barHigh: float, barLow: float, side: str) -> tuple[float, float]:
        """计算拒绝K线 38.2%~50% 回撤限价挂单区间"""
        span = barHigh - barLow
        if side == 'LONG':
            return barHigh - span * 0.50, barHigh - span * 0.382
        return barLow + span * 0.382, barLow + span * 0.50